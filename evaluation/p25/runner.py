#!/usr/bin/env python3
"""Shared P2.5 evaluation runner: temporary fixtures project + query execution.

Runs only local extractive mode with a temporary data_dir. Never calls paid APIs.
"""

from __future__ import annotations

import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from common import (
    FIXTURES_DIR,
    PDFTextCache,
    ensure_fixtures,
    load_queries,
)
from p25_adapter import (
    P25Stack,
    ServiceUnavailable,
    extract_stage_timings,
    measure_embedding_ms,
    normalize_ws,
)

DEFAULT_TOP_K = 5
DEFAULT_CANDIDATE_K = 20


def variant_definitions(candidate_k: int = DEFAULT_CANDIDATE_K) -> dict[str, dict]:
    """Four required ablation variants + optional cross_encoder comparison."""
    common = {"candidate_k": candidate_k}
    return {
        "baseline": {
            "name": "baseline",
            "label": "1. Hybrid（原有基线）",
            "description": "原有 Hybrid 检索：显式关闭 Query Expansion 与 Reranker（reranker_mode=none, use_expansion=false, candidate_k=20），仅保留混合检索本身。",
            "searchOptions": {"use_expansion": False, "reranker_mode": "none", **common},
            "askOptions": {"use_expansion": False, "reranker_mode": "none", **common},
        },
        "expansion": {
            "name": "expansion",
            "label": "2. Hybrid + Query Expansion",
            "description": "保留原始查询并附加术语扩展；不重排序（reranker_mode=none），candidate_k=20。",
            "searchOptions": {"use_expansion": True, "reranker_mode": "none", **common},
            "askOptions": {"use_expansion": True, "reranker_mode": "none", **common},
        },
        "reranker": {
            "name": "reranker",
            "label": "3. Hybrid + Reranker",
            "description": "不启用查询扩展；使用本地 heuristic 重排序，candidate_k=20。",
            "searchOptions": {"use_expansion": False, "reranker_mode": "heuristic", **common},
            "askOptions": {"use_expansion": False, "reranker_mode": "heuristic", **common},
        },
        "expansion_reranker": {
            "name": "expansion_reranker",
            "label": "4. Hybrid + Query Expansion + Reranker",
            "description": "启用查询扩展 + heuristic 重排序，candidate_k=20。",
            "searchOptions": {"use_expansion": True, "reranker_mode": "heuristic", **common},
            "askOptions": {"use_expansion": True, "reranker_mode": "heuristic", **common},
        },
        "cross_encoder": {
            "name": "cross_encoder",
            "label": "5. Hybrid + Query Expansion + Reranker (cross_encoder)",
            "description": (
                "可选对比：启用查询扩展 + cross_encoder 重排序；"
                "若本地缓存不可用则如实记录 fallbackReason 并降级为 heuristic。"
            ),
            "searchOptions": {"use_expansion": True, "reranker_mode": "cross_encoder", **common},
            "askOptions": {"use_expansion": True, "reranker_mode": "cross_encoder", **common},
        },
    }


def resolve_fixture_filename(
    filename: Any,
    document_id: Any,
    id_to_doc: dict[str, str],
    known_docs: set[str],
) -> str | None:
    if isinstance(filename, str) and filename in known_docs:
        return filename
    if isinstance(document_id, str) and document_id in id_to_doc:
        return id_to_doc[document_id]
    return None


def _resolve_chunk(
    chunk: dict,
    *,
    rank: int,
    id_to_doc: dict[str, str],
    known_docs: set[str],
) -> dict:
    doc = resolve_fixture_filename(
        chunk.get("filename"), chunk.get("documentId"), id_to_doc, known_docs,
    )
    return {
        "rank": rank,
        "chunkId": chunk.get("chunkId"),
        "documentId": chunk.get("documentId"),
        "doc": doc,
        "filename": chunk.get("filename"),
        "reportId": chunk.get("reportId"),
        "title": chunk.get("title"),
        "pageNumber": chunk.get("pageNumber"),
        "page": chunk.get("pageNumber"),
        "text": normalize_ws(chunk.get("text") or ""),
        "quote": normalize_ws(chunk.get("quote") or chunk.get("text") or ""),
        "score": chunk.get("score"),
        "rerankScore": chunk.get("rerankScore"),
        "scoreBreakdown": chunk.get("scoreBreakdown"),
        "evidenceId": chunk.get("evidenceId"),
        "isHeaderFooter": chunk.get("isHeaderFooter"),
        "expandedTermHits": chunk.get("expandedTermHits"),
        "conceptCoverage": chunk.get("conceptCoverage"),
        "openUrl": chunk.get("openUrl"),
    }


