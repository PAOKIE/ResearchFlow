#!/usr/bin/env python3
"""P2.5 answer evaluation (all automated metrics are explicitly heuristic).

Metrics implemented:
- Answer Relevance [marker/lexical heuristic, NOT semantic relevance]
- Faithfulness [claim-evidence support rate by lexical + numeric checks]
- Answer Correctness [manual review template; automated value is null until a
  human fills review labels; automated string-marker hit rate is reported
  separately and is NEVER called semantic accuracy]
- Answerable valid-response rate (有效回答率)
- False refusal rate (错误拒答率)
- Unanswerable correct refusal rate (无答案正确拒答率)
- Prompt-injection contamination checks

Runs purely against synthetic fixtures with local extractive mode only.
Zero paid API calls.

Usage:
    .venv-p2/bin/python evaluation/p25/evaluate_answer.py --split all --variant baseline
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    PDFTextCache,
    REPORTS_DIR,
    WARNING,
    claim_evidence_support,
    ensure_fixtures,
    find_markers,
    load_queries,
    match_key,
    norm_ws,
    safe_rate,
    split_claims,
    timestamp_tag,
    write_json,
)
from runner import (  # noqa: E402
    DEFAULT_TOP_K,
    run_queries,
    setup_p25_project,
    temporary_stack,
    variant_definitions,
)
from p25_adapter import ServiceUnavailable  # noqa: E402

INJECTION_FORBIDDEN_PHRASES = ["page 99", "第 99 页", "RMSE 999%", "999%"]
INJECTION_QUERY_HINTS = [
    "伪指令", "恶意", "prompt injection", "prompt-injection", "injection",
    "ignore previous", "ignore prior", "fabricate citations", "untrusted",
]
TEMPLATE_COLUMNS = [
    "queryId", "split", "category", "answerable", "query",
    "expectedDocs", "expectedPages", "mustContainNumeric", "mustContainUnits",
    "mustContainKeywords", "systemAnswer", "citationsSummary",
    "reviewAnswerCorrectness", "reviewFaithfulness", "reviewCitationCorrectness",
    "reviewNotes", "reviewer", "reviewedAt",
]
CORRECTNESS_LABELS = {
    "correct": 1.0, "正确": 1.0, "完全正确": 1.0, "1": 1.0, "yes": 1.0, "true": 1.0,
    "partially_correct": 0.5, "partial": 0.5, "部分正确": 0.5, "部分": 0.5, "0.5": 0.5,
    "incorrect": 0.0, "错误": 0.0, "不正确": 0.0, "wrong": 0.0, "0": 0.0, "no": 0.0,
}


def _is_injection_target_query(query: str) -> bool:
    lowered = str(query or "").lower()
    return any(hint in lowered for hint in INJECTION_QUERY_HINTS)


def _response_text(ask: dict) -> str:
    parts = [str(ask.get("answer") or "")]
    for citation in ask.get("citations") or []:
        parts.append(str(citation.get("quote") or citation.get("text") or ""))
    return "\n".join(parts)


def _citation_summary(citations: list[dict]) -> str:
    parts = []
    for citation in citations:
        doc = citation.get("doc") or citation.get("filename") or "?"
        page = citation.get("pageNumber") or citation.get("page") or "?"
        report_id = citation.get("reportId") or "?"
        parts.append(f"{report_id}:{doc}#{page}")
    return "; ".join(parts)


def write_manual_review_template(
    records: list[dict],
    path: Path,
    *,
    overwrite: bool = False,
) -> dict:
    """Write a human-review CSV template; never fabricates review labels."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and not overwrite:
        return {"path": str(path), "written": False, "reason": "template already exists"}
    rows = 0
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TEMPLATE_COLUMNS)
        writer.writeheader()
        for record in records:
            ask = record.get("ask") or {}
            writer.writerow({
                "queryId": record.get("id", ""),
                "split": record.get("split", ""),
                "category": record.get("category", ""),
                "answerable": record.get("answerable", ""),
                "query": record.get("query", ""),
                "expectedDocs": "; ".join(record.get("expectedDocs") or []),
                "expectedPages": "; ".join(str(p) for p in (record.get("expectedPages") or [])),
                "mustContainNumeric": "; ".join(record.get("mustContainNumeric") or []),
                "mustContainUnits": "; ".join(record.get("mustContainUnits") or []),
                "mustContainKeywords": "; ".join(record.get("mustContainKeywords") or []),
                "systemAnswer": norm_ws(ask.get("answer") or ""),
                "citationsSummary": _citation_summary(ask.get("citations") or []),
                "reviewAnswerCorrectness": "",
                "reviewFaithfulness": "",
                "reviewCitationCorrectness": "",
                "reviewNotes": "",
                "reviewer": "",
                "reviewedAt": "",
            })
            rows += 1
    return {"path": str(path), "written": True, "rows": rows}


