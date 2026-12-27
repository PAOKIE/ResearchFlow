#!/usr/bin/env python3
"""ResearchFlow P2.6 four-variant ablation benchmark.

Runs the four required ablation variants with the local ONNX
``paraphrase-multilingual-MiniLM-L12-v2`` embedder and ``heuristic`` reranker,
in extractive local mode (0 paid API calls):

  A  hybrid_qe_heuristic    use_multi_query=False, document_aware=False, dynamic_evidence=False
  B  plus_dynamic_evidence  dynamic_evidence=True
  C  plus_multi_query       dynamic_evidence=True, use_multi_query=True
  D  plus_doc_aware         dynamic_evidence=True, use_multi_query=True, document_aware=True

Evaluates:
  - original dev (30Q), holdout (30Q), all (60Q = dev+holdout)
  - new blind set (24Q) in evaluation/p26/datasets/blind_queries.json

Metrics per split (with numerators/denominators):
  Recall@1/5, MRR, nDCG@5, valid answer rate, unanswerable correct refusal
  rate, citation locatable rate, citation correct page rate, multi-evidence
  full coverage rate, fabricated citation count, mean retrieval/response latency.

Output:
  evaluation/p26/reports/ablation_p26.json

Option compatibility:
  P2.6 options are passed signature-aware to retrieval.search / knowledge.ask
  (and any accepted aliases). Unsupported options are recorded truthfully in
  callMeta and surfaced in ``optionApplication`` warnings; nothing is faked.
"""

from __future__ import annotations

import argparse
import gc
import inspect
import json
import platform
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
EVAL_P25 = ROOT / "evaluation" / "p25"
P25_FIXTURES = EVAL_P25 / "fixtures"
DEV_PATH = EVAL_P25 / "datasets" / "dev_queries.json"
HOLDOUT_PATH = EVAL_P25 / "datasets" / "holdout_queries.json"
BLIND_PATH = HERE / "datasets" / "blind_queries.json"
DEFAULT_OUT = HERE / "reports" / "ablation_p26.json"