def _resolve_citation(
    citation: dict,
    *,
    id_to_doc: dict[str, str],
    known_docs: set[str],
) -> dict:
    doc = resolve_fixture_filename(
        citation.get("filename"), citation.get("documentId"), id_to_doc, known_docs,
    )
    quote = citation.get("quote") or citation.get("text") or ""
    return {
        "chunkId": citation.get("chunkId"),
        "documentId": citation.get("documentId"),
        "doc": doc,
        "filename": citation.get("filename"),
        "reportId": citation.get("reportId"),
        "title": citation.get("title"),
        "pageNumber": citation.get("pageNumber"),
        "page": citation.get("pageNumber"),
        "quote": str(quote or ""),
        "text": normalize_ws(citation.get("text") or quote),
        "verified": citation.get("verified"),
        "evidenceId": citation.get("evidenceId"),
        "openUrl": citation.get("openUrl"),
        "supported": citation.get("supported"),
        "numericVerified": citation.get("numericVerified"),
        "unverifiedValues": citation.get("unverifiedValues"),
    }


def _trim_query_analysis(analysis: Any) -> dict | None:
    if not isinstance(analysis, dict):
        return None
    keep = (
        "originalQuery", "language", "intents", "abbreviations", "numericTokens",
        "mentionedFiles", "expandedTerms", "expandedQuery", "coreConcepts",
    )
    trimmed = {key: analysis.get(key) for key in keep if key in analysis}
    return trimmed or None


def setup_p25_project(stack: P25Stack, fixtures_dir: Path = FIXTURES_DIR) -> dict:
    """Upload the 8 P2.5 synthetic fixtures into a fresh project and index them."""
    started = time.perf_counter()
    manifest = ensure_fixtures(fixtures_dir)
    fixtures = manifest["fixtures"]
    screening = [
        {
            "screeningRowId": f"s{index}",
            "reportId": fixture["reportId"],
            "title": fixture.get("title", ""),
        }
        for index, fixture in enumerate(fixtures)
    ]
    project_id = stack.create_project(
        "P2.5 Synthetic Evaluation Project（纯合成夹具）",
        screening=screening,
    )
    id_to_doc: dict[str, str] = {}
    documents: dict[str, dict] = {}
    uploads: dict[str, dict] = {}
    for index, fixture in enumerate(fixtures):
        filename = fixture["filename"]
        path = fixtures_dir / filename
        upload = stack.upload_pdf(
            project_id, path,
            report_id=fixture["reportId"],
            screening_row_id=f"s{index}",
            filename=filename,
        )
        uploads[filename] = {
            "documentId": upload.get("documentId"),
            "status": upload.get("status"),
            "pageCount": upload.get("pageCount"),
            "blankPages": upload.get("blankPages"),
            "chunkCount": upload.get("chunkCount"),
            "ocrRequired": upload.get("ocrRequired"),
            "deduplicated": upload.get("deduplicated"),
        }
        doc_id = upload.get("documentId")
        if not doc_id:
            raise ServiceUnavailable(f"上传夹具失败，缺少 documentId: {filename}")
        id_to_doc[doc_id] = filename
        documents[filename] = {
            "documentId": doc_id,
            "filename": filename,
            "reportId": fixture["reportId"],
            "title": fixture.get("title", ""),
            "pageCount": int(upload.get("pageCount") or fixture.get("pageCount") or 0),
            "path": str(path),
            "status": upload.get("status"),
        }
    index_started = time.perf_counter()
    index_result = stack.index(project_id, action="incremental")
    index_time_ms = round((time.perf_counter() - index_started) * 1000.0, 2)
    setup_time_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "projectId": project_id,
        "idToDoc": id_to_doc,
        "documents": documents,
        "uploads": uploads,
        "indexResult": index_result if isinstance(index_result, dict) else {"raw": str(index_result)},
        "indexTimeMs": index_time_ms,
        "setupTimeMs": setup_time_ms,
        "manifest": manifest,
        "knownDocs": {fixture["filename"] for fixture in fixtures},
    }


