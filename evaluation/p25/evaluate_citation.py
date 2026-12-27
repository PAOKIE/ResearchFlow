#!/usr/bin/env python3
"""P2.5 citation / grounded-claim verification evaluation.

Metrics:
- 引文可定位率 (citation quote exact-locatable on the cited physical page)
- 正确页码率 (citation doc#page matches ground-truth expectedPairs)
- 结论证据支持率 (claim-evidence support, lexical + numeric heuristic)
- 数值完整率 (numeric values in answer claims verified in cited evidence)
- 单位完整率 (units attached to answer claim numbers verified in cited evidence;
  plus unit preservation from cited evidence into the answer)
- 虚构引用数 (fabricated citations: unknown doc, invalid page, empty quote,
  or quote not found on any page of the cited document)

Runs purely against synthetic fixtures, local extractive mode, 0 paid API calls.

Usage:
    .venv-p2/bin/python evaluation/p25/evaluate_citation.py --split all --variant baseline
"""

from __future__ import annotations

import argparse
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
    extract_quantities,
    load_queries,
    locate_quote_on_page,
    norm_ws,
    safe_rate,
    split_claims,
    timestamp_tag,
    unit_preservation_from_evidence,
    verify_quantities_in_text,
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


def _manifest_report_map(manifest: dict | None) -> dict[str, dict]:
    manifest = manifest or ensure_fixtures()
    return {
        fixture["filename"]: {
            "reportId": fixture.get("reportId"),
            "pageCount": fixture.get("pageCount"),
        }
        for fixture in manifest.get("fixtures", [])
    }


def _quote_found_elsewhere(pdf_cache: PDFTextCache, doc: str, page: int, quote: str, page_count: int) -> bool:
    for other_page in range(1, page_count + 1):
        if other_page == page:
            continue
        if locate_quote_on_page(pdf_cache.page_text(doc, other_page), quote):
            return True
    return False