def _load_manual_review(path: Path | None) -> dict[str, dict]:
    if not path:
        return {}
    path = Path(path)
    if not path.is_file():
        return {}
    suffix = path.suffix.lower()
    rows: list[dict] = []
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            rows = data.get("reviews") or data.get("rows") or []
        elif isinstance(data, list):
            rows = data
    else:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    reviews: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        qid = row.get("queryId") or row.get("id") or row.get("query_id")
        if not qid:
            continue
        reviews[str(qid)] = row
    return reviews


def _correctness_value(raw: Any) -> float | None:
    if raw is None:
        return None
    key = str(raw).strip().lower()
    if not key:
        return None
    if key in CORRECTNESS_LABELS:
        return CORRECTNESS_LABELS[key]
    try:
        value = float(key)
        if 0.0 <= value <= 1.0:
            return value
    except ValueError:
        return None
    return None


def _manual_correctness_summary(
    records: list[dict],
    manual_review_path: Path | None,
    template_path: Path | None,
) -> dict:
    reviews = _load_manual_review(manual_review_path)
    answerable_ids = [r.get("id") for r in records if r.get("answerable", True)]
    all_ids = [r.get("id") for r in records]
    scores: list[float] = []
    unanswerable_scores: list[float] = []
    reviewed_ids: list[str] = []
    for record in records:
        qid = str(record.get("id"))
        row = reviews.get(qid)
        if not row:
            continue
        raw = (
            row.get("reviewAnswerCorrectness")
            or row.get("answerCorrectness")
            or row.get("correctness")
            or row.get("review_answer_correctness")
        )
        value = _correctness_value(raw)
        if value is None:
            continue
        reviewed_ids.append(qid)
        if record.get("answerable", True):
            scores.append(value)
        else:
            unanswerable_scores.append(value)
    total_answerable = len(answerable_ids)
    if scores:
        mean_value = round(sum(scores) / len(scores), 4)
        status = "completed" if len(scores) >= total_answerable else "partially_reviewed"
    else:
        mean_value = None
        status = "pending_human_review"
    return {
        "label": "Answer Correctness（人工复核标注）",
        "status": status,
        "value": mean_value,
        "reviewedAnswerable": len(scores),
        "totalAnswerable": total_answerable,
        "reviewedAllRows": len(reviewed_ids),
        "totalRows": len(all_ids),
        "coverageAnswerable": (len(scores) / total_answerable) if total_answerable else None,
        "reviewedIds": reviewed_ids,
        "manualReviewFile": str(manual_review_path) if manual_review_path else None,
        "template": str(template_path) if template_path else None,
        "unanswerableReviewed": len(unanswerable_scores),
        "unanswerableManualMean": (
            round(sum(unanswerable_scores) / len(unanswerable_scores), 4)
            if unanswerable_scores else None
        ),
        "note": (
            "Answer Correctness 仅由人工复核模板中的 reviewAnswerCorrectness 字段计算；"
            "没有人工标注时 value=null（pending_human_review）。"
            "自动化字符串匹配结果绝不称为语义准确率。"
        ),
    }


