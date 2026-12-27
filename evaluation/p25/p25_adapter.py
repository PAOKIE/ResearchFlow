#!/usr/bin/env python3
"""P2.5 service adapter for ResearchFlow evaluation.

This module wraps the real P2.5 service layer through ``inspect`` / ``getattr``
to support different parameter sets across service versions.

- optional retrieval / answer parameters (``reranker_mode`` / ``rerankerMode``,
  ``use_expansion`` / ``useExpansion``, ``candidate_k`` / ``candidateK``,
  ``response_style`` / ``responseStyle``, ``max_context_tokens`` /
  ``maxContextTokens``) are passed ONLY when the callable's signature accepts
  them; unsupported options are recorded in call metadata and never faked;
- response fields are read defensively; missing fields are reported as missing,
  not fabricated;
- no paid API calls: the evaluator always uses ``answer_mode="extractive"`` and
  a temporary ``data_dir``.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
P2_FIXTURES_DIR = HERE.parent / "p2_fixtures"
for _p in (str(ROOT), str(P2_FIXTURES_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from p2_adapter import (  # noqa: E402
    P2Stack,
    ServiceUnavailable,
    _as_mapping,
    compact_ws,
    locate_quote,
    normalize_ws,
    pdf_page_count,
    pdf_page_text,
    pick,
)


# ---------------------------------------------------------------------------
# Signature-aware invocation with optional P2.5 parameters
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

# Canonical (snake_case) option -> accepted parameter spellings.
OPTIONAL_PARAM_ALIASES: dict[str, tuple[str, ...]] = {
    "reranker_mode": ("reranker_mode", "rerankerMode"),
    "use_expansion": ("use_expansion", "useExpansion"),
    "candidate_k": ("candidate_k", "candidateK"),
    "response_style": ("response_style", "responseStyle"),
    "max_context_tokens": ("max_context_tokens", "maxContextTokens"),
    "query_analysis": ("query_analysis", "queryAnalysis"),
    "expanded_query": ("expanded_query", "expandedQuery"),
    "retrieve_only": ("retrieve_only", "retrieveOnly"),
}


def _norm_name(name: str) -> str:
    return "".join(ch for ch in str(name).lower() if ch.isalnum())


def _build_alias_lookup() -> tuple[dict[str, str], dict[str, str]]:
    base: dict[str, str] = {}
    for canonical, aliases in BASE_PARAM_ALIASES.items():
        for alias in aliases:
            base[_norm_name(alias)] = canonical
    optional: dict[str, str] = {}
    for canonical, aliases in OPTIONAL_PARAM_ALIASES.items():
        for alias in aliases:
            optional[_norm_name(alias)] = canonical
    return base, optional


_BASE_LOOKUP, _OPT_LOOKUP = _build_alias_lookup()


def invoke_with_options(
    fn,
    base_args: dict,
    options: dict | None = None,
    *,
    owner: str = "",
) -> tuple[Any, dict]:
    """Call ``fn`` passing base args + signature-supported optional options.

    Returns (result, meta). ``meta`` records exactly which requested options
    were applied and which were not supported by the callable signature.
    """
    options = dict(options or {})
    meta: dict[str, Any] = {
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
        # Last-resort call: hand the legacy/base args only, never blind options.
        result = fn(**base_args)
        meta["optionsUnsupported"] = sorted(options.keys())
        meta["signatureAvailable"] = False
        return result, meta
    meta["signatureAvailable"] = True
    params = list(signature.parameters.values())
    meta["parameterNames"] = [p.name for p in params]
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    meta["hasVarKwargs"] = has_var_kw
    kwargs: dict[str, Any] = {}
    positional: list[Any] = []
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
        raise ServiceUnavailable(
            f"{owner or meta['callable']} 缺少必要参数: {', '.join(missing)}"
        )
    if has_var_kw:
        for key, value in options.items():
            if key in applied:
                continue
            # Functions accepting **kwargs may expect either spelling.
            kwargs.setdefault(key, value)
            applied.add(key)
    unsupported = sorted(set(options) - applied)
    meta["optionsApplied"] = sorted(k for k in applied if k in options)
    meta["optionsUnsupported"] = unsupported
    if positional:
        result = fn(*positional, **kwargs)
    else:
        result = fn(**kwargs)
    return result, meta


def _find_callable(owners: list[tuple[str, Any]], names: list[str]):
    for owner_name, owner in owners:
        if owner is None:
            continue
        for name in names:
            fn = getattr(owner, name, None)
            if callable(fn):
                return fn, f"{owner_name}.{name}"
    return None, ""


# ---------------------------------------------------------------------------
# Response normalization (defensive; never invents values)
# ---------------------------------------------------------------------------

def normalize_chunk(raw: Any) -> dict:
    if isinstance(raw, str):
        return {"text": raw, "quote": raw, "raw": {"text": raw}}
    data = _as_mapping(raw)
    if not data:
        return {}
    text_content = pick(
        data, "textContent", "text_content", "text", "chunkText", "chunk_text",
        "quote", "snippet", default="",
    ) or ""
    return {
        "raw": data,
        "chunkId": pick(data, "chunkId", "chunk_id", "id"),
        "documentId": pick(data, "documentId", "document_id", "docId", "doc_id"),
        "reportId": pick(data, "reportId", "report_id"),
        "reportIds": pick(data, "reportIds", "report_ids"),
        "title": pick(data, "title"),
        "filename": pick(data, "filename", "fileName", "documentFilename"),
        "pageNumber": pick(data, "pageNumber", "page_number", "page"),
        "text": text_content,
        "textContent": text_content,
        "quote": pick(data, "quote", default=text_content) or text_content,
        "verified": pick(data, "verified"),
        "score": pick(data, "score"),
        "scoreBreakdown": pick(data, "scoreBreakdown", "score_breakdown"),
        "rerankScore": pick(data, "rerankScore", "rerank_score"),
        "evidenceId": pick(data, "evidenceId", "evidence_id"),
        "isHeaderFooter": pick(data, "isHeaderFooter", "is_header_footer"),
        "expandedTermHits": pick(data, "expandedTermHits", "expanded_term_hits"),
        "conceptCoverage": pick(data, "conceptCoverage", "concept_coverage"),
        "openUrl": pick(data, "openUrl", "open_url"),
        "charStart": pick(data, "charStart", "char_start"),
        "charEnd": pick(data, "charEnd", "char_end"),
        "supported": pick(data, "supported"),
        "numericVerified": pick(data, "numericVerified", "numeric_verified"),
        "unverifiedValues": pick(data, "unverifiedValues", "unverified_values"),
    }


def normalize_search_result(result: Any) -> dict:
    data = _as_mapping(result)
    if isinstance(result, (list, tuple)):
        chunks_raw = list(result)
        data = {}
    else:
        chunks_raw = pick(data, "chunks", "citations", "results", "hits", "items", default=None)
        if chunks_raw is None:
            chunks_raw = []
    chunks = [normalize_chunk(c) for c in chunks_raw or []]
    qa = pick(data, "queryAnalysis", "query_analysis")
    return {
        "raw": data,
        "chunks": chunks,
        "searchModeRequested": pick(data, "searchModeRequested", "search_mode_requested"),
        "searchModeActual": pick(data, "searchModeActual", "search_mode_actual", "mode"),
        "embeddingModel": pick(data, "embeddingModel", "embedding_model"),
        "embeddingDim": pick(data, "embeddingDim", "embedding_dim"),
        "fallbackReason": pick(data, "fallbackReason", "fallback_reason"),
        "queryAnalysis": qa if isinstance(qa, dict) else None,
        "expandedQuery": (qa or {}).get("expandedQuery") if isinstance(qa, dict) else pick(data, "expandedQuery", "expanded_query"),
        "rerankerModeRequested": pick(data, "rerankerModeRequested", "reranker_mode_requested", "rerankerMode"),
        "rerankerModeActual": pick(data, "rerankerModeActual", "reranker_mode_actual", "rerankerMode"),
        "rerankerModel": pick(data, "rerankerModel", "reranker_model"),
        "rerankFallbackReason": pick(data, "rerankFallbackReason", "rerank_fallback_reason"),
        "candidateCount": pick(data, "candidateCount", "candidate_count"),
        "timingsMs": pick(data, "timingsMs", "timings_ms"),
        "cacheHit": pick(data, "cacheHit", "cache_hit"),
        "indexedAt": pick(data, "indexedAt", "indexed_at"),
    }


def normalize_ask_result(result: Any) -> dict:
    data = _as_mapping(result) if not isinstance(result, dict) else dict(result)
    if isinstance(result, dict) and not data:
        data = dict(result)
    raw_citations = pick(data, "citations", "chunks", "results", default=[]) or []
    citations = [normalize_chunk(c) for c in raw_citations]
    qa = pick(data, "queryAnalysis", "query_analysis")
    return {
        "raw": data,
        "projectId": pick(data, "projectId", "project_id"),
        "query": pick(data, "query"),
        "answer": pick(data, "answer", "text", default="") or "",
        "insufficientEvidence": bool(pick(data, "insufficientEvidence", "insufficient_evidence", default=False)),
        "citations": citations,
        "rejectedCitations": pick(data, "rejectedCitations", "rejected_citations", default=0),
        "promptInjectionDetected": bool(pick(data, "promptInjectionDetected", "prompt_injection_detected", default=False)),
        "answerModeActual": pick(data, "answerModeActual", "answer_mode_actual"),
        "searchModeRequested": pick(data, "searchModeRequested", "search_mode_requested"),
        "searchModeActual": pick(data, "searchModeActual", "search_mode_actual"),
        "embeddingModel": pick(data, "embeddingModel", "embedding_model"),
        "fallbackReason": pick(data, "fallbackReason", "fallback_reason"),
        "usage": pick(data, "usage"),
        # ---- P2.5 optional structured fields ---------------------------
        "queryAnalysis": qa if isinstance(qa, dict) else None,
        "rerankerModeRequested": pick(data, "rerankerModeRequested", "reranker_mode_requested"),
        "rerankerModeActual": pick(data, "rerankerModeActual", "reranker_mode_actual"),
        "rerankerModel": pick(data, "rerankerModel", "reranker_model"),
        "rerankFallbackReason": pick(data, "rerankFallbackReason", "rerank_fallback_reason"),
        "responseStyle": pick(data, "responseStyle", "response_style"),
        "claims": pick(data, "claims", default=[]) or [],
        "comparisonTable": pick(data, "comparisonTable", "comparison_table"),
        "limitations": pick(data, "limitations", default=[]) or [],
        "missingEvidence": pick(data, "missingEvidence", "missing_evidence", default=[]) or [],
        "stages": pick(data, "stages"),
        "timingsMs": pick(data, "timingsMs", "timings_ms"),
        "promptVersion": pick(data, "promptVersion", "prompt_version"),
        "cacheHit": pick(data, "cacheHit", "cache_hit"),
        "indexedAt": pick(data, "indexedAt", "indexed_at"),
    }


# ---------------------------------------------------------------------------
# Timing helpers
# ---------------------------------------------------------------------------

def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def extract_stage_timings(raw: Any) -> dict:
    """Read stage timings if the service reports them, else return nulls."""
    data = _as_mapping(raw)
    timings = pick(data, "timingsMs", "timings_ms")
    stages = pick(data, "stages")
    plain: dict[str, float] = {}

    if isinstance(timings, dict):
        for key, value in timings.items():
            number = _as_number(value)
            if number is not None:
                plain[_norm_name(key)] = number

    if isinstance(stages, dict):
        for key, value in stages.items():
            if isinstance(value, dict):
                number = (
                    _as_number(value.get("durationMs"))
                    or _as_number(value.get("ms"))
                    or _as_number(value.get("timingsMs"))
                    or _as_number(value.get("elapsedMs"))
                )
            else:
                number = _as_number(value)
            if number is not None:
                plain.setdefault(_norm_name(key), number)
    elif isinstance(stages, list):
        for stage in stages:
            if not isinstance(stage, dict):
                continue
            name = stage.get("name") or stage.get("stage") or stage.get("id")
            detail = stage.get("durationMs", stage.get("ms", stage.get("timingsMs", stage.get("elapsedMs"))))
            if isinstance(detail, dict):
                detail = detail.get("total") or detail.get("durationMs") or detail.get("ms")
            number = _as_number(detail)
            if name and number is not None:
                plain.setdefault(_norm_name(str(name)), number)

    def find(*needles: str) -> float | None:
        for key, value in plain.items():
            if any(needle in key for needle in needles):
                return round(value, 3)
        return None

    return {
        "queryUnderstandingMs": find("queryunderstanding", "queryanaly", "analysis"),
        "embeddingMs": find("embedding"),
        "retrievalMs": find("retrieval", "retrieve", "search"),
        "rerankMs": find("rerank"),
        "rerankTotalMs": find("rerankingwrapped"),
        "sufficiencyCheckMs": find("sufficiency", "assess"),
        "generationMs": find("generation", "generate", "answer"),
        "citationVerificationMs": find("citation", "verify"),
        "totalMs": find("total"),
        "available": bool(plain),
        "rawKeys": sorted(plain.keys()),
    }


def measure_embedding_ms(embedder, query: str) -> dict:
    """Measure the real local query-embedding call used by retrieval.

    Returns ``{"ms": float|None, "available": bool, "reason": str|None}``.
    Never raises and never reports a fabricated duration.
    """
    if embedder is None:
        return {"ms": None, "available": False, "reason": "no embedder attached"}
    try:
        from workbench.services import retrieval as retrieval_mod
    except Exception as exc:  # pragma: no cover - defensive
        return {"ms": None, "available": False, "reason": f"retrieval import failed: {type(exc).__name__}: {exc}"}
    compute = getattr(retrieval_mod, "compute_embeddings", None)
    if not callable(compute):
        return {"ms": None, "available": False, "reason": "compute_embeddings unavailable"}
    started = time.perf_counter()
    try:
        result = compute(embedder, [query])
    except Exception as exc:
        return {"ms": None, "available": False, "reason": f"{type(exc).__name__}: {exc}"}
    elapsed = (time.perf_counter() - started) * 1000.0
    vectors = None
    reason = None
    if isinstance(result, tuple) and result:
        vectors = result[0]
        if len(result) >= 3:
            reason = result[2]
    if not vectors:
        return {"ms": None, "available": False, "reason": reason or "embedding returned no vectors"}
    return {"ms": round(elapsed, 3), "available": True, "reason": None}


# ---------------------------------------------------------------------------
# P25Stack
# ---------------------------------------------------------------------------

SEARCH_NAMES = [
    "search", "search_chunks", "retrieve", "query_chunks", "hybrid_search",
    "keyword_search", "vector_search", "search_knowledge",
]
ASK_NAMES = [
    "ask", "answer", "ask_question", "query", "answer_question",
    "extractive_answer", "search_and_answer",
]
STATUS_NAMES = ["status", "knowledge_status", "get_status", "index_status"]


class P25Stack(P2Stack):
    """P2Stack with signature-aware P2.5 search / ask + capability discovery."""

    def __init__(self, data_dir: Path | str):
        super().__init__(data_dir)

    # -- capability discovery -------------------------------------------
    def module_status(self) -> dict:
        status: dict[str, Any] = {
            "queryUnderstanding": {"available": False, "symbols": []},
            "reranker": {"available": False, "symbols": []},
            "crossEncoder": {"available": False, "reason": "unknown"},
            "search": {},
            "ask": {},
            "modelCacheDir": None,
        }
        for name, key in (
            ("workbench.services.query_understanding", "queryUnderstanding"),
            ("workbench.services.reranker", "reranker"),
        ):
            try:
                module = importlib.import_module(name)
                symbols = sorted(
                    attr for attr in vars(module)
                    if not attr.startswith("_")
                    and (inspect.isfunction(getattr(module, attr)) or inspect.isclass(getattr(module, attr)))
                )
                status[key] = {"available": True, "symbols": symbols}
            except Exception as exc:
                status[key] = {"available": False, "symbols": [], "error": f"{type(exc).__name__}: {exc}"}
        reranker_mod = None
        try:
            reranker_mod = importlib.import_module("workbench.services.reranker")
        except Exception:
            reranker_mod = None
        if reranker_mod is not None:
            probe = getattr(reranker_mod, "probe_cross_encoder", None)
            if callable(probe):
                try:
                    result = probe()
                    if isinstance(result, dict):
                        status["crossEncoder"] = {
                            "available": bool(result.get("available")),
                            "reason": result.get("reason"),
                            "model": result.get("model"),
                        }
                except Exception as exc:
                    status["crossEncoder"] = {
                        "available": False,
                        "reason": f"probe failed: {type(exc).__name__}: {exc}",
                    }
            else:
                status["crossEncoder"] = {
                    "available": False,
                    "reason": "reranker.probe_cross_encoder not exported",
                }
        # Describe callable signatures without calling them.
        for key, owners, names in (
            ("search", [("retrieval", self.retrieval), ("knowledge", self.knowledge)], SEARCH_NAMES),
            ("ask", [("knowledge", self.knowledge), ("retrieval", self.retrieval)], ASK_NAMES),
        ):
            fn, label = _find_callable(owners, names)
            if fn is None:
                status[key] = {"callable": None, "parameters": []}
                continue
            try:
                sig = inspect.signature(fn)
                params = []
                for p in sig.parameters.values():
                    if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                        params.append(f"{'*' if p.kind == inspect.Parameter.VAR_POSITIONAL else '**'}{p.name}")
                    else:
                        params.append(p.name)
                status[key] = {"callable": label, "parameters": params}
            except (TypeError, ValueError) as exc:
                status[key] = {"callable": label, "parameters": [], "error": str(exc)}
        cache_dir = getattr(reranker_mod, "DEFAULT_MODEL_CACHE_DIR", None) if reranker_mod else None
        if cache_dir is not None:
            status["modelCacheDir"] = str(cache_dir)
            try:
                status["modelCacheDirExists"] = Path(cache_dir).is_dir()
            except OSError:
                status["modelCacheDirExists"] = False
        return status

    # -- extended search / ask ------------------------------------------
    def search_extended(
        self,
        project_id: str,
        query: str,
        *,
        top_k: int = 5,
        search_mode: str = "hybrid",
        options: dict | None = None,
        document_ids: list | None = None,
    ) -> tuple[dict, dict]:
        base_args = {
            "project_id": project_id,
            "query": query,
            "top_k": top_k,
            "search_mode": search_mode,
            "document_ids": document_ids or [],
        }
        errors = []
        ordered_owners = [("retrieval", self.retrieval), ("knowledge", self.knowledge)]
        for owner in ordered_owners:
            fn, label = _find_callable([owner], SEARCH_NAMES)
            if fn is None:
                continue
            try:
                result, call_meta = invoke_with_options(
                    fn, base_args, options, owner=label,
                )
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
        raise ServiceUnavailable("未找到检索方法: " + ", ".join(SEARCH_NAMES))

    def ask_extended(
        self,
        project_id: str,
        query: str,
        *,
        top_k: int = 5,
        search_mode: str = "hybrid",
        answer_mode: str = "extractive",
        options: dict | None = None,
        document_ids: list | None = None,
    ) -> tuple[dict, dict]:
        base_args = {
            "project_id": project_id,
            "query": query,
            "top_k": top_k,
            "search_mode": search_mode,
            "answer_mode": answer_mode,
            "confirmed_live": False,
            "document_ids": document_ids or [],
            # Internal shared service handles: knowledge.ask must operate on
            # the same temporary DB/embedder as our P2Stack instance.
            "service": self.retrieval,
            "db_path": getattr(self.retrieval, "db_path", None),
            "embedder": getattr(self.retrieval, "embedder", None),
        }
        errors = []
        ordered_owners = [("knowledge", self.knowledge), ("retrieval", self.retrieval)]
        for owner in ordered_owners:
            fn, label = _find_callable([owner], ASK_NAMES)
            if fn is None:
                continue
            try:
                result, call_meta = invoke_with_options(
                    fn, base_args, options, owner=label,
                )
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
        raise ServiceUnavailable("未找到问答方法: " + ", ".join(ASK_NAMES))

    def status(self, project_id: str) -> dict:
        fn, label = _find_callable(
            [("knowledge", self.knowledge), ("retrieval", self.retrieval)], STATUS_NAMES,
        )
        if fn is None:
            return {}
        try:
            result = fn(project_id=project_id)
        except TypeError:
            result = fn(project_id)
        return _as_mapping(result)


def token_usage_summary(records: list[dict]) -> dict:
    """Aggregate real ``usage`` fields; extractive local mode spends 0 tokens."""
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    reported_responses = 0
    approximate_context_chars = 0
    for record in records:
        ask = record.get("ask") or {}
        usage = ask.get("usage")
        if isinstance(usage, dict):
            reported_responses += 1
            prompt_tokens += int(usage.get("promptTokens") or usage.get("prompt_tokens") or 0)
            completion_tokens += int(usage.get("completionTokens") or usage.get("completion_tokens") or 0)
            total_tokens += int(usage.get("totalTokens") or usage.get("total_tokens") or 0)
        quotes = [
            str(c.get("quote") or c.get("text") or "")
            for c in (ask.get("citations") or [])
        ]
        approximate_context_chars += sum(len(q) for q in quotes)
    approx_context_tokens = (approximate_context_chars + 3) // 4 if approximate_context_chars else 0
    return {
        "reportedUsageResponses": reported_responses,
        "promptTokens": prompt_tokens,
        "completionTokens": completion_tokens,
        "totalTokens": total_tokens,
        "paidApiCalls": 0,
        "paidTokensSpent": 0,
        "extractiveLocalNoLlmCalls": True,
        "approximateContextChars": approximate_context_chars,
        "approximateContextTokensHeuristic": approx_context_tokens,
        "approximateContextTokensNote": "仅按引用文本字符数 / 4 粗略估算（非真实 tokenizer，混合中英文误差大，仅作上下文规模参考）",
    }