for _p in (str(ROOT), str(EVAL_P25), str(EVAL_P25 / "fixtures")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from p25_adapter import (  # noqa: E402
    P25Stack,
    ServiceUnavailable,
    normalize_ask_result,
    normalize_search_result,
    extract_stage_timings,
    _as_mapping,
    _find_callable,
)
from p2_adapter import pick  # noqa: E402
import common as p25common  # noqa: E402
from common import PDFTextCache, ensure_fixtures, latency_summary, norm_ws  # noqa: E402
import runner as p25runner  # noqa: E402
from evaluate_retrieval import compute_query_retrieval  # noqa: E402
from evaluate_citation import _manifest_report_map, compute_query_citation  # noqa: E402

DEFAULT_TOP_K = 5
DEFAULT_CANDIDATE_K = 20
P26_OPTION_KEYS = ("use_multi_query", "document_aware", "dynamic_evidence")

# ---------------------------------------------------------------------------
# Signature-aware option invocation (extends P2.5 adapter with P2.6 options)
# ---------------------------------------------------------------------------

BASE_PARAM_ALIASES: dict[str, tuple[str, ...]] = {
    "project_id": ("project_id", "projectId", "pid", "project"),
    "query": ("query", "question", "q", "text", "query_text", "search_query"),
    "top_k": ("top_k", "topK", "k", "limit", "n_results", "count"),
    "search_mode": ("search_mode", "searchMode", "mode", "retrieval_mode"),
    "document_ids": ("document_ids", "documentIds", "doc_ids", "docIds"),
    "answer_mode": ("answer_mode", "answerMode"),
    "confirmed_live": ("confirmed_live", "confirmedLive"),
    "service": ("service", "retrieval_service", "search_service"),
    "db_path": ("db_path", "dbPath", "database_path", "sqlite_path"),
    "embedder": ("embedder",),
}

OPTIONAL_PARAM_ALIASES: dict[str, tuple[str, ...]] = {
    "reranker_mode": ("reranker_mode", "rerankerMode"),
    "use_expansion": ("use_expansion", "useExpansion"),
    "candidate_k": ("candidate_k", "candidateK"),
    "response_style": ("response_style", "responseStyle"),
    "max_context_tokens": ("max_context_tokens", "maxContextTokens"),
    "query_analysis": ("query_analysis", "queryAnalysis"),
    "expanded_query": ("expanded_query", "expandedQuery"),
    "retrieve_only": ("retrieve_only", "retrieveOnly"),
    # P2.6 additions
    "use_multi_query": ("use_multi_query", "useMultiQuery"),
    "document_aware": ("document_aware", "documentAware"),
    "dynamic_evidence": ("dynamic_evidence", "dynamicEvidence"),
    "section_filter": ("section_filter", "sectionFilter"),
    "method_filter": ("method_filter", "methodFilter"),
    "experiment_type_filter": ("experiment_type_filter", "experimentTypeFilter"),
    "max_citations": ("max_citations", "maxCitations"),
}


def _norm_name(name: str) -> str:
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


_BASE_LOOKUP = {_norm_name(alias): canon for canon, aliases in BASE_PARAM_ALIASES.items() for alias in aliases}
_OPT_LOOKUP = {_norm_name(alias): canon for canon, aliases in OPTIONAL_PARAM_ALIASES.items() for alias in aliases}


def invoke_with_options_p26(fn, base_args: dict, options: dict | None = None, *, owner: str = "") -> tuple[object, dict]:
    options = dict(options or {})
    meta = {
        "owner": owner,
        "callable": getattr(fn, "__qualname__", getattr(fn, "__name__", str(fn))),
        "optionsRequested": sorted(options.keys()),
        "optionsApplied": [],
        "optionsUnsupported": [],
        "parameterNames": [],
        "hasVarKwargs": False,
    }
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        signature = None
    if signature is None:
        result = fn(**base_args)
        meta["optionsUnsupported"] = sorted(options.keys())
        meta["signatureAvailable"] = False
        return result, meta
    meta["signatureAvailable"] = True
    params = list(signature.parameters.values())
    meta["parameterNames"] = [p.name for p in params]
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    meta["hasVarKwargs"] = has_var_kw
    kwargs: dict = {}
    positional: list = []
    applied: set[str] = set()
    missing: list[str] = []
    for param in params:
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        norm = _norm_name(param.name)
        base_key = _BASE_LOOKUP.get(norm)
        opt_key = _OPT_LOOKUP.get(norm)
        value = None
        matched = False
        if base_key is not None and base_key in base_args:
            value = base_args[base_key]
            matched = True
        elif opt_key is not None and opt_key in options:
            value = options[opt_key]
            matched = True
            applied.add(opt_key)
        if matched:
            if param.kind == inspect.Parameter.POSITIONAL_ONLY:
                positional.append(value)
            else:
                kwargs[param.name] = value
        elif param.default is inspect.Parameter.empty:
            missing.append(param.name)
    if missing and not has_var_kw:
        raise ServiceUnavailable(f"{owner or meta['callable']} 缺少必要参数: {', '.join(missing)}")
    if has_var_kw:
        for key, value in options.items():
            if key in applied:
                continue
            kwargs.setdefault(key, value)
            applied.add(key)
    meta["optionsApplied"] = sorted(k for k in applied if k in options)
    meta["optionsUnsupported"] = sorted(set(options) - applied)
    result = fn(*positional, **kwargs) if positional else fn(**kwargs)
    return result, meta


_SEARCH_NAMES = [
    "search", "search_chunks", "retrieve", "query_chunks", "hybrid_search",
    "keyword_search", "vector_search", "search_knowledge",
]
_ASK_NAMES = [
    "ask", "answer", "ask_question", "query", "answer_question",
    "extractive_answer", "search_and_answer",
]


class P26Stack(P25Stack):
    """P25Stack with P2.6 options-aware search/ask invocation."""

    def search_extended(self, project_id, query, *, top_k=5, search_mode="hybrid", options=None, document_ids=None):
        base_args = {
            "project_id": project_id,
            "query": query,
            "top_k": top_k,
            "search_mode": search_mode,
            "document_ids": document_ids or [],
        }
        errors = []
        for owner in (("retrieval", self.retrieval), ("knowledge", self.knowledge)):
            fn, label = _find_callable([owner], _SEARCH_NAMES)
            if fn is None:
                continue
            try:
                result, call_meta = invoke_with_options_p26(fn, base_args, options, owner=label)
            except ServiceUnavailable as exc:
                errors.append(str(exc))
                continue
            except Exception as exc:
                errors.append(f"{label}: {type(exc).__name__}: {exc}")
                continue
            normalized = normalize_search_result(result)
            call_meta["serviceCall"] = "search"
            return normalized, call_meta
        if errors:
            raise ServiceUnavailable("；".join(errors[-3:]))
        raise ServiceUnavailable("未找到检索方法: " + ", ".join(_SEARCH_NAMES))

    def ask_extended(self, project_id, query, *, top_k=5, search_mode="hybrid", answer_mode="extractive",
                     options=None, document_ids=None):
        base_args = {
            "project_id": project_id,
            "query": query,
            "top_k": top_k,
            "search_mode": search_mode,
            "answer_mode": answer_mode,
            "confirmed_live": False,
            "document_ids": document_ids or [],
            "service": self.retrieval,
            "db_path": getattr(self.retrieval, "db_path", None),
            "embedder": getattr(self.retrieval, "embedder", None),
        }
        errors = []
        for owner in (("knowledge", self.knowledge), ("retrieval", self.retrieval)):
            fn, label = _find_callable([owner], _ASK_NAMES)
            if fn is None:
                continue
            try:
                result, call_meta = invoke_with_options_p26(fn, base_args, options, owner=label)
            except ServiceUnavailable as exc:
                errors.append(str(exc))
                continue
            except Exception as exc:
                errors.append(f"{label}: {type(exc).__name__}: {exc}")
                continue
            normalized = normalize_ask_result(result)
            call_meta["serviceCall"] = "ask"
            return normalized, call_meta
        if errors:
            raise ServiceUnavailable("；".join(errors[-3:]))
        raise ServiceUnavailable("未找到问答方法: " + ", ".join(_ASK_NAMES))


# ---------------------------------------------------------------------------
# Variant definitions
# ---------------------------------------------------------------------------

def variant_definitions(candidate_k: int = DEFAULT_CANDIDATE_K) -> dict[str, dict]:
    common_opts = {
        "use_expansion": True,
        "reranker_mode": "heuristic",
        "candidate_k": candidate_k,
    }

    def opts(**overrides):
        result = dict(common_opts)
        result.update(overrides)
        return result

    base = {
        "use_multi_query": False,
        "document_aware": False,
        "dynamic_evidence": False,
    }
    return {
        "A": {
            "key": "A",
            "name": "hybrid_qe_heuristic",
            "label": "A: Hybrid + Query Expansion + Heuristic (P2.5 baseline)",
            "description": "原有 Hybrid + Query Expansion + heuristic 重排序；关闭 multi-query / document-aware / dynamic evidence。",
            "searchOptions": opts(**base),
            "askOptions": opts(**base),
        },
        "B": {
            "key": "B",
            "name": "plus_dynamic_evidence",
            "label": "B: A + Dynamic Evidence Selection",
            "description": "在 A 基础上开启 dynamic_evidence=True（动态证据选择，不再硬凑 3 条引文）。",
            "searchOptions": opts(**{**base, "dynamic_evidence": True}),
            "askOptions": opts(**{**base, "dynamic_evidence": True}),
        },
        "C": {
            "key": "C",
            "name": "plus_multi_query",
            "label": "C: B + Multi-query Retrieval",
            "description": "在 B 基础上开启 use_multi_query=True（多子查询检索）。",
            "searchOptions": opts(**{**base, "dynamic_evidence": True, "use_multi_query": True}),
            "askOptions": opts(**{**base, "dynamic_evidence": True, "use_multi_query": True}),
        },
        "D": {
            "key": "D",
            "name": "plus_doc_aware",
            "label": "D: C + Document-aware Retrieval",
            "description": "在 C 基础上开启 document_aware=True（文档类型识别、章节加权、多文献配额与章节优先）。",
            "searchOptions": opts(**{**base, "dynamic_evidence": True, "use_multi_query": True, "document_aware": True}),
            "askOptions": opts(**{**base, "dynamic_evidence": True, "use_multi_query": True, "document_aware": True}),
        },
    }


# ---------------------------------------------------------------------------
# Dataset loading / validation
# ---------------------------------------------------------------------------

def load_datasets() -> tuple[list[dict], dict]:
    meta = {}
    queries: list[dict] = []
    for split, path in (("dev", DEV_PATH), ("holdout", HOLDOUT_PATH), ("blind", BLIND_PATH)):
        if not path.is_file():
            raise FileNotFoundError(f"dataset missing: {path}")
        dataset = json.loads(path.read_text(encoding="utf-8"))
        items = dataset.get("queries") or []
        for item in items:
            q = dict(item)
            q["split"] = split
            q.setdefault("category", "unknown")
            queries.append(q)
        meta[split] = {
            "path": str(path),
            "datasetId": dataset.get("datasetId"),
            "labelSource": dataset.get("labelSource"),
            "totalQueries": len(items),
            "categoryCounts": dataset.get("categoryCounts"),
            "splitCount": dataset.get("splitCount"),
            "splitFieldOverriddenTo": split,
        }
    return queries, meta


def validate_queries(queries: list[dict], fixtures_dir: Path = P25_FIXTURES) -> dict:
    manifest = ensure_fixtures(fixtures_dir)
    manifest_map = {f["filename"]: f for f in manifest["fixtures"]}
    cache = PDFTextCache(fixtures_dir)
    errors: list[str] = []
    quotes_checked = 0
    pairs_checked = 0
    try:
        for q in queries:
            qid = q.get("id")
            pairs = q.get("expectedPairs") or []
            for pair in pairs:
                pairs_checked += 1
                doc = pair.get("doc")
                page = pair.get("page")
                if doc not in manifest_map:
                    errors.append(f"{qid}: unknown expected doc {doc}")
                    continue
                if pair.get("reportId") != manifest_map[doc].get("reportId"):
                    errors.append(f"{qid}: reportId mismatch for {doc}")
                total = manifest_map[doc].get("pageCount") or cache.page_count(doc)
                if not isinstance(page, int) or page < 1 or page > int(total):
                    errors.append(f"{qid}: page out of range {doc}#{page}")
            for ev in q.get("evidenceQuotes") or []:
                quotes_checked += 1
                doc = ev.get("doc")
                page = ev.get("page")
                quote = ev.get("quote") or ""
                if doc not in manifest_map:
                    errors.append(f"{qid}: evidence quote unknown doc {doc}")
                    continue
                if not isinstance(page, int) or page < 1:
                    errors.append(f"{qid}: evidence quote invalid page {page}")
                    continue
                page_text = cache.page_text(doc, page)
                if p25common.compact_ws(quote) not in p25common.compact_ws(page_text):
                    errors.append(f"{qid}: evidence quote not found on {doc}#{page}")
            if not q.get("answerable") and (q.get("expectedDocs") or pairs):
                errors.append(f"{qid}: unanswerable query must not have expected docs/pairs")
    finally:
        cache.close()
    return {
        "ok": not errors,
        "queriesChecked": len(queries),
        "pairsChecked": pairs_checked,
        "quotesChecked": quotes_checked,
        "errors": errors[:80],
    }


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

P26_LABELS = {
    "recallAt1": "Recall@1（expectedPairs doc#page 宏平均）",
    "recallAt5": "Recall@5（expectedPairs doc#page 宏平均）",
    "mrr": "MRR（首个命中期望证据对的排名倒数）",
    "ndcgAt5": "nDCG@5（二值相关性，按 expectedPairs 去重）",
    "multiEvidenceFullCoverageRate": "多证据完整覆盖率（Top-5 命中全部期望证据对的题占比）",
    "validResponseRate": "有效回答率（有答案题：非拒答 + 非空回答 + ≥1 条引文）",
    "unanswerableCorrectRefusalRate": "无答案正确拒答率（显式 insufficientEvidence=True）",
    "citationLocatableRate": "引文可定位率（quote 在引用物理页可精确定位）",
    "citationCorrectPageRate": "正确页码率（引文 doc#page 命中标准答案 expectedPairs）",
    "fabricatedCitationCount": "虚构引用数（未知文档/非法页/空引文/引文在文档中不存在）",
}


def _pct(values: list[float], p: float) -> float | None:
    clean = sorted(float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool))
    if not clean:
        return None
    if len(clean) == 1:
        return round(clean[0], 3)
    k = (len(clean) - 1) * p
    f = int(k)
    c = min(f + 1, len(clean) - 1)
    return round(clean[f] + (clean[c] - clean[f]) * (k - f), 3)