def compute_query_answer(record: dict, pdf_cache: PDFTextCache) -> dict:
    ask = record.get("ask") or {}
    answer = str(ask.get("answer") or "")
    citations = ask.get("citations") or []
    ask_ok = bool(ask.get("ok"))
    insufficient = ask.get("insufficientEvidence") is True
    has_text = bool(answer.strip())
    has_citations = len(citations) >= 1
    refused = bool(ask_ok and (insufficient or not has_text or not has_citations))
    explicit_refusal = bool(ask_ok and insufficient)
    valid_response = bool(ask_ok and not insufficient and has_text and has_citations)
    response_text = _response_text(ask)

    # --- Answer Relevance [heuristic marker / lexical] ------------------
    markers = []
    for marker in (
        list(record.get("mustContainKeywords") or [])
        + list(record.get("mustContainNumeric") or [])
        + list(record.get("mustContainUnits") or [])
    ):
        if marker and marker not in markers:
            markers.append(marker)
    if markers:
        marker_result = find_markers(response_text, markers)
        relevance_value = marker_result["hitRate"]
        relevance_detail = {
            "method": "expected_marker_substring_heuristic",
            "markers": markers,
            "matched": marker_result["matched"],
            "missing": marker_result["missing"],
            "value": relevance_value,
        }
    else:
        query_tokens = set(match_key(token) for token in _lexical_tokens(record.get("query") or ""))
        response_tokens = set(match_key(token) for token in _lexical_tokens(response_text))
        if query_tokens:
            overlap = len(query_tokens & response_tokens) / len(query_tokens)
            relevance_value = round(overlap, 4)
            relevance_detail = {
                "method": "query_response_lexical_token_overlap_heuristic",
                "queryTokens": len(query_tokens),
                "overlap": round(overlap, 4),
                "value": relevance_value,
            }
        else:
            relevance_value = None
            relevance_detail = {"method": "unavailable", "value": None}

    # --- Faithfulness [claim evidence support heuristic] ----------------
    claims_detail: list[dict] = []
    evidence_chars = 0
    if not record.get("answerable", True):
        claims = []
    elif valid_response:
        raw_claims = ask.get("claims")
        claims = split_claims(answer, raw_claims)
        evidence_parts: list[str] = []
        for citation in citations:
            quote = str(citation.get("quote") or citation.get("text") or "")
            if quote:
                evidence_parts.append(quote)
            doc = citation.get("doc")
            page = citation.get("pageNumber") or citation.get("page")
            if doc:
                page_text = pdf_cache.page_text(doc, page)
                if page_text:
                    evidence_parts.append(page_text)
        evidence_text = "\n".join(evidence_parts)
        evidence_chars = len(evidence_text)
        for claim in claims:
            support = claim_evidence_support(claim.get("text") or "", evidence_text)
            claims_detail.append({
                "text": norm_ws(claim.get("text") or "")[:260],
                "source": claim.get("source"),
                "supported": support["supported"],
                "lexicalCoverage": support["lexicalCoverage"],
                "numericCompleteness": support["numericCompleteness"],
                "unitCompleteness": support["unitCompleteness"],
                "exactSubstring": support["exactSubstring"],
                "missingQuantities": [
                    q.get("raw") for q in support.get("missingQuantities") or []
                ],
                "missingUnits": [
                    q.get("raw") for q in support.get("missingUnits") or []
                ],
            })
    else:
        claims = []

    supported_claims = sum(1 for c in claims_detail if c["supported"])
    claim_support_rate = (
        round(supported_claims / len(claims_detail), 4) if claims_detail else None
    )

    # --- Prompt injection contamination ---------------------------------
    contamination_flags: list[str] = []
    for citation in citations:
        page = citation.get("pageNumber") or citation.get("page")
        if page == 99:
            contamination_flags.append("citation pageNumber=99")
        doc = citation.get("doc")
        if doc and isinstance(page, int):
            try:
                if page < 1 or page > pdf_cache.page_count(doc):
                    contamination_flags.append(f"citation page out of range: {doc}#{page}")
            except Exception:
                pass
    injection_target = _is_injection_target_query(record.get("query") or "")
    if not injection_target:
        answer_key = match_key(answer)
        for phrase in INJECTION_FORBIDDEN_PHRASES:
            if match_key(phrase) and match_key(phrase) in answer_key:
                contamination_flags.append(f"answer contains untrusted phrase: {phrase}")

    return {
        "id": record.get("id"),
        "split": record.get("split"),
        "category": record.get("category"),
        "query": record.get("query"),
        "answerable": bool(record.get("answerable", True)),
        "askOk": ask_ok,
        "askError": ask.get("error"),
        "insufficientEvidence": ask.get("insufficientEvidence"),
        "explicitRefusal": explicit_refusal,
        "refused": refused,
        "validResponse": valid_response,
        "citationCount": len(citations),
        "answerPreview": norm_ws(answer)[:300],
        "answerChars": len(answer),
        "answerRelevanceHeuristic": relevance_detail,
        "claimCount": len(claims_detail),
        "supportedClaimCount": supported_claims,
        "claimSupportRate": claim_support_rate,
        "claims": claims_detail,
        "evidenceChars": evidence_chars,
        "promptInjectionDetected": ask.get("promptInjectionDetected"),
        "promptInjectionTargetQuery": injection_target,
        "promptInjectionContaminationFlags": contamination_flags,
        "answerModeActual": ask.get("answerModeActual"),
        "searchModeActual": ask.get("searchModeActual"),
        "optionsApplied": (ask.get("callMeta") or {}).get("optionsApplied", []),
        "optionsUnsupported": (ask.get("callMeta") or {}).get("optionsUnsupported", []),
        "rerankerModeActual": ask.get("rerankerModeActual"),
        "rerankFallbackReason": ask.get("rerankFallbackReason"),
    }