def compute_query_citation(
    record: dict,
    pdf_cache: PDFTextCache,
    report_map: dict[str, dict],
) -> dict:
    ask = record.get("ask") or {}
    ask_ok = bool(ask.get("ok"))
    citations = ask.get("citations") or []
    answer = str(ask.get("answer") or "")
    insufficient = ask.get("insufficientEvidence") is True
    expected_pairs = record.get("expectedPairs") or []
    expected_set = {
        (pair.get("doc"), pair.get("page")) for pair in expected_pairs
    }
    answerable = bool(record.get("answerable", True))

    citation_details: list[dict] = []
    fabricated_citations: list[dict] = []
    located_count = 0
    metadata_ok_count = 0
    expected_page_match_count = 0
    for index, citation in enumerate(citations, start=1):
        doc = citation.get("doc")
        page = citation.get("pageNumber")
        if isinstance(page, float) and page.is_integer():
            page = int(page)
        quote = str(citation.get("quote") or citation.get("text") or "")
        report_id = citation.get("reportId")
        info = report_map.get(doc) if doc else None
        expected_report_id = info.get("reportId") if info else None
        page_count = None
        if doc and info:
            try:
                page_count = pdf_cache.page_count(doc)
            except Exception:
                page_count = info.get("pageCount")
        page_valid = bool(
            doc and info and isinstance(page, int) and not isinstance(page, bool)
            and page_count and 1 <= page <= page_count
        )
        page_text = pdf_cache.page_text(doc, page) if page_valid else ""
        locatable = bool(page_valid and quote.strip() and locate_quote_on_page(page_text, quote))
        metadata_ok = bool(
            doc and info and page_valid
            and (report_id == expected_report_id if report_id is not None else False)
            and citation.get("chunkId")
        )
        expected_page_match = bool((doc, page) in expected_set) if answerable else False
        reasons: list[str] = []
        fabricated = False
        if not doc or not info:
            fabricated = True
            reasons.append("unknown document")
        elif not page_valid:
            fabricated = True
            reasons.append("page missing or out of range")
        elif not quote.strip():
            fabricated = True
            reasons.append("empty quote")
        elif not locatable:
            # Not on cited page: is the quote anywhere in the cited document?
            found_elsewhere = False
            if page_count:
                try:
                    found_elsewhere = _quote_found_elsewhere(
                        pdf_cache, doc, page, quote, page_count,
                    )
                except Exception:
                    found_elsewhere = False
            if found_elsewhere:
                reasons.append("quote exists in document but not on cited page")
            else:
                fabricated = True
                reasons.append("quote not found anywhere in cited document")
        if not metadata_ok:
            reasons.append("metadata mismatch or missing chunkId/reportId")
        if locatable:
            located_count += 1
        if metadata_ok:
            metadata_ok_count += 1
        if expected_page_match:
            expected_page_match_count += 1
        detail = {
            "index": index,
            "chunkId": citation.get("chunkId"),
            "documentId": citation.get("documentId"),
            "doc": doc,
            "page": page,
            "reportId": report_id,
            "expectedReportId": expected_report_id,
            "quotePreview": norm_ws(quote)[:160],
            "quoteLocatable": locatable,
            "metadataOk": metadata_ok,
            "expectedPageMatch": expected_page_match,
            "fabricated": fabricated,
            "reasons": reasons,
        }
        citation_details.append(detail)
        if fabricated:
            fabricated_citations.append(detail)

    # ---- Claim / numeric / unit verification ---------------------------
    claims_detail: list[dict] = []
    unit_preservation = {
        "checked": 0, "preserved": 0, "rate": None, "missingUnits": [],
    }
    if ask_ok and answer.strip() and not insufficient:
        citations_evidence_parts = []
        evidence_by_id: dict[str, list[str]] = {}
        for citation in citations:
            doc = citation.get("doc")
            page = citation.get("pageNumber")
            quote = str(citation.get("quote") or citation.get("text") or "")
            parts = [quote] if quote else []
            if doc:
                page_text = pdf_cache.page_text(doc, page)
                if page_text:
                    parts.append(page_text)
            joined = "\n".join(parts)
            citations_evidence_parts.append(joined)
            evidence_id = citation.get("evidenceId")
            if evidence_id:
                evidence_by_id.setdefault(str(evidence_id), []).append(joined)
        all_evidence = "\n".join(citations_evidence_parts)
        unit_preservation = unit_preservation_from_evidence(answer, all_evidence)
        claims = split_claims(answer, ask.get("claims"))
        for claim in claims:
            claim_text = str(claim.get("text") or "")
            evidence_text = all_evidence
            if claim.get("source") == "structured_claim":
                ids = [str(i) for i in (claim.get("evidenceIds") or [])]
                matched = [evidence_by_id[i] for i in ids if i in evidence_by_id]
                if matched:
                    evidence_text = "\n".join("\n".join(parts) for parts in matched)
            support = claim_evidence_support(claim_text, evidence_text)
            quantities = extract_quantities(claim_text)
            numeric_check = verify_quantities_in_text(quantities, evidence_text)
            claims_detail.append({
                "text": norm_ws(claim_text)[:260],
                "source": claim.get("source"),
                "supported": support["supported"],
                "lexicalCoverage": support["lexicalCoverage"],
                "numericCompleteness": numeric_check["valueCompleteness"],
                "unitCompleteness": numeric_check["unitCompleteness"],
                "exactSubstring": support["exactSubstring"],
                "quantityCount": numeric_check["total"],
                "quantityValueFound": numeric_check["valueFound"],
                "unitQuantityTotal": numeric_check["unitTotal"],
                "unitQuantityFound": numeric_check["unitFound"],
                "missingQuantities": [q.get("raw") for q in numeric_check["missing"]],
                "missingUnits": [q.get("raw") for q in numeric_check["missingUnits"]],
            })

    claim_count = len(claims_detail)
    supported_claim_count = sum(1 for c in claims_detail if c["supported"])
    quantities_total = sum(c["quantityCount"] for c in claims_detail)
    quantities_found = sum(c["quantityValueFound"] for c in claims_detail)
    units_total = sum(c["unitQuantityTotal"] for c in claims_detail)
    units_found = sum(c["unitQuantityFound"] for c in claims_detail)

    return {
        "id": record.get("id"),
        "split": record.get("split"),
        "category": record.get("category"),
        "query": record.get("query"),
        "answerable": answerable,
        "askOk": ask_ok,
        "askError": ask.get("error"),
        "insufficientEvidence": ask.get("insufficientEvidence"),
        "answerPreview": norm_ws(answer)[:300],
        "citationCount": len(citations),
        "citationDetails": citation_details,
        "fabricatedCitationCount": len(fabricated_citations),
        "fabricatedCitations": fabricated_citations,
        "claimCount": claim_count,
        "supportedClaimCount": supported_claim_count,
        "conclusionEvidenceSupportRate": (
            round(supported_claim_count / claim_count, 4) if claim_count else None
        ),
        "claims": claims_detail,
        "numericTotal": quantities_total,
        "numericFound": quantities_found,
        "numericCompletenessRate": (
            round(quantities_found / quantities_total, 4) if quantities_total else None
        ),
        "unitTotal": units_total,
        "unitFound": units_found,
        "unitCompletenessRate": (
            round(units_found / units_total, 4) if units_total else None
        ),
        "unitPreservation": {
            "checked": unit_preservation.get("checked", 0),
            "preserved": unit_preservation.get("preserved", 0),
            "rate": unit_preservation.get("rate"),
        },
    }