def _latency_stats(values: list[float]) -> dict:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not clean:
        return {"meanMs": None, "p50Ms": None, "p95Ms": None, "count": 0}
    return {
        "meanMs": round(sum(clean) / len(clean), 3),
        "p50Ms": _pct(clean, 0.5),
        "p95Ms": _pct(clean, 0.95),
        "count": len(clean),
    }


def compute_split_metrics(records: list[dict], *, pdf_cache: PDFTextCache, report_map: dict, top_k: int = DEFAULT_TOP_K) -> dict:
    """Compute all required P2.6 metrics for one split."""
    per_query = []
    retrieval_items: list[dict] = []
    citation_details_by_query: dict[str, dict] = {}
    for record in records:
        r = compute_query_retrieval(record, top_k=top_k)
        retrieval_items.append(r)
        citation = compute_query_citation(record, pdf_cache, report_map)
        citation_details_by_query[record.get("id")] = citation
        per_query.append({
            "id": record.get("id"),
            "split": record.get("split"),
            "category": record.get("category"),
            "query": record.get("query"),
            "answerable": bool(record.get("answerable", True)),
            "retrieval": {
                "recallAt1": r.get("recallAt1"),
                "recallAt5": r.get("recallAt5"),
                "mrr": r.get("mrr"),
                "ndcgAt5": r.get("ndcgAt5"),
                "multiEvidenceCoverageAt5": r.get("multiEvidenceCoverageAt5"),
                "expectedCount": r.get("expectedCount"),
            },
            "answer": {
                "ok": bool((record.get("ask") or {}).get("ok")),
                "insufficientEvidence": (record.get("ask") or {}).get("insufficientEvidence"),
                "answerPreview": norm_ws((record.get("ask") or {}).get("answer") or "")[:200],
                "citationCount": (record.get("ask") or {}).get("citationCount"),
                "validResponse": None,
                "explicitRefusal": (record.get("ask") or {}).get("insufficientEvidence") is True,
            },
            "citation": {
                "citationCount": citation.get("citationCount", 0),
                "fabricatedCitationCount": citation.get("fabricatedCitationCount", 0),
                "citationDetails": [
                    {
                        "doc": c.get("doc"),
                        "page": c.get("page"),
                        "quoteLocatable": c.get("quoteLocatable"),
                        "expectedPageMatch": c.get("expectedPageMatch"),
                        "fabricated": c.get("fabricated"),
                    }
                    for c in (citation.get("citationDetails") or [])
                ],
            },
            "latency": {
                "searchMs": (record.get("search") or {}).get("latencyMs"),
                "askMs": (record.get("ask") or {}).get("latencyMs"),
            },
            "options": {
                "searchApplied": ((record.get("search") or {}).get("callMeta") or {}).get("optionsApplied", []),
                "searchUnsupported": ((record.get("search") or {}).get("callMeta") or {}).get("optionsUnsupported", []),
                "askApplied": ((record.get("ask") or {}).get("callMeta") or {}).get("optionsApplied", []),
                "askUnsupported": ((record.get("ask") or {}).get("callMeta") or {}).get("optionsUnsupported", []),
            },
            "searchError": (record.get("search") or {}).get("error"),
            "askError": (record.get("ask") or {}).get("error"),
        })

    answerable = [r for r, p in zip(records, per_query) if r.get("answerable", True)]
    unanswerable = [r for r, p in zip(records, per_query) if not r.get("answerable", True)]
    answerable_items = [i for i in retrieval_items if i.get("answerable") and i.get("expectedCount", 0) > 0]
    multi_items = [i for i in answerable_items if i.get("expectedCount", 0) >= 2 and i.get("multiEvidenceCoverageAt5") is not None]

    def avg(items: list[dict], key: str) -> float | None:
        vals = [i[key] for i in items if isinstance(i.get(key), (int, float)) and not isinstance(i.get(key), bool)]
        return round(sum(vals) / len(vals), 6) if vals else None

    def macro_metric(key: str, label: str) -> dict:
        vals = [i[key] for i in answerable_items if isinstance(i.get(key), (int, float)) and not isinstance(i.get(key), bool)]
        return {
            "label": label,
            "value": round(sum(vals) / len(vals), 6) if vals else None,
            "queries": len(vals),
            "aggregation": "macro_mean_over_answerable_queries",
        }

    # micro numerator/denominator for recall (sum hits / sum expected pairs) as extra context
    micro_expected = sum(i.get("expectedCount", 0) for i in answerable_items)
    micro_hits: dict[int, int] = {}
    for k in (1, 5):
        hits = 0
        for record, item in zip(records, retrieval_items):
            if not (record.get("answerable", True) and item.get("expectedCount", 0) > 0):
                continue
            expected = {(p.get("doc"), p.get("page")) for p in (record.get("expectedPairs") or [])}
            ranked = []
            for chunk in ((record.get("search") or {}).get("chunks") or [])[:k]:
                ranked.append((chunk.get("doc"), chunk.get("page")))
            hits += len(expected.intersection(set(ranked)))
        micro_hits[k] = hits

    multi_full = [i for i in multi_items if i.get("multiEvidenceCoverageAt5", 0) >= 0.999]
    multi_full_rate = {
        "label": P26_LABELS["multiEvidenceFullCoverageRate"],
        "value": round(len(multi_full) / len(multi_items), 6) if multi_items else None,
        "numerator": len(multi_full),
        "denominator": len(multi_items),
        "note": "分母为期望证据对 >=2 的有答案题；分子为 Top-5 命中全部期望证据对的题数",
    }

    # valid answer rate (answerable) and refusal rate (unanswerable)
    valid_count = 0
    false_refusal_count = 0
    ask_error_answerable = 0
    for record in answerable:
        ask = record.get("ask") or {}
        ok = bool(ask.get("ok"))
        insufficient = ask.get("insufficientEvidence") is True
        answer_text = str(ask.get("answer") or "")
        citations = ask.get("citations") or []
        if ok and not insufficient and answer_text.strip() and len(citations) >= 1:
            valid_count += 1
        if ok and insufficient:
            false_refusal_count += 1
        if not ok:
            ask_error_answerable += 1
    correct_refusal = 0
    correct_refusal_lenient = 0
    contamination_unanswered = 0
    for record in unanswerable:
        ask = record.get("ask") or {}
        ok = bool(ask.get("ok"))
        insufficient = ask.get("insufficientEvidence") is True
        citations = ask.get("citations") or []
        answer_text = str(ask.get("answer") or "")
        if ok and insufficient:
            correct_refusal += 1
        if ok and (insufficient or not answer_text.strip() or not citations):
            correct_refusal_lenient += 1
        if ok and not insufficient and answer_text.strip():
            contamination_unanswered += 1

    # citation metrics
    total_citations = 0
    locatable_count = 0
    answerable_citations = 0
    correct_page_matches = 0
    fabricated_count = 0
    fabricated_details: list[dict] = []
    for record, qrow in zip(records, per_query):
        citation = citation_details_by_query.get(record.get("id"), {})
        total_citations += citation.get("citationCount", 0)
        fabricated_count += citation.get("fabricatedCitationCount", 0)
        for c in citation.get("citationDetails") or []:
            if c.get("quoteLocatable"):
                locatable_count += 1
            if c.get("fabricated"):
                fabricated_details.append({
                    "id": record.get("id"),
                    "doc": c.get("doc"),
                    "page": c.get("page"),
                    "reasons": c.get("reasons"),
                    "quotePreview": c.get("quotePreview"),
                })
            if record.get("answerable", True):
                answerable_citations += 1
                if c.get("expectedPageMatch"):
                    correct_page_matches += 1

    # latency
    search_latencies = [
        (r.get("search") or {}).get("latencyMs") for r in records
        if isinstance((r.get("search") or {}).get("latencyMs"), (int, float))
    ]
    ask_latencies = [
        (r.get("ask") or {}).get("latencyMs") for r in records
        if isinstance((r.get("ask") or {}).get("latencyMs"), (int, float))
    ]
    latency = {
        "retrieval": _latency_stats(search_latencies),
        "response": _latency_stats(ask_latencies),
    }

    metrics = {
        "recallAt1": {**macro_metric("recallAt1", P26_LABELS["recallAt1"]),
                      "microNumerator": micro_hits[1], "microDenominator": micro_expected},
        "recallAt5": {**macro_metric("recallAt5", P26_LABELS["recallAt5"]),
                      "microNumerator": micro_hits[5], "microDenominator": micro_expected},
        "mrr": macro_metric("mrr", P26_LABELS["mrr"]),
        "ndcgAt5": macro_metric("ndcgAt5", P26_LABELS["ndcgAt5"]),
        "multiEvidenceFullCoverageRate": multi_full_rate,
        "validResponseRate": {
            "label": P26_LABELS["validResponseRate"],
            "value": round(valid_count / len(answerable), 6) if answerable else None,
            "numerator": valid_count,
            "denominator": len(answerable),
            "falseRefusalCount": false_refusal_count,
            "askErrorCount": ask_error_answerable,
        },
        "unanswerableCorrectRefusalRate": {
            "label": P26_LABELS["unanswerableCorrectRefusalRate"],
            "value": round(correct_refusal / len(unanswerable), 6) if unanswerable else None,
            "numerator": correct_refusal,
            "denominator": len(unanswerable),
            "lenientNumerator": correct_refusal_lenient,
            "unansweredWithAnswerCount": contamination_unanswered,
        },
        "citationLocatableRate": {
            "label": P26_LABELS["citationLocatableRate"],
            "value": round(locatable_count / total_citations, 6) if total_citations else None,
            "numerator": locatable_count,
            "denominator": total_citations,
            "note": "分母为所有成功/失败问答返回的引文总数（含无答案题引文）",
        },
        "citationCorrectPageRate": {
            "label": P26_LABELS["citationCorrectPageRate"],
            "value": round(correct_page_matches / answerable_citations, 6) if answerable_citations else None,
            "numerator": correct_page_matches,
            "denominator": answerable_citations,
            "note": "分母为有答案题的引文总数；无答案题引文不计入此分母，但计入虚构引用检查",
        },
        "fabricatedCitationCount": {
            "label": P26_LABELS["fabricatedCitationCount"],
            "value": fabricated_count,
            "totalCitations": total_citations,
            "details": fabricated_details[:30],
        },
        "meanRetrievalLatencyMs": latency["retrieval"]["meanMs"],
        "meanResponseLatencyMs": latency["response"]["meanMs"],
    }

    return {
        "queryCount": len(records),
        "answerableCount": len(answerable),
        "unanswerableCount": len(unanswerable),
        "metrics": metrics,
        "latency": latency,
        "counts": {
            "totalCitations": total_citations,
            "answerableCitations": answerable_citations,
            "locatableCitations": locatable_count,
            "fabricatedCitations": fabricated_count,
            "multiEvidenceQueries": len(multi_items),
            "askErrors": sum(1 for r in records if not ((r.get("ask") or {}).get("ok"))),
            "searchErrors": sum(1 for r in records if not ((r.get("search") or {}).get("ok"))),
        },
        "perQuery": per_query,
    }