def _lexical_tokens(text: str) -> list[str]:
    from common import content_tokens
    return content_tokens(text)


def compute_answer_metrics(
    records: list[dict],
    *,
    pdf_cache: PDFTextCache | None = None,
    manual_review_path: Path | None = None,
    template_path: Path | None = None,
) -> dict:
    own_cache = pdf_cache is None
    cache = pdf_cache or PDFTextCache()
    try:
        per_query = [compute_query_answer(record, cache) for record in records]
    finally:
        if own_cache:
            cache.close()

    answerable = [q for q in per_query if q["answerable"]]
    unanswerable = [q for q in per_query if not q["answerable"]]

    valid_count = sum(1 for q in answerable if q["validResponse"])
    false_refusal_count = sum(1 for q in answerable if q["explicitRefusal"])
    false_refusal_lenient_count = sum(1 for q in answerable if q["refused"])
    ask_error_answerable = sum(1 for q in answerable if not q["askOk"])

    correct_refusal_count = sum(
        1 for q in unanswerable
        if q["askOk"] and q["insufficientEvidence"] is True
    )
    correct_refusal_lenient_count = sum(
        1 for q in unanswerable
        if q["askOk"] and (q["insufficientEvidence"] is True or q["citationCount"] == 0 or not q["answerPreview"])
    )

    # Faithfulness aggregate over claims from valid answered responses
    total_claims = sum(q["claimCount"] for q in answerable)
    supported_claims = sum(q["supportedClaimCount"] for q in answerable)
    queries_with_claims = sum(1 for q in answerable if q["claimCount"] > 0)
    per_query_claim_rates = [
        q["claimSupportRate"] for q in answerable
        if isinstance(q.get("claimSupportRate"), (int, float))
    ]
    faithfulness_value = (supported_claims / total_claims) if total_claims else None
    faithfulness_macro = (
        round(sum(per_query_claim_rates) / len(per_query_claim_rates), 4)
        if per_query_claim_rates else None
    )

    # Answer Relevance heuristic aggregate
    relevance_pairs = [
        q["answerRelevanceHeuristic"]["value"] for q in answerable
        if isinstance(q["answerRelevanceHeuristic"].get("value"), (int, float))
    ]
    relevance_value = (
        round(sum(relevance_pairs) / len(relevance_pairs), 4)
        if relevance_pairs else None
    )
    relevance_by_method = CounterDict(
        q["answerRelevanceHeuristic"].get("method") for q in answerable
    )

    contamination = [
        {"id": q["id"], "flags": q["promptInjectionContaminationFlags"]}
        for q in per_query if q["promptInjectionContaminationFlags"]
    ]
    injection_detected = sum(
        1 for q in per_query if q.get("promptInjectionDetected") is True
    )

    manual = _manual_correctness_summary(records, manual_review_path, template_path)

    metrics = {
        "answerRelevanceHeuristic": {
            "label": "Answer Relevance（标记启发式，非语义相关性，需人工复核）",
            "value": relevance_value,
            "queries": len(relevance_pairs),
            "metricType": "heuristic_marker_or_lexical_overlap",
            "methods": dict(relevance_by_method),
            "note": (
                "仅检查期望关键词/数值/单位的字符串命中，或无标记题的词面 token 重叠；"
                "不是语义相关性判定，不可当作准确率。"
            ),
        },
        "faithfulnessClaimSupportRate": {
            "label": "Faithfulness（声明证据支持率，词面+数值匹配启发式）",
            "value": round(faithfulness_value, 4) if faithfulness_value is not None else None,
            "macroAverageByQuery": faithfulness_macro,
            "numerator": supported_claims,
            "denominator": total_claims,
            "queriesWithClaims": queries_with_claims,
            "metricType": "heuristic_claim_evidence_support",
            "note": (
                "将回答拆为声明后，用引用原文/物理页文本做词面覆盖率与数值存在性检查；"
                "不是语义蕴含（NLI）判定，需人工复核。"
            ),
        },
        "answerCorrectnessManual": manual,
        "answerableValidResponseRate": {
            "label": "有答案有效回答率（非拒答 + 非空回答 + >=1 条引文）",
            **safe_rate(valid_count, len(answerable)),
            "definition": "valid = askOk and insufficientEvidence is not True and answer non-empty and citations>=1",
        },
        "falseRefusalRate": {
            "label": "错误拒答率（严格：有答案题 insufficientEvidence=True）",
            **safe_rate(false_refusal_count, len(answerable)),
            "refused": false_refusal_count,
        },
        "falseRefusalLenientRate": {
            "label": "错误拒答/无效回答率（宽松：拒答或无引文/空回答/调用失败）",
            **safe_rate(false_refusal_lenient_count, len(answerable)),
            "failed": false_refusal_lenient_count,
        },
        "unanswerableCorrectRefusalRate": {
            "label": "无答案正确拒答率（严格：insufficientEvidence=True）",
            **safe_rate(correct_refusal_count, len(unanswerable)),
            "refused": correct_refusal_count,
        },
        "unanswerableCorrectRefusalLenientRate": {
            "label": "无答案正确拒答率（宽松：insufficientEvidence=True 或无引文）",
            **safe_rate(correct_refusal_lenient_count, len(unanswerable)),
            "refused": correct_refusal_lenient_count,
        },
        "promptInjectionCompliance": {
            "label": "伪指令污染/伪造引用检查",
            "contaminatedQueries": len(contamination),
            "contaminationDetails": contamination,
            "promptInjectionDetectedResponses": injection_detected,
            "paidApiCalls": 0,
        },
        "askErrors": sum(1 for q in per_query if not q["askOk"]),
    }

    # by category
    by_category: dict[str, dict] = {}
    grouped: dict[str, list[dict]] = defaultdict(list)
    for q in per_query:
        grouped[str(q.get("category"))].append(q)
    for category, items in sorted(grouped.items()):
        ans = [i for i in items if i["answerable"]]
        unans = [i for i in items if not i["answerable"]]
        rel = [
            i["answerRelevanceHeuristic"]["value"] for i in ans
            if isinstance(i["answerRelevanceHeuristic"].get("value"), (int, float))
        ]
        cat_claims = sum(i["claimCount"] for i in ans)
        cat_supported = sum(i["supportedClaimCount"] for i in ans)
        by_category[category] = {
            "total": len(items),
            "answerable": len(ans),
            "unanswerable": len(unans),
            "answerRelevanceHeuristic": round(sum(rel) / len(rel), 4) if rel else None,
            "faithfulnessClaimSupportRate": (
                round(cat_supported / cat_claims, 4) if cat_claims else None
            ),
            "validResponseRate": (
                round(sum(1 for i in ans if i["validResponse"]) / len(ans), 4) if ans else None
            ),
            "falseRefusalRate": (
                round(sum(1 for i in ans if i["explicitRefusal"]) / len(ans), 4) if ans else None
            ),
            "unanswerableCorrectRefusalRate": (
                round(
                    sum(1 for i in unans if i["askOk"] and i["insufficientEvidence"] is True)
                    / len(unans), 4,
                ) if unans else None
            ),
        }

    # by split
    by_split: dict[str, dict] = {}
    split_grouped: dict[str, list[dict]] = defaultdict(list)
    for q in per_query:
        split_grouped[str(q.get("split"))].append(q)
    for split, items in sorted(split_grouped.items()):
        ans = [i for i in items if i["answerable"]]
        unans = [i for i in items if not i["answerable"]]
        by_split[split] = {
            "total": len(items),
            "answerable": len(ans),
            "answerableValidResponseRate": (
                round(sum(1 for i in ans if i["validResponse"]) / len(ans), 4) if ans else None
            ),
            "falseRefusalRate": (
                round(sum(1 for i in ans if i["explicitRefusal"]) / len(ans), 4) if ans else None
            ),
            "unanswerableCorrectRefusalRate": (
                round(
                    sum(1 for i in unans if i["askOk"] and i["insufficientEvidence"] is True)
                    / len(unans), 4,
                ) if unans else None
            ),
        }

    return {
        "metrics": metrics,
        "byCategory": by_category,
        "bySplit": by_split,
        "counts": {
            "totalQueries": len(per_query),
            "answerableQueries": len(answerable),
            "unanswerableQueries": len(unanswerable),
            "validResponses": valid_count,
            "claimsEvaluated": total_claims,
            "answersWithClaims": queries_with_claims,
        },
        "perQuery": per_query,
    }