def compute_citation_metrics(
    records: list[dict],
    *,
    pdf_cache: PDFTextCache | None = None,
    manifest: dict | None = None,
) -> dict:
    own_cache = pdf_cache is None
    cache = pdf_cache or PDFTextCache()
    report_map = _manifest_report_map(manifest)
    try:
        per_query = [
            compute_query_citation(record, cache, report_map)
            for record in records
        ]
    finally:
        if own_cache:
            cache.close()

    total_citations = sum(q["citationCount"] for q in per_query)
    total_located = sum(
        1 for q in per_query for c in q["citationDetails"] if c["quoteLocatable"]
    )
    total_metadata_ok = sum(
        1 for q in per_query for c in q["citationDetails"] if c["metadataOk"]
    )
    answerable_citations = sum(
        q["citationCount"] for q in per_query if q["answerable"]
    )
    expected_page_matches = sum(
        1 for q in per_query if q["answerable"]
        for c in q["citationDetails"] if c["expectedPageMatch"]
    )
    fabricated_count = sum(q["fabricatedCitationCount"] for q in per_query)
    unlocatable_count = total_citations - total_located

    # Conclusion/claim support + numeric/unit verifications over claims
    total_claims = sum(q["claimCount"] for q in per_query)
    supported_claims = sum(q["supportedClaimCount"] for q in per_query)
    numeric_total = sum(q["numericTotal"] for q in per_query)
    numeric_found = sum(q["numericFound"] for q in per_query)
    unit_total = sum(q["unitTotal"] for q in per_query)
    unit_found = sum(q["unitFound"] for q in per_query)
    preservation_checked = sum(q["unitPreservation"]["checked"] for q in per_query)
    preservation_preserved = sum(q["unitPreservation"]["preserved"] for q in per_query)

    # examples of failures (bounded)
    fabricated_details = [
        {
            "id": q["id"],
            "citationIndex": c["index"],
            "doc": c["doc"],
            "page": c["page"],
            "reasons": c["reasons"],
            "quotePreview": c["quotePreview"],
        }
        for q in per_query for c in q["fabricatedCitations"]
    ][:50]
    missing_numeric_examples = [
        {"id": q["id"], "claim": c["text"][:120], "missing": c["missingQuantities"]}
        for q in per_query for c in q["claims"]
        if c["missingQuantities"]
    ][:30]
    missing_unit_examples = [
        {"id": q["id"], "claim": c["text"][:120], "missing": c["missingUnits"]}
        for q in per_query for c in q["claims"]
        if c["missingUnits"]
    ][:30]

    metrics = {
        "citationLocatableRate": {
            "label": "引文可定位率（quote 在引用物理页精确可定位）",
            **safe_rate(total_located, total_citations),
            "unlocatable": unlocatable_count,
        },
        "citationCorrectPageRate": {
            "label": "正确页码率（引文 doc#page 命中标准答案 expectedPairs）",
            **safe_rate(expected_page_matches, answerable_citations),
            "note": "分母为有答案题的引文总数；无答案题引文单独计入虚假引用检查",
        },
        "citationMetadataValidRate": {
            "label": "引文元数据一致率（documentId/reportId/chunkId/页码范围）",
            **safe_rate(total_metadata_ok, total_citations),
        },
        "conclusionEvidenceSupportRate": {
            "label": "结论证据支持率（声明-引用证据词面+数值启发式）",
            **safe_rate(supported_claims, total_claims),
            "metricType": "heuristic_claim_evidence_support_not_nli",
            "note": "非语义蕴含判定，需人工复核",
        },
        "numericCompletenessRate": {
            "label": "数值完整率（回答声明中的数值在引用证据中存在）",
            **safe_rate(numeric_found, numeric_total),
            "metricType": "heuristic_numeric_presence",
            "missingExamples": missing_numeric_examples,
        },
        "unitCompletenessRate": {
            "label": "单位完整率（回答声明中带单位数值的单位在引用证据中存在）",
            **safe_rate(unit_found, unit_total),
            "metricType": "heuristic_unit_presence",
            "missingExamples": missing_unit_examples,
        },
        "unitPreservationRate": {
            "label": "单位保留率（引用证据中有单位的数值，回答中仍保留单位）",
            **safe_rate(preservation_preserved, preservation_checked),
            "metricType": "heuristic_unit_presence",
        },
        "fabricatedCitationCount": {
            "label": "虚构引用数（未知文档/非法页/空引文/引文在文档中不存在）",
            "value": fabricated_count,
            "totalCitations": total_citations,
            "details": fabricated_details,
        },
        "unlocatableOnCitedPageCount": {
            "label": "引用页不可定位数（引文未能在其引用页精确定位）",
            "value": unlocatable_count,
            "totalCitations": total_citations,
        },
    }

    by_category: dict[str, dict] = {}
    grouped: dict[str, list[dict]] = defaultdict(list)
    for q in per_query:
        grouped[str(q.get("category"))].append(q)
    for category, items in sorted(grouped.items()):
        cits = sum(q["citationCount"] for q in items)
        located = sum(1 for q in items for c in q["citationDetails"] if c["quoteLocatable"])
        fab = sum(q["fabricatedCitationCount"] for q in items)
        claims = sum(q["claimCount"] for q in items)
        supported = sum(q["supportedClaimCount"] for q in items)
        num_total = sum(q["numericTotal"] for q in items)
        num_found = sum(q["numericFound"] for q in items)
        unit_total = sum(q["unitTotal"] for q in items)
        unit_found = sum(q["unitFound"] for q in items)
        by_category[category] = {
            "queries": len(items),
            "citations": cits,
            "citationLocatableRate": round(located / cits, 4) if cits else None,
            "conclusionEvidenceSupportRate": round(supported / claims, 4) if claims else None,
            "numericCompletenessRate": round(num_found / num_total, 4) if num_total else None,
            "unitCompletenessRate": round(unit_found / unit_total, 4) if unit_total else None,
            "fabricatedCitationCount": fab,
        }

    by_split: dict[str, dict] = {}
    split_grouped: dict[str, list[dict]] = defaultdict(list)
    for q in per_query:
        split_grouped[str(q.get("split"))].append(q)
    for split, items in sorted(split_grouped.items()):
        cits = sum(q["citationCount"] for q in items)
        located = sum(1 for q in items for c in q["citationDetails"] if c["quoteLocatable"])
        by_split[split] = {
            "queries": len(items),
            "citations": cits,
            "citationLocatableRate": round(located / cits, 4) if cits else None,
            "fabricatedCitationCount": sum(q["fabricatedCitationCount"] for q in items),
        }

    return {
        "metrics": metrics,
        "byCategory": by_category,
        "bySplit": by_split,
        "counts": {
            "totalQueries": len(per_query),
            "answerableQueries": sum(1 for q in per_query if q["answerable"]),
            "unanswerableQueries": sum(1 for q in per_query if not q["answerable"]),
            "totalCitations": total_citations,
            "answerableCitations": answerable_citations,
            "citationsOnUnanswerableQueries": total_citations - answerable_citations,
            "totalClaims": total_claims,
            "fabricatedCitations": fabricated_count,
        },
        "perQuery": per_query,
    }