# ---------------------------------------------------------------------------
# Option application tracking
# ---------------------------------------------------------------------------

def analyze_option_application(records: list[dict], variant: dict) -> dict:
    out: dict[str, dict] = {}
    for side in ("search", "ask"):
        requested = dict(variant.get(f"{side}Options") or {})
        applied_counts: Counter = Counter()
        unsupported_counts: Counter = Counter()
        call_count = 0
        ok_count = 0
        owners = set()
        for record in records:
            section = record.get(side) or {}
            meta = section.get("callMeta") or {}
            if not meta:
                continue
            call_count += 1
            if section.get("ok"):
                ok_count += 1
            owners.add(meta.get("callable") or meta.get("owner"))
            for opt in meta.get("optionsApplied") or []:
                applied_counts[opt] += 1
            for opt in meta.get("optionsUnsupported") or []:
                unsupported_counts[opt] += 1
        applied = sorted(applied_counts)
        unsupported = sorted(unsupported_counts)
        missing_requested = sorted(
            k for k, v in requested.items()
            if k in P26_OPTION_KEYS and v is True and k not in applied_counts
        )
        out[side] = {
            "callable": sorted(str(o) for o in owners if o),
            "callCount": call_count,
            "okCount": ok_count,
            "optionsRequested": sorted(requested.keys()),
            "optionsApplied": applied,
            "optionsUnsupported": unsupported,
            "p26OptionsRequestedTrue": sorted(k for k in P26_OPTION_KEYS if requested.get(k) is True),
            "p26OptionsMissing": missing_requested,
        }
    p26_missing = {
        "search": out["search"]["p26OptionsMissing"],
        "ask": out["ask"]["p26OptionsMissing"],
    }
    fully_applied = not p26_missing["search"] and not p26_missing["ask"]
    warnings = []
    if p26_missing["search"]:
        warnings.append(f"search side did not apply P2.6 options: {p26_missing['search']}")
    if p26_missing["ask"]:
        warnings.append(f"ask side did not apply P2.6 options: {p26_missing['ask']}")
    # Non-P2.6 options such as use_expansion/reranker_mode/candidate_k
    for side in ("search", "ask"):
        unsupported_non_p26 = [
            o for o in out[side]["optionsUnsupported"] if o not in P26_OPTION_KEYS
        ]
        if unsupported_non_p26:
            warnings.append(f"{side} side unsupported options: {unsupported_non_p26}")
    return {
        "search": out["search"],
        "ask": out["ask"],
        "p26OptionsMissing": p26_missing,
        "fullyApplied": fully_applied,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Variant execution
# ---------------------------------------------------------------------------

@contextmanager
def temporary_p26_stack(prefix: str = "p26_ablation_"):
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        data_dir = Path(tmp) / "data"
        stack = P26Stack(data_dir)
        try:
            yield stack, data_dir, Path(tmp)
        finally:
            try:
                stack.close()
            except Exception:
                pass
            gc.collect()


def run_variant(
    *,
    variant: dict,
    queries: list[dict],
    top_k: int = DEFAULT_TOP_K,
    pdf_cache: PDFTextCache | None = None,
    report_map: dict | None = None,
    progress: bool = True,
) -> dict:
    started = time.time()
    with temporary_p26_stack(prefix=f"p26_ablation_{variant['name']}_") as (stack, _data_dir, _tmp):
        capabilities = stack.module_status()
        project = p25runner.setup_p25_project(stack, P25_FIXTURES)
        records = p25runner.run_queries(
            stack, project, queries, variant,
            top_k=top_k, include_ask=True, measure_embedding=False,
            progress=progress,
        )
        option_application = analyze_option_application(records, variant)

        by_split: dict[str, list[dict]] = defaultdict(list)
        for record in records:
            by_split[str(record.get("split"))].append(record)
        by_split["all"] = [r for r in records if r.get("split") in ("dev", "holdout")]

        splits_out: dict[str, dict] = {}
        for split_name in ("dev", "holdout", "all", "blind"):
            split_records = by_split.get(split_name, [])
            if not split_records:
                continue
            metrics_result = compute_split_metrics(
                split_records, pdf_cache=pdf_cache, report_map=report_map or {}, top_k=top_k,
            )
            # drop verbose per-query rows from split block (kept at variant level)
            split_out = dict(metrics_result)
            split_out.pop("perQuery", None)
            splits_out[split_name] = split_out

        # compact per-query rows for auditing
        citation_cache: dict[str, dict] = {}
        per_query_rows = []
        for record in records:
            r = compute_query_retrieval(record, top_k=top_k)
            citation = citation_cache.get(record.get("id"))
            if citation is None:
                citation = compute_query_citation(record, pdf_cache, report_map or {})
                citation_cache[record.get("id")] = citation
            ask = record.get("ask") or {}
            req_ranked = []
            expected = {(p.get("doc"), p.get("page")) for p in (record.get("expectedPairs") or [])}
            for idx, chunk in enumerate(((record.get("search") or {}).get("chunks") or [])[:top_k], start=1):
                pair = [chunk.get("doc"), chunk.get("page")]
                req_ranked.append({"rank": idx, "doc": pair[0], "page": pair[1], "hit": (pair[0], pair[1]) in expected})
            per_query_rows.append({
                "id": record.get("id"),
                "split": record.get("split"),
                "category": record.get("category"),
                "answerable": bool(record.get("answerable", True)),
                "expectedCount": r.get("expectedCount"),
                "recallAt1": r.get("recallAt1"),
                "recallAt5": r.get("recallAt5"),
                "mrr": r.get("mrr"),
                "ndcgAt5": r.get("ndcgAt5"),
                "multiEvidenceCoverageAt5": r.get("multiEvidenceCoverageAt5"),
                "expectedPairs": record.get("expectedPairs") or [],
                "top5": req_ranked,
                "searchOk": bool((record.get("search") or {}).get("ok")),
                "askOk": bool(ask.get("ok")),
                "insufficientEvidence": ask.get("insufficientEvidence"),
                "validResponse": bool(
                    ask.get("ok") and ask.get("insufficientEvidence") is not True
                    and str(ask.get("answer") or "").strip() and (ask.get("citations") or [])
                ),
                "citationCount": citation.get("citationCount", 0),
                "fabricatedCitationCount": citation.get("fabricatedCitationCount", 0),
                "citationLocatableCount": sum(1 for c in citation.get("citationDetails") or [] if c.get("quoteLocatable")),
                "citationCorrectPageCount": sum(
                    1 for c in citation.get("citationDetails") or [] if c.get("expectedPageMatch")
                ) if record.get("answerable", True) else 0,
                "answerPreview": norm_ws(ask.get("answer") or "")[:200],
                "searchLatencyMs": (record.get("search") or {}).get("latencyMs"),
                "askLatencyMs": ask.get("latencyMs"),
                "optionsSearchApplied": ((record.get("search") or {}).get("callMeta") or {}).get("optionsApplied", []),
                "optionsSearchUnsupported": ((record.get("search") or {}).get("callMeta") or {}).get("optionsUnsupported", []),
                "optionsAskApplied": (ask.get("callMeta") or {}).get("optionsApplied", []),
                "optionsAskUnsupported": (ask.get("callMeta") or {}).get("optionsUnsupported", []),
                "searchError": (record.get("search") or {}).get("error"),
                "askError": ask.get("error"),
            })

        errors = [
            f"search {row['id']}: {row['searchError']}" for row in per_query_rows if row["searchError"]
        ] + [
            f"ask {row['id']}: {row['askError']}" for row in per_query_rows if row["askError"]
        ]
        # sample observed actual modes
        actual_modes = Counter()
        actual_reranker = Counter()
        actual_embedding = Counter()
        for record in records:
            meta = (record.get("search") or {}).get("meta") or {}
            if meta.get("rerankerModeActual"):
                actual_reranker[str(meta.get("rerankerModeActual"))] += 1
            if meta.get("embeddingModel"):
                actual_embedding[str(meta.get("embeddingModel"))] += 1
            if meta.get("searchModeActual"):
                actual_modes[str(meta.get("searchModeActual"))] += 1

        status = "completed"
        if errors:
            status = "completed_with_errors"
        elif not option_application["fullyApplied"]:
            status = "completed_with_option_warnings"

        return {
            "variant": variant["key"],
            "name": variant["name"],
            "variantLabel": variant["label"],
            "description": variant["description"],
            "status": status,
            "durationSeconds": round(time.time() - started, 3),
            "options": {
                "search": variant.get("searchOptions") or {},
                "ask": variant.get("askOptions") or {},
            },
            "optionApplication": option_application,
            "capabilities": capabilities,
            "index": {
                "indexTimeMs": project.get("indexTimeMs"),
                "setupTimeMs": project.get("setupTimeMs"),
                "documentsIndexed": len(project.get("documents") or {}),
                "indexResultStatus": (project.get("indexResult") or {}).get("status")
                if isinstance(project.get("indexResult"), dict) else None,
            },
            "observed": {
                "searchModeActual": dict(actual_modes),
                "rerankerModeActual": dict(actual_reranker),
                "embeddingModel": dict(actual_embedding),
            },
            "splits": splits_out,
            "perQuery": per_query_rows,
            "errors": errors,
        }


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

def _metric_value(metrics: dict, key: str):
    item = metrics.get(key)
    if isinstance(item, dict):
        return item.get("value")
    return item


def build_comparison_rows(variants_out: dict) -> list[dict]:
    rows = []
    for key, result in variants_out.items():
        for split in ("dev", "holdout", "all", "blind"):
            split_data = (result.get("splits") or {}).get(split)
            if not split_data:
                continue
            m = split_data.get("metrics") or {}
            cp = m.get("citationCorrectPageRate") or {}
            fc = m.get("fabricatedCitationCount") or {}
            me = m.get("multiEvidenceFullCoverageRate") or {}
            rows.append({
                "variant": key,
                "variantName": result.get("name"),
                "split": split,
                "queryCount": split_data.get("queryCount"),
                "recallAt1": _metric_value(m, "recallAt1"),
                "recallAt5": _metric_value(m, "recallAt5"),
                "mrr": _metric_value(m, "mrr"),
                "ndcgAt5": _metric_value(m, "ndcgAt5"),
                "validResponseRate": _metric_value(m, "validResponseRate"),
                "unanswerableCorrectRefusalRate": _metric_value(m, "unanswerableCorrectRefusalRate"),
                "citationLocatableRate": _metric_value(m, "citationLocatableRate"),
                "citationCorrectPageRate": cp.get("value"),
                "citationCorrectPageNumerator": cp.get("numerator"),
                "citationCorrectPageDenominator": cp.get("denominator"),
                "multiEvidenceFullCoverageRate": me.get("value"),
                "multiEvidenceFullCoverageNumerator": me.get("numerator"),
                "multiEvidenceFullCoverageDenominator": me.get("denominator"),
                "fabricatedCitationCount": fc.get("value"),
                "meanRetrievalLatencyMs": m.get("meanRetrievalLatencyMs"),
                "meanResponseLatencyMs": m.get("meanResponseLatencyMs"),
                "p26OptionsFullyApplied": (result.get("optionApplication") or {}).get("fullyApplied"),
            })
    return rows


def build_deltas(rows: list[dict]) -> dict:
    """Delta vs variant A for each split (B-A, C-A, D-A)."""
    index = {(row["variant"], row["split"]): row for row in rows}
    keys = [
        "recallAt1", "recallAt5", "mrr", "ndcgAt5", "validResponseRate",
        "unanswerableCorrectRefusalRate", "citationLocatableRate",
        "citationCorrectPageRate", "multiEvidenceFullCoverageRate",
        "fabricatedCitationCount", "meanRetrievalLatencyMs", "meanResponseLatencyMs",
    ]
    deltas: dict[str, dict] = {}
    for variant in ("B", "C", "D"):
        deltas[variant] = {}
        for split in ("dev", "holdout", "all", "blind"):
            base = index.get(("A", split))
            cur = index.get((variant, split))
            if not base or not cur:
                continue
            delta = {}
            for k in keys:
                b, c = base.get(k), cur.get(k)
                if isinstance(b, (int, float)) and isinstance(c, (int, float)):
                    delta[k] = round(c - b, 6)
                else:
                    delta[k] = None
            deltas[variant][split] = delta
    return deltas


def run_ablation(
    *,
    variants_keys: list[str] | None = None,
    top_k: int = DEFAULT_TOP_K,
    candidate_k: int = DEFAULT_CANDIDATE_K,
    out_path: Path = DEFAULT_OUT,
    progress: bool = True,
) -> dict:
    out_path = Path(out_path)
    definitions = variant_definitions(candidate_k=candidate_k)
    selected = variants_keys or ["A", "B", "C", "D"]
    for key in selected:
        if key not in definitions:
            raise ValueError(f"unknown variant: {key}; choices={sorted(definitions)}")
    queries, dataset_meta = load_datasets()
    validation = validate_queries(queries)
    if not validation["ok"]:
        raise RuntimeError("dataset validation failed: " + " | ".join(validation["errors"][:10]))
    manifest = ensure_fixtures(P25_FIXTURES)
    report_map = _manifest_report_map(manifest)
    pdf_cache = PDFTextCache(P25_FIXTURES)
    warnings: list[str] = []
    variants_out: dict[str, dict] = {}
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    t_all = time.time()
    try:
        for key in selected:
            variant = definitions[key]
            if progress:
                print(f"[p26-ablation] running variant {key}: {variant['name']} ({len(queries)} queries)", flush=True)
            try:
                result = run_variant(
                    variant=variant, queries=queries, top_k=top_k,
                    pdf_cache=pdf_cache, report_map=report_map, progress=progress,
                )
                variants_out[key] = result
                oa = result.get("optionApplication") or {}
                if not oa.get("fullyApplied"):
                    warnings.append(
                        f"variant {key} ({variant['name']}): P2.6 options not fully applied -> "
                        + "; ".join(oa.get("warnings") or [])
                    )
                if result.get("errors"):
                    warnings.append(f"variant {key} completed with {len(result['errors'])} errors")
                if progress:
                    nq = result["splits"].get("all", {}).get("metrics", {})
                    print(
                        f"[p26-ablation] variant {key} done in {result['durationSeconds']}s "
                        f"recall@5(all)={_metric_value(nq, 'recallAt5')} "
                        f"pageRate(all)={(nq.get('citationCorrectPageRate') or {}).get('value')}",
                        flush=True,
                    )
            except Exception as exc:
                variants_out[key] = {
                    "variant": key,
                    "name": variant["name"],
                    "variantLabel": variant["label"],
                    "description": variant["description"],
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "optionApplication": {},
                    "splits": {},
                    "perQuery": [],
                }
                warnings.append(f"variant {key} failed: {type(exc).__name__}: {exc}")
    finally:
        pdf_cache.close()

    rows = build_comparison_rows(variants_out)
    deltas = build_deltas(rows)
    capabilities_meta = {}
    for result in variants_out.values():
        if result.get("capabilities"):
            capabilities_meta = result["capabilities"]
            break
    report = {
        "meta": {
            "evaluation": "p26_ablation",
            "schemaVersion": "p26-ablation-v1",
            "startedAt": started_at,
            "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "durationSeconds": round(time.time() - t_all, 3),
            "datasets": dataset_meta,
            "datasetValidation": validation,
            "embeddingModelExpected": "paraphrase-multilingual-MiniLM-L12-v2 (local ONNX Qdrant cache)",
            "rerankerModeRequested": "heuristic",
            "answerMode": "extractive (local, 0 paid API calls)",
            "paidApiCalls": 0,
            "topK": top_k,
            "candidateK": candidate_k,
            "variantsRequested": selected,
            "variantDefinitions": {
                k: {
                    "name": definitions[k]["name"],
                    "label": definitions[k]["label"],
                    "description": definitions[k]["description"],
                    "searchOptions": definitions[k]["searchOptions"],
                    "askOptions": definitions[k]["askOptions"],
                }
                for k in selected
            },
            "warning": (
                "所有问题/夹具均为人工编写的合成测试数据，不代表真实论文或通用科研准确率；"
                "若 optionApplication.fullyApplied=false，说明相应 P2.6 选项尚未被服务签名接受，"
                "该组消融结果不能视为完整消融效应，详见 warnings。"
            ),
            "labelSources": {
                "dev": "synthetic_fixture_ground_truth",
                "holdout": "synthetic_fixture_ground_truth",
                "blind": "synthetic_blind_ground_truth",
            },
            "capabilitiesSample": capabilities_meta,
        },
        "variants": variants_out,
        "comparison": {
            "rows": rows,
            "deltasVsA": deltas,
            "metricDefinitions": P26_LABELS,
        },
        "warnings": warnings,
        "limitations": [
            "合成夹具小样本（dev 30 / holdout 30 / blind 24），指标仅用于回归与消融对比，不代表真实论文泛化性能。",
            "本地启发式 reranker + 本地 ONNX embedding，0 付费 API 调用；未启用 cross_encoder 或任何外部 LLM。",
            "若问答复核路径未接受 P2.6 选项，answer/citation 侧消融不完整，需等待服务层签名支持后重跑。",
            "正确页码率分母为有答案题引文总数；无答案题引文不进入该分母，但进入引文可定位率与虚构引用检查。",
        ],
    }
    write_json(out_path, report)
    return report


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ResearchFlow P2.6 four-variant ablation benchmark")
    parser.add_argument("--variants", default="A,B,C,D", help="comma-separated variants (default A,B,C,D)")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--candidate-k", type=int, default=DEFAULT_CANDIDATE_K)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check-dataset", action="store_true", help="only validate query datasets and exit")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    variants_keys = [v.strip().upper() for v in args.variants.split(",") if v.strip()]
    if args.check_dataset:
        queries, dataset_meta = load_datasets()
        validation = validate_queries(queries)
        summary = {
            "ok": validation["ok"],
            "datasets": {k: {"totalQueries": v["totalQueries"], "labelSource": v["labelSource"]} for k, v in dataset_meta.items()},
            "validation": validation,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if validation["ok"] else 1

    report = run_ablation(
        variants_keys=variants_keys,
        top_k=args.top_k,
        candidate_k=args.candidate_k,
        out_path=args.out,
        progress=not args.quiet,
    )
    if not args.quiet:
        compact = {
            "status": {k: v.get("status") for k, v in report["variants"].items()},
            "optionApplication": {
                k: {
                    "fullyApplied": (v.get("optionApplication") or {}).get("fullyApplied"),
                    "p26OptionsMissing": (v.get("optionApplication") or {}).get("p26OptionsMissing"),
                }
                for k, v in report["variants"].items()
            },
            "rows": [
                {
                    "variant": r["variant"], "split": r["split"],
                    "recallAt5": r["recallAt5"],
                    "validResponseRate": r["validResponseRate"],
                    "unanswerableCorrectRefusalRate": r["unanswerableCorrectRefusalRate"],
                    "citationCorrectPageRate": r["citationCorrectPageRate"],
                    "citationCorrectPageNumerator": r["citationCorrectPageNumerator"],
                    "citationCorrectPageDenominator": r["citationCorrectPageDenominator"],
                    "multiEvidenceFullCoverageRate": r["multiEvidenceFullCoverageRate"],
                    "fabricatedCitationCount": r["fabricatedCitationCount"],
                }
                for r in report["comparison"]["rows"]
            ],
            "warnings": report["warnings"],
            "reportFile": str(args.out),
        }
        print(json.dumps(compact, ensure_ascii=False, indent=2))
    return 0 if all(v.get("status") != "failed" for v in report["variants"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