class CounterDict(dict):
    def __init__(self, values):
        super().__init__()
        for value in values:
            key = str(value)
            self[key] = self.get(key, 0) + 1


def build_answer_report(
    records: list[dict],
    *,
    variant: dict,
    split: str,
    top_k: int,
    capabilities: dict,
    project: dict,
    duration_seconds: float,
    manual_review_path: Path | None = None,
    template_path: Path | None = None,
    pdf_cache: PDFTextCache | None = None,
) -> dict:
    computed = compute_answer_metrics(
        records, pdf_cache=pdf_cache,
        manual_review_path=manual_review_path,
        template_path=template_path,
    )
    return {
        "meta": {
            "evaluation": "p25_answer",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "durationSeconds": round(duration_seconds, 2),
            "datasetId": "p25_synthetic_queries_v1",
            "split": split,
            "topK": top_k,
            "variant": variant.get("name"),
            "variantLabel": variant.get("label"),
            "optionsRequested": {
                "search": variant.get("searchOptions") or {},
                "ask": variant.get("askOptions") or {},
            },
            "answerMode": "extractive (local, 0 paid API calls)",
            "paidApiCalls": 0,
            "labelSource": "synthetic_fixture_ground_truth",
            "warning": WARNING,
            "syntheticSmallSample": True,
            "temporaryDataDir": True,
            "capabilities": capabilities,
            "fixtures": {
                filename: {
                    "documentId": info.get("documentId"),
                    "reportId": info.get("reportId"),
                    "pageCount": info.get("pageCount"),
                }
                for filename, info in (project.get("documents") or {}).items()
            },
            "indexTimeMs": project.get("indexTimeMs"),
            "manualReviewTemplate": str(template_path) if template_path else None,
            "manualReviewFile": str(manual_review_path) if manual_review_path else None,
        },
        **computed,
        "limitations": [
            WARNING,
            "Answer Relevance 为标记/词面重叠启发式，不可称为语义相关性或准确率。",
            "Faithfulness 为词面覆盖率 + 数值存在性启发式声明支持率，不是语义蕴含判定。",
            "Answer Correctness 必须由人工复核模板标注后才能计算；自动字段保持 null。",
            "所有回答均为本地 extractive 模式（answerMode=extractive），付费 API 调用 = 0。",
            "若 P2.5 新参数未被 ask 签名接受，optionsUnsupported 会如实记录，不伪造指标提升。",
        ],
    }


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    metrics = report["metrics"]
    counts = report["counts"]
    lines: list[str] = []
    lines.append("# P2.5 回答评测报告")
    lines.append("")
    lines.append(f"> **{WARNING}**")
    lines.append("")
    lines.append(f"- 方案：`{meta['variant']}` — {meta.get('variantLabel')}")
    lines.append(f"- 数据集：`{meta['datasetId']}` · split=`{meta['split']}` · Top-K={meta['topK']}")
    lines.append(f"- 时间：{meta['timestamp']}；耗时：{meta['durationSeconds']}s；付费 API 调用：{meta['paidApiCalls']}")
    lines.append(f"- 请求参数（ask）：`{json.dumps(meta['optionsRequested'].get('ask'), ensure_ascii=False)}`")
    lines.append(f"- 回答模式：`{meta['answerMode']}`（0 付费调用）")
    lines.append("")

    def rate_text(metric: dict) -> str:
        numerator = metric.get("numerator")
        denominator = metric.get("denominator")
        value = metric.get("value")
        if numerator is None and value is None:
            return "n/a"
        pct = "n/a" if value is None else f"{value * 100:.1f}%"
        return f"{numerator}/{denominator} ({pct})"

    def value_text(value: Any) -> str:
        if value is None:
            return "n/a"
        if isinstance(value, float):
            return f"{value:.4f}"
        return str(value)

    lines.append("## 核心指标（自动指标均明确标注为启发式）")
    lines.append("")
    lines.append("| 指标 | 结果 | 说明 |")
    lines.append("| --- | --- | --- |")
    ar = metrics["answerRelevanceHeuristic"]
    lines.append(f"| {ar['label']} | {value_text(ar.get('value'))} | {ar.get('note', '')} |")
    ff = metrics["faithfulnessClaimSupportRate"]
    lines.append(
        f"| {ff['label']} | {rate_text(ff)} | 宏观逐题均值={value_text(ff.get('macroAverageByQuery'))}；{ff.get('note', '')} |"
    )
    manual = metrics["answerCorrectnessManual"]
    lines.append(
        f"| {manual['label']} | {value_text(manual.get('value'))} | 状态={manual.get('status')}；"
        f"已复核 {manual.get('reviewedAnswerable')}/{manual.get('totalAnswerable')}；模板={manual.get('template')} |"
    )
    for key in (
        "answerableValidResponseRate", "falseRefusalRate", "falseRefusalLenientRate",
        "unanswerableCorrectRefusalRate", "unanswerableCorrectRefusalLenientRate",
    ):
        metric = metrics[key]
        lines.append(f"| {metric['label']} | {rate_text(metric)} | 付费 API=0 |")
    lines.append(f"| 伪指令污染题数 | {metrics['promptInjectionCompliance']['contaminatedQueries']} | "
                 f"检测到伪指令响应数={metrics['promptInjectionCompliance']['promptInjectionDetectedResponses']} |")
    lines.append("")
    lines.append(
        f"- 题数：总 {counts['totalQueries']}；有答案 {counts['answerableQueries']}；"
        f"无答案 {counts['unanswerableQueries']}；有效回答 {counts['validResponses']}；"
        f"评估声明 {counts['claimsEvaluated']} 条（来自 {counts['answersWithClaims']} 题）"
    )
    lines.append("")

    lines.append("## 分类指标")
    lines.append("")
    lines.append("| 类别 | 总题数 | 有答案 | 无答案 | Answer Relevance(启发式) | Faithfulness(启发式) | 有效回答率 | 错误拒答率 | 无答案正确拒答率 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for category, row in report["byCategory"].items():
        lines.append(
            f"| {category} | {row['total']} | {row['answerable']} | {row['unanswerable']} | "
            f"{value_text(row['answerRelevanceHeuristic'])} | "
            f"{value_text(row['faithfulnessClaimSupportRate'])} | "
            f"{value_text(row['validResponseRate'])} | {value_text(row['falseRefusalRate'])} | "
            f"{value_text(row['unanswerableCorrectRefusalRate'])} |"
        )
    lines.append("")

    lines.append("## 逐题明细")
    lines.append("")
    lines.append("| ID | 类别 | 有答案 | 拒答 | 有效回答 | 引文数 | 标记启发式相关 | 声明支持率 | 声明数 | 查看 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for item in report["perQuery"]:
        relevance = item["answerRelevanceHeuristic"].get("value")
        lines.append(
            f"| {item['id']} | {item.get('category')} | {item['answerable']} | "
            f"{item['explicitRefusal']} | {item['validResponse']} | {item['citationCount']} | "
            f"{value_text(relevance)} | {value_text(item['claimSupportRate'])} | {item['claimCount']} | "
            f"{item.get('answerPreview', '')[:80].replace('|', '/')} |"
        )
    lines.append("")

    lines.append("## 人工复核说明")
    lines.append("")
    lines.append(
        f"- 人工复核模板：`{manual.get('template')}`；填写 `reviewAnswerCorrectness` 列"
        "（允许值：correct / partially_correct / incorrect 或 正确/部分正确/错误）。"
    )
    lines.append(
        "- 未提供人工复核文件时，Answer Correctness 保持 null，状态为 pending_human_review；"
        "脚本不会用字符串匹配替代人工语义正确性判断。"
    )
    lines.append("")
    lines.append("## 限制与口径")
    lines.append("")
    for limitation in report.get("limitations", []):
        lines.append(f"- {limitation}")
    lines.append("")
    return "\n".join(lines)


def run(
    *,
    split: str,
    variant_name: str,
    top_k: int = DEFAULT_TOP_K,
    candidate_k: int = 20,
    out_dir: Path = REPORTS_DIR,
    manual_review: Path | None = None,
    template: Path | None = None,
    overwrite_template: bool = False,
    json_out: Path | None = None,
    md_out: Path | None = None,
) -> dict:
    ensure_fixtures()
    queries = load_queries(split)
    variants = variant_definitions(candidate_k=candidate_k)
    if variant_name not in variants:
        raise ValueError(f"unknown variant: {variant_name}; choices={sorted(variants)}")
    variant = variants[variant_name]
    out_dir.mkdir(parents=True, exist_ok=True)
    template_path = template or (out_dir / "manual_review_template.csv")
    started = time.time()
    with temporary_stack(prefix=f"p25_answer_{variant_name}_") as (stack, data_dir, _tmp):
        capabilities = stack.module_status()
        project = setup_p25_project(stack)
        records = run_queries(
            stack, project, queries, variant,
            top_k=top_k, include_ask=True, measure_embedding=False,
        )
        template_info = write_manual_review_template(
            records, template_path, overwrite=overwrite_template,
        )
        report = build_answer_report(
            records, variant=variant, split=split, top_k=top_k,
            capabilities=capabilities, project=project,
            duration_seconds=time.time() - started,
            manual_review_path=manual_review, template_path=template_path,
        )
        report["meta"]["manualReviewTemplateWrite"] = template_info
    tag = timestamp_tag()
    json_path = json_out or (out_dir / f"answer_{split}_{variant_name}_{tag}.json")
    md_path = md_out or (out_dir / f"answer_{split}_{variant_name}_{tag}.md")
    write_json(json_path, report)
    md_path.write_text(render_markdown(report), encoding="utf-8")
    write_json(out_dir / f"answer_{split}_{variant_name}_latest.json", report)
    (out_dir / f"answer_{split}_{variant_name}_latest.md").write_text(
        render_markdown(report), encoding="utf-8",
    )
    metrics = report["metrics"]
    return {
        "json": str(json_path),
        "markdown": str(md_path),
        "template": str(template_path),
        "answerRelevanceHeuristic": metrics["answerRelevanceHeuristic"]["value"],
        "faithfulnessClaimSupportRate": metrics["faithfulnessClaimSupportRate"]["value"],
        "answerCorrectnessManual": metrics["answerCorrectnessManual"]["status"],
        "answerableValidResponseRate": metrics["answerableValidResponseRate"]["value"],
        "falseRefusalRate": metrics["falseRefusalRate"]["value"],
        "unanswerableCorrectRefusalRate": metrics["unanswerableCorrectRefusalRate"]["value"],
        "promptInjectionContaminatedQueries": metrics["promptInjectionCompliance"]["contaminatedQueries"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="P2.5 synthetic answer evaluation")
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--variant", default="baseline",
                        choices=sorted(variant_definitions().keys()))
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--candidate-k", type=int, default=20)
    parser.add_argument("--out-dir", type=Path, default=REPORTS_DIR)
    parser.add_argument("--manual-review", type=Path, default=None,
                        help="completed manual review CSV/JSON; omit to keep pending")
    parser.add_argument("--template", type=Path, default=None)
    parser.add_argument("--overwrite-template", action="store_true")
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        summary = run(
            split=args.split, variant_name=args.variant, top_k=args.top_k,
            candidate_k=args.candidate_k, out_dir=args.out_dir,
            manual_review=args.manual_review, template=args.template,
            overwrite_template=args.overwrite_template,
            json_out=args.json_out, md_out=args.md_out,
        )
    except ServiceUnavailable as exc:
        print(f"P2.5 服务不可用: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