def build_citation_report(
    records: list[dict],
    *,
    variant: dict,
    split: str,
    top_k: int,
    capabilities: dict,
    project: dict,
    duration_seconds: float,
    manifest: dict | None = None,
    pdf_cache: PDFTextCache | None = None,
) -> dict:
    computed = compute_citation_metrics(
        records, pdf_cache=pdf_cache, manifest=manifest,
    )
    return {
        "meta": {
            "evaluation": "p25_citation",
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
        },
        **computed,
        "limitations": [
            WARNING,
            "引文定位使用物理页文本精确子串比对（空白归一化 + 紧凑回退），不做模糊匹配。",
            "结论证据支持率、数值/单位完整率为词面与数值存在性启发式，不是语义蕴含判定。",
            "正确页码率以合成夹具人工标注的 expectedPairs 为唯一 ground truth。",
            "所有回答均为本地 extractive 模式（answerMode=extractive），付费 API 调用 = 0。",
        ],
    }


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    metrics = report["metrics"]
    counts = report["counts"]
    lines: list[str] = []
    lines.append("# P2.5 引文核验评测报告")
    lines.append("")
    lines.append(f"> **{WARNING}**")
    lines.append("")
    lines.append(f"- 方案：`{meta['variant']}` — {meta.get('variantLabel')}")
    lines.append(f"- 数据集：`{meta['datasetId']}` · split=`{meta['split']}` · Top-K={meta['topK']}")
    lines.append(f"- 时间：{meta['timestamp']}；耗时：{meta['durationSeconds']}s；付费 API 调用：{meta['paidApiCalls']}")
    lines.append(f"- 请求参数（ask）：`{json.dumps(meta['optionsRequested'].get('ask'), ensure_ascii=False)}`")
    lines.append("")

    def fmt_metric(metric: dict) -> str:
        numerator = metric.get("numerator")
        denominator = metric.get("denominator")
        value = metric.get("value")
        if numerator is None:
            return str(value)
        pct = "n/a" if value is None else f"{value * 100:.1f}%"
        return f"{numerator}/{denominator} ({pct})"

    lines.append("## 核心引文指标")
    lines.append("")
    lines.append("| 指标 | 结果 | 口径 |")
    lines.append("| --- | --- | --- |")
    for key, metric in metrics.items():
        label = metric.get("label", key)
        if key == "fabricatedCitationCount":
            lines.append(f"| {label} | {metric['value']}（总引文 {metric['totalCitations']}） | 未知文档/非法页/空引文/引用文档中不存在 |")
        else:
            lines.append(f"| {label} | {fmt_metric(metric)} | {metric.get('note', metric.get('metricType', ''))} |")
    lines.append("")
    lines.append(
        f"- 题数：总 {counts['totalQueries']}；有答案 {counts['answerableQueries']}；无答案 {counts['unanswerableQueries']}；"
        f"引文总数 {counts['totalCitations']}（有答案题 {counts['answerableCitations']}，无答案题 {counts['citationsOnUnanswerableQueries']}）；"
        f"声明总数 {counts['totalClaims']}"
    )
    lines.append("")

    lines.append("## 分类指标")
    lines.append("")
    lines.append("| 类别 | 题数 | 引文数 | 可定位率 | 结论证据支持率 | 数值完整率 | 单位完整率 | 虚构引用数 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for category, row in report["byCategory"].items():
        def fmt(value):
            return "n/a" if value is None else f"{value:.4f}"
        lines.append(
            f"| {category} | {row['queries']} | {row['citations']} | "
            f"{fmt(row['citationLocatableRate'])} | {fmt(row['conclusionEvidenceSupportRate'])} | "
            f"{fmt(row['numericCompletenessRate'])} | {fmt(row['unitCompletenessRate'])} | "
            f"{row['fabricatedCitationCount']} |"
        )
    lines.append("")

    lines.append("## 逐题明细")
    lines.append("")
    lines.append("| ID | 类别 | 引文数 | 可定位 | 元数据有效 | 虚构 | 声明支持 | 数值完整 | 单位完整 | 答案预览 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for item in report["perQuery"]:
        loc = sum(1 for c in item["citationDetails"] if c["quoteLocatable"])
        meta_ok = sum(1 for c in item["citationDetails"] if c["metadataOk"])
        def fmt(value):
            return "n/a" if value is None else f"{value:.3f}"
        lines.append(
            f"| {item['id']} | {item.get('category')} | {item['citationCount']} | {loc} | "
            f"{meta_ok} | {item['fabricatedCitationCount']} | "
            f"{fmt(item['conclusionEvidenceSupportRate'])} | {fmt(item['numericCompletenessRate'])} | "
            f"{fmt(item['unitCompletenessRate'])} | "
            f"{item.get('answerPreview', '')[:70].replace('|', '/')} |"
        )
    lines.append("")
    fabricated = metrics["fabricatedCitationCount"].get("details") or []
    if fabricated:
        lines.append("## 虚构 / 不可定位引文示例")
        lines.append("")
        lines.append("| 题号 | 引文# | 文档 | 页 | 原因 | 引文预览 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for detail in fabricated[:30]:
            lines.append(
                f"| {detail['id']} | {detail['citationIndex']} | {detail['doc']} | {detail['page']} | "
                f"{'; '.join(detail['reasons'])} | {detail['quotePreview'][:80].replace('|', '/')} |"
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
    json_out: Path | None = None,
    md_out: Path | None = None,
) -> dict:
    ensure_fixtures()
    queries = load_queries(split)
    variants = variant_definitions(candidate_k=candidate_k)
    if variant_name not in variants:
        raise ValueError(f"unknown variant: {variant_name}; choices={sorted(variants)}")
    variant = variants[variant_name]
    started = time.time()
    with temporary_stack(prefix=f"p25_citation_{variant_name}_") as (stack, data_dir, _tmp):
        capabilities = stack.module_status()
        project = setup_p25_project(stack)
        records = run_queries(
            stack, project, queries, variant,
            top_k=top_k, include_ask=True, measure_embedding=False,
        )
        report = build_citation_report(
            records, variant=variant, split=split, top_k=top_k,
            capabilities=capabilities, project=project,
            duration_seconds=time.time() - started,
            manifest=project.get("manifest"),
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = timestamp_tag()
    json_path = json_out or (out_dir / f"citation_{split}_{variant_name}_{tag}.json")
    md_path = md_out or (out_dir / f"citation_{split}_{variant_name}_{tag}.md")
    write_json(json_path, report)
    md_path.write_text(render_markdown(report), encoding="utf-8")
    write_json(out_dir / f"citation_{split}_{variant_name}_latest.json", report)
    (out_dir / f"citation_{split}_{variant_name}_latest.md").write_text(
        render_markdown(report), encoding="utf-8",
    )
    metrics = report["metrics"]
    return {
        "json": str(json_path),
        "markdown": str(md_path),
        "citationLocatableRate": metrics["citationLocatableRate"]["value"],
        "citationCorrectPageRate": metrics["citationCorrectPageRate"]["value"],
        "conclusionEvidenceSupportRate": metrics["conclusionEvidenceSupportRate"]["value"],
        "numericCompletenessRate": metrics["numericCompletenessRate"]["value"],
        "unitCompletenessRate": metrics["unitCompletenessRate"]["value"],
        "fabricatedCitationCount": metrics["fabricatedCitationCount"]["value"],
        "counts": report["counts"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="P2.5 synthetic citation verification evaluation")
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--variant", default="baseline",
                        choices=sorted(variant_definitions().keys()))
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--candidate-k", type=int, default=20)
    parser.add_argument("--out-dir", type=Path, default=REPORTS_DIR)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        summary = run(
            split=args.split, variant_name=args.variant, top_k=args.top_k,
            candidate_k=args.candidate_k, out_dir=args.out_dir,
            json_out=args.json_out, md_out=args.md_out,
        )
    except ServiceUnavailable as exc:
        print(f"P2.5 服务不可用: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