def _normalize_claims(claims: Any) -> list[dict]:
    result: list[dict] = []
    if not isinstance(claims, list):
        return result
    for claim in claims:
        if isinstance(claim, str):
            result.append({"text": claim, "evidenceIds": []})
        elif isinstance(claim, dict):
            result.append({
                "text": str(claim.get("text") or claim.get("claim") or ""),
                "evidenceIds": claim.get("evidenceIds") or claim.get("evidence_ids") or [],
                "supported": claim.get("supported"),
                "numericVerified": claim.get("numericVerified", claim.get("numeric_verified")),
                "unverifiedValues": claim.get("unverifiedValues", claim.get("unverified_values")),
            })
    return result


def run_queries(
    stack: P25Stack,
    project: dict,
    queries: list[dict],
    variant: dict,
    *,
    top_k: int = DEFAULT_TOP_K,
    include_ask: bool = True,
    measure_embedding: bool = True,
    progress: bool = False,
) -> list[dict]:
    """Run search (+ ask) for every query under one variant configuration."""
    project_id = project["projectId"]
    id_to_doc = project["idToDoc"]
    known_docs = project["knownDocs"]
    records: list[dict] = []
    embedder = getattr(getattr(stack, "retrieval", None), "embedder", None)

    for index, query_item in enumerate(queries, start=1):
        query_text = query_item.get("query") or query_item.get("question") or ""
        record: dict[str, Any] = {
            "id": query_item.get("id"),
            "split": query_item.get("split"),
            "category": query_item.get("category"),
            "query": query_text,
            "answerable": bool(query_item.get("answerable", True)),
            "expectedDocs": query_item.get("expectedDocs") or [],
            "expectedReportIds": query_item.get("expectedReportIds") or [],
            "expectedPages": query_item.get("expectedPages") or [],
            "expectedPairs": query_item.get("expectedPairs") or [],
            "mustContainNumeric": query_item.get("mustContainNumeric") or [],
            "mustContainUnits": query_item.get("mustContainUnits") or [],
            "mustContainKeywords": query_item.get("mustContainKeywords") or [],
            "languageDirection": query_item.get("languageDirection"),
            "labelSource": query_item.get("labelSource"),
            "search": {
                "ok": False, "chunks": [], "latencyMs": None, "error": None,
                "callMeta": {}, "meta": {},
            },
            "ask": None,
        }
        # ---- search --------------------------------------------------
        search_started = time.perf_counter()
        try:
            search_result, search_call_meta = stack.search_extended(
                project_id, query_text,
                top_k=top_k, search_mode="hybrid",
                options=variant.get("searchOptions") or {},
            )
            search_latency_ms = round((time.perf_counter() - search_started) * 1000.0, 3)
            chunks = [
                _resolve_chunk(chunk, rank=rank, id_to_doc=id_to_doc, known_docs=known_docs)
                for rank, chunk in enumerate(search_result.get("chunks") or [], start=1)
            ]
            stage_timings = extract_stage_timings(search_result.get("raw"))
            embedding_probe = None
            if (
                measure_embedding
                and stage_timings.get("embeddingMs") is None
                and stage_timings.get("available")
            ):
                embedding_probe = measure_embedding_ms(embedder, query_text)
            elif measure_embedding and not stage_timings.get("available"):
                embedding_probe = measure_embedding_ms(embedder, query_text)
            record["search"] = {
                "ok": True,
                "chunks": chunks,
                "latencyMs": search_latency_ms,
                "error": None,
                "callMeta": search_call_meta,
                "meta": {
                    "searchModeRequested": search_result.get("searchModeRequested"),
                    "searchModeActual": search_result.get("searchModeActual"),
                    "embeddingModel": search_result.get("embeddingModel"),
                    "fallbackReason": search_result.get("fallbackReason"),
                    "queryAnalysis": _trim_query_analysis(search_result.get("queryAnalysis")),
                    "expandedQuery": search_result.get("expandedQuery"),
                    "rerankerModeRequested": search_result.get("rerankerModeRequested"),
                    "rerankerModeActual": search_result.get("rerankerModeActual"),
                    "rerankerModel": search_result.get("rerankerModel"),
                    "rerankFallbackReason": search_result.get("rerankFallbackReason"),
                    "candidateCount": search_result.get("candidateCount"),
                    "timingsMs": search_result.get("timingsMs"),
                    "stageTimings": stage_timings,
                    "cacheHit": search_result.get("cacheHit"),
                },
                "embeddingProbe": embedding_probe,
            }
        except Exception as exc:  # never crash a full benchmark on a single query
            search_latency_ms = round((time.perf_counter() - search_started) * 1000.0, 3)
            record["search"] = {
                "ok": False,
                "chunks": [],
                "latencyMs": search_latency_ms,
                "error": f"{type(exc).__name__}: {exc}",
                "callMeta": {},
                "meta": {},
                "embeddingProbe": None,
            }

        # ---- ask -----------------------------------------------------
        if include_ask:
            ask_started = time.perf_counter()
            try:
                ask_result, ask_call_meta = stack.ask_extended(
                    project_id, query_text,
                    top_k=top_k, search_mode="hybrid", answer_mode="extractive",
                    options=variant.get("askOptions") or {},
                )
                ask_latency_ms = round((time.perf_counter() - ask_started) * 1000.0, 3)
                citations = [
                    _resolve_citation(
                        citation, id_to_doc=id_to_doc, known_docs=known_docs,
                    )
                    for citation in (ask_result.get("citations") or [])
                ]
                record["ask"] = {
                    "ok": True,
                    "error": None,
                    "latencyMs": ask_latency_ms,
                    "answer": ask_result.get("answer") or "",
                    "insufficientEvidence": ask_result.get("insufficientEvidence"),
                    "promptInjectionDetected": ask_result.get("promptInjectionDetected"),
                    "rejectedCitations": ask_result.get("rejectedCitations"),
                    "answerModeActual": ask_result.get("answerModeActual"),
                    "searchModeRequested": ask_result.get("searchModeRequested"),
                    "searchModeActual": ask_result.get("searchModeActual"),
                    "embeddingModel": ask_result.get("embeddingModel"),
                    "fallbackReason": ask_result.get("fallbackReason"),
                    "usage": ask_result.get("usage"),
                    "queryAnalysis": _trim_query_analysis(ask_result.get("queryAnalysis")),
                    "rerankerModeRequested": ask_result.get("rerankerModeRequested"),
                    "rerankerModeActual": ask_result.get("rerankerModeActual"),
                    "rerankerModel": ask_result.get("rerankerModel"),
                    "rerankFallbackReason": ask_result.get("rerankFallbackReason"),
                    "responseStyle": ask_result.get("responseStyle"),
                    "claims": _normalize_claims(ask_result.get("claims")),
                    "comparisonTable": ask_result.get("comparisonTable"),
                    "limitations": ask_result.get("limitations"),
                    "missingEvidence": ask_result.get("missingEvidence"),
                    "stages": ask_result.get("stages"),
                    "timingsMs": ask_result.get("timingsMs"),
                    "stageTimings": extract_stage_timings(ask_result.get("raw")),
                    "promptVersion": ask_result.get("promptVersion"),
                    "cacheHit": ask_result.get("cacheHit"),
                    "citations": citations,
                    "citationCount": len(citations),
                    "callMeta": ask_call_meta,
                }
            except Exception as exc:
                ask_latency_ms = round((time.perf_counter() - ask_started) * 1000.0, 3)
                record["ask"] = {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "latencyMs": ask_latency_ms,
                    "answer": "",
                    "insufficientEvidence": None,
                    "promptInjectionDetected": None,
                    "rejectedCitations": 0,
                    "answerModeActual": None,
                    "citations": [],
                    "citationCount": 0,
                    "claims": [],
                    "callMeta": {},
                    "stageTimings": {"available": False},
                }
        records.append(record)
        if progress and (index % 10 == 0 or index == len(queries)):
            print(f"  [{variant.get('name', '?')}] {index}/{len(queries)} queries done", flush=True)
    return records


@contextmanager
def temporary_stack(prefix: str = "p25_eval_"):
    """Yield (stack, temp_data_dir, temp_root) and close cleanly afterwards."""
    import gc
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        data_dir = Path(tmp) / "data"
        stack = P25Stack(data_dir)
        try:
            yield stack, data_dir, Path(tmp)
        finally:
            try:
                stack.close()
            except Exception:
                pass
            # Release local embedding model references promptly between
            # variants so RSS measurements are not cumulative model reloads.
            gc.collect()


def record_embedding_ms(record: dict) -> float | None:
    search = record.get("search") or {}
    stage = (search.get("meta") or {}).get("stageTimings") or {}
    value = stage.get("embeddingMs")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    probe = search.get("embeddingProbe")
    if isinstance(probe, dict) and probe.get("available"):
        value = probe.get("ms")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def record_rerank_ms(record: dict) -> float | None:
    search = record.get("search") or {}
    stage = (search.get("meta") or {}).get("stageTimings") or {}
    value = stage.get("rerankMs")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    ask = record.get("ask") or {}
    ask_stage = ask.get("stageTimings") or {}
    value = ask_stage.get("rerankMs")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None
