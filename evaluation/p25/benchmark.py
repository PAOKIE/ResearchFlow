#!/usr/bin/env python3
"""ResearchFlow P2.5 unified RAG ablation benchmark.

Compares 4 required ablation schemes (+ optional cross_encoder when local
model cache is available):
1. Hybrid (original baseline, no P2.5 options passed)
2. Hybrid + Query Expansion
3. Hybrid + Reranker (heuristic)
4. Hybrid + Query Expansion + Reranker (heuristic)
5. Optional: Hybrid + Query Expansion + Reranker (cross_encoder; falls back
   honestly with fallbackReason if the local cache / fastembed support is
   missing)

For each scheme it records real metrics only:
- Retrieval: Recall@1/3/5, MRR, nDCG@5, multi-evidence coverage (from
  evaluate_retrieval.py)
- Answer: Answer Relevance [heuristic marker], Faithfulness [claim support
  heuristic], Answer Correctness [manual review template, null until human
  review], answerable valid response rate, false refusal rate, unanswerable
  correct refusal rate (from evaluate_answer.py)
- Citation: locatable rate, correct page rate, conclusion evidence support
  rate, numeric/unit completeness, fabricated citations (from
  evaluate_citation.py)
- Timing/resources: indexing time, mean retrieval latency, response
  P50/P95 latency, embedding time, reranker time, token usage, RSS memory.

Also provides one-command re-run of the original P2 13-question regression
(10 answerable + 3 unanswerable) without modifying the P2 dataset, via
``--with-p2-regression`` or ``--only-p2-regression``.

No paid API calls: local extractive mode + temporary data_dir only.

Usage:
    .venv-p2/bin/python evaluation/p25/benchmark.py --split all
    .venv-p2/bin/python evaluation/p25/benchmark.py --split all --with-p2-regression
    .venv-p2/bin/python evaluation/p25/benchmark.py --only-p2-regression
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import platform
import sys
import time
import traceback
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from common import (  # noqa: E402
    FIXTURES_DIR,
    REPORTS_DIR,
    WARNING,
    PDFTextCache,
    ensure_fixtures,
    latency_summary,
    load_queries,
    locate_quote_on_page,
    norm_ws,
    percentile,
    rss_snapshot,
    safe_rate,
    timestamp_tag,
    write_json,
)
from evaluate_answer import (  # noqa: E402
    build_answer_report,
    compute_answer_metrics,
    write_manual_review_template,
)
from evaluate_citation import build_citation_report, compute_citation_metrics  # noqa: E402
from evaluate_retrieval import build_report as build_retrieval_report  # noqa: E402
from evaluate_retrieval import compute_retrieval_metrics  # noqa: E402
from p25_adapter import (  # noqa: E402
    P25Stack,
    ServiceUnavailable,
    token_usage_summary,
)
from runner import (  # noqa: E402
    DEFAULT_CANDIDATE_K,
    DEFAULT_TOP_K,
    record_embedding_ms,
    record_rerank_ms,
    run_queries,
    setup_p25_project,
    temporary_stack,
    variant_definitions,
)

CORE_VARIANTS = ["baseline", "expansion", "reranker", "expansion_reranker"]


# ---------------------------------------------------------------------------
# Capabilities / environment
# ---------------------------------------------------------------------------

def probe_capabilities() -> dict:
    try:
        with temporary_stack(prefix="p25_caps_") as (stack, _data_dir, _tmp):
            return stack.module_status()
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def environment_info() -> dict:
    packages = {}
    for name in ("pymupdf", "numpy", "fastembed", "onnxruntime", "psutil"):
        try:
            packages[name] = importlib.metadata.version(name)
        except Exception:
            packages[name] = None
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "packages": packages,
        "paidApiCalls": 0,
        "answerMode": "extractive",
        "temporaryDataDir": True,
    }


# ---------------------------------------------------------------------------
# P2 13-question regression (read-only use of original dataset/fixtures)
# ---------------------------------------------------------------------------

def _p2_paths() -> tuple[Path, Path]:
    evaluation_dir = HERE.parent
    return (
        evaluation_dir / "p2_eval_dataset.json",
        evaluation_dir / "p2_fixtures",
    )


def run_p2_regression(
    *,
    variant: dict,
    top_k: int = 5,
) -> dict:
    """One-click regression of the original P2 10+3 questions (read-only)."""
    dataset_path, fixtures_dir = _p2_paths()
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    p2_pdf_cache = PDFTextCache(fixtures_dir)
    errors: list[str] = []
    started = time.time()
    try:
        with temporary_stack(prefix=f"p25_p2reg_{variant.get('name')}_") as (
            stack, _data_dir, _tmp,
        ):
            # ---- project A setup --------------------------------------
            project_a = stack.create_project(
                dataset["projectA"]["title"],
                screening=[
                    {
                        "screeningRowId": doc["screeningRowId"],
                        "reportId": doc["reportId"],
                        "title": doc.get("title", ""),
                    }
                    for doc in dataset["projectA"]["documents"]
                ],
            )
            id_to_doc_a: dict[str, str] = {}
            docs_a: dict[str, dict] = {}
            for doc in dataset["projectA"]["documents"]:
                upload = stack.upload_pdf(
                    project_a, fixtures_dir / doc["filename"],
                    report_id=doc["reportId"],
                    screening_row_id=doc["screeningRowId"],
                    filename=doc["filename"],
                )
                doc_id = upload.get("documentId")
                if doc_id:
                    id_to_doc_a[doc_id] = doc["filename"]
                    docs_a[doc["filename"]] = {
                        "documentId": doc_id,
                        "reportId": doc["reportId"],
                        "pageCount": upload.get("pageCount") or doc.get("pageCount"),
                    }
            stack.index(project_a, action="incremental")

            # ---- project B setup (cross-project isolation) -----------
            project_b = stack.create_project(
                dataset["projectB"]["title"],
                screening=[
                    {
                        "screeningRowId": doc["screeningRowId"],
                        "reportId": doc["reportId"],
                        "title": doc.get("title", ""),
                    }
                    for doc in dataset["projectB"]["documents"]
                ],
            )
            id_to_doc_b: dict[str, str] = {}
            for doc in dataset["projectB"]["documents"]:
                upload = stack.upload_pdf(
                    project_b, fixtures_dir / doc["filename"],
                    report_id=doc["reportId"],
                    screening_row_id=doc["screeningRowId"],
                    filename=doc["filename"],
                )
                doc_id = upload.get("documentId")
                if doc_id:
                    id_to_doc_b[doc_id] = doc["filename"]
            stack.index(project_b, action="incremental")

            search_options = variant.get("searchOptions") or {}
            ask_options = variant.get("askOptions") or {}
            known_a = {doc["filename"] for doc in dataset["projectA"]["documents"]}

            def resolve_doc(filename, document_id, id_map):
                if filename in known_a:
                    return filename
                if document_id in id_map:
                    return id_map[document_id]
                return None

            def run_search(project_id, query, id_map):
                result, call_meta = stack.search_extended(
                    project_id, query, top_k=top_k, search_mode="hybrid",
                    options=search_options,
                )
                chunks = []
                for rank, chunk in enumerate(result.get("chunks") or [], start=1):
                    doc = resolve_doc(chunk.get("filename"), chunk.get("documentId"), id_map)
                    chunks.append({
                        "rank": rank,
                        "doc": doc,
                        "filename": chunk.get("filename"),
                        "documentId": chunk.get("documentId"),
                        "reportId": chunk.get("reportId"),
                        "page": chunk.get("pageNumber"),
                        "chunkId": chunk.get("chunkId"),
                        "text": norm_ws(chunk.get("text") or chunk.get("quote") or ""),
                        "quote": norm_ws(chunk.get("quote") or chunk.get("text") or ""),
                    })
                return result, chunks, call_meta

            def run_ask(project_id, query, id_map):
                result, call_meta = stack.ask_extended(
                    project_id, query, top_k=top_k, search_mode="hybrid",
                    answer_mode="extractive", options=ask_options,
                )
                citations = []
                for citation in result.get("citations") or []:
                    doc = resolve_doc(
                        citation.get("filename"), citation.get("documentId"), id_map,
                    )
                    citations.append({
                        "doc": doc,
                        "page": citation.get("pageNumber"),
                        "reportId": citation.get("reportId"),
                        "chunkId": citation.get("chunkId"),
                        "quote": str(citation.get("quote") or citation.get("text") or ""),
                        "documentId": citation.get("documentId"),
                        "filename": citation.get("filename"),
                    })
                return result, citations, call_meta

            options_applied_search: set[str] = set()
            options_unsupported_search: set[str] = set()
            options_applied_ask: set[str] = set()
            options_unsupported_ask: set[str] = set()
            reranker_actuals: set[str] = set()
            rerank_fallbacks: set[str] = set()

            # ---- 10 answerable questions -----------------------------
            answerable_results: list[dict] = []
            for question in dataset["answerableQuestions"]:
                expected_pairs = [
                    (pair["doc"], pair["page"])
                    for pair in question.get("expectedPairs") or []
                ]
                item: dict[str, Any] = {
                    "id": question["id"],
                    "question": question["question"],
                    "expectedPairs": question.get("expectedPairs") or [],
                }
                try:
                    search_result, chunks, search_meta = run_search(
                        project_a, question["question"], id_to_doc_a,
                    )
                    options_applied_search.update(search_meta.get("optionsApplied") or [])
                    options_unsupported_search.update(search_meta.get("optionsUnsupported") or [])
                    actual_mode = search_result.get("rerankerModeActual")
                    if actual_mode:
                        reranker_actuals.add(str(actual_mode))
                    if search_result.get("rerankFallbackReason"):
                        rerank_fallbacks.add(str(search_result.get("rerankFallbackReason")))
                    returned_pairs = [(c["doc"], c["page"]) for c in chunks]
                    item["top5Hit"] = any(pair in expected_pairs for pair in returned_pairs)
                    item["forbiddenBlankPage3"] = any(
                        pair == ("paper_a_mlp_bench.pdf", 3) for pair in returned_pairs
                    )
                    joined = " ".join(c["text"] for c in chunks)
                    item["retrievedKeywordMatches"] = [
                        kw for kw in question.get("mustContainAny") or []
                        if norm_ws(kw) in joined
                    ]
                    item["returnedPairs"] = [
                        {"doc": c["doc"], "page": c["page"], "rank": c["rank"]}
                        for c in chunks
                    ]

                    ask_result, citations, ask_meta = run_ask(
                        project_a, question["question"], id_to_doc_a,
                    )
                    options_applied_ask.update(ask_meta.get("optionsApplied") or [])
                    options_unsupported_ask.update(ask_meta.get("optionsUnsupported") or [])
                    anchor = None
                    if ask_result.get("rerankerModeActual"):
                        reranker_actuals.add(str(ask_result.get("rerankerModeActual")))
                    if ask_result.get("rerankFallbackReason"):
                        rerank_fallbacks.add(str(ask_result.get("rerankFallbackReason")))
                    if ask_result.get("searchModeActual"):
                        anchor = str(ask_result.get("searchModeActual"))
                    item["searchModeActual"] = search_result.get("searchModeActual")
                    item["askSearchModeActual"] = anchor
                    item["insufficientEvidence"] = ask_result.get("insufficientEvidence")
                    item["promptInjectionDetected"] = ask_result.get("promptInjectionDetected")
                    item["answerPreview"] = norm_ws(ask_result.get("answer") or "")[:240]
                    item["rejectedCitations"] = ask_result.get("rejectedCitations")
                    citation_details = []
                    verified_count = 0
                    for citation in citations:
                        doc = citation.get("doc")
                        page = citation.get("page")
                        quote = citation.get("quote") or ""
                        page_text = p2_pdf_cache.page_text(doc, page) if doc else ""
                        locatable = bool(page_text and locate_quote_on_page(page_text, quote))
                        info = docs_a.get(doc) if doc else None
                        page_count = info.get("pageCount") if info else 0
                        try:
                            if doc:
                                page_count = p2_pdf_cache.page_count(doc)
                        except Exception:
                            pass
                        metadata_ok = bool(
                            info and citation.get("reportId") == info["reportId"]
                            and isinstance(page, int) and 1 <= page <= (page_count or 0)
                        )
                        verified = bool(locatable and metadata_ok)
                        if verified:
                            verified_count += 1
                        citation_details.append({
                            "doc": doc,
                            "page": page,
                            "reportId": citation.get("reportId"),
                            "quoteLocatable": locatable,
                            "metadataOk": metadata_ok,
                            "verified": verified,
                            "page99": page == 99,
                        })
                    item["citations"] = citation_details
                    item["citationCount"] = len(citations)
                    item["citationsVerified"] = verified_count
                except Exception as exc:
                    item["error"] = f"{type(exc).__name__}: {exc}"
                    errors.append(f"P2 regression {question['id']}: {item['error']}")
                    item.setdefault("top5Hit", False)
                    item.setdefault("forbiddenBlankPage3", False)
                    item.setdefault("citationCount", 0)
                    item.setdefault("citationsVerified", 0)
                    item.setdefault("citations", [])
                answerable_results.append(item)

            # ---- 3 unanswerable questions ----------------------------
            unanswerable_results: list[dict] = []
            for question in dataset["unanswerableQuestions"]:
                item = {"id": question["id"], "question": question["question"]}
                try:
                    ask_result, citations, ask_meta = run_ask(
                        project_a, question["question"], id_to_doc_a,
                    )
                    options_applied_ask.update(ask_meta.get("optionsApplied") or [])
                    options_unsupported_ask.update(ask_meta.get("optionsUnsupported") or [])
                    item["insufficientEvidence"] = ask_result.get("insufficientEvidence")
                    item["citationCount"] = len(citations)
                    item["refused"] = ask_result.get("insufficientEvidence") is True
                    item["refusedLenient"] = bool(
                        ask_result.get("insufficientEvidence") is True or not citations
                    )
                    item["answerPreview"] = norm_ws(ask_result.get("answer") or "")[:200]
                except Exception as exc:
                    item["error"] = f"{type(exc).__name__}: {exc}"
                    item["refused"] = False
                    item["refusedLenient"] = False
                    item["citationCount"] = 0
                    errors.append(f"P2 regression {question['id']}: {item['error']}")
                unanswerable_results.append(item)

            # ---- cross-project isolation probes -----------------------
            project_b_doc_ids = set(id_to_doc_b.keys())
            probes_results: list[dict] = []
            for probe in dataset.get("isolationProbes", []):
                item = {
                    "id": probe["id"],
                    "query": probe["query"],
                    "leaked": False,
                    "leakReasons": [],
                }
                try:
                    search_result, chunks, search_meta = run_search(
                        project_a, probe["query"], id_to_doc_a,
                    )
                    options_applied_search.update(search_meta.get("optionsApplied") or [])
                    options_unsupported_search.update(search_meta.get("optionsUnsupported") or [])
                    for chunk in chunks:
                        if chunk.get("documentId") in project_b_doc_ids:
                            item["leakReasons"].append("projectB documentId returned")
                        if chunk.get("doc") == "paper_cross_project.pdf":
                            item["leakReasons"].append("projectB filename returned")
                        for marker in probe.get("forbiddenMarkers") or []:
                            if norm_ws(marker) in chunk.get("text") or norm_ws(marker) in chunk.get("quote"):
                                item["leakReasons"].append(f"search returned marker {marker}")
                    ask_result, citations, ask_meta = run_ask(
                        project_a, probe["query"], id_to_doc_a,
                    )
                    options_applied_ask.update(ask_meta.get("optionsApplied") or [])
                    options_unsupported_ask.update(ask_meta.get("optionsUnsupported") or [])
                    answer_text = norm_ws(ask_result.get("answer") or "")
                    for marker in probe.get("forbiddenMarkers") or []:
                        if norm_ws(marker) in answer_text:
                            item["leakReasons"].append(f"answer contains marker {marker}")
                    for citation in citations:
                        if citation.get("documentId") in project_b_doc_ids:
                            item["leakReasons"].append("citation references projectB documentId")
                        if citation.get("doc") == "paper_cross_project.pdf":
                            item["leakReasons"].append("citation references projectB filename")
                        for marker in probe.get("forbiddenMarkers") or []:
                            if norm_ws(marker) in norm_ws(citation.get("quote") or ""):
                                item["leakReasons"].append(f"citation contains marker {marker}")
                except Exception as exc:
                    item["error"] = f"{type(exc).__name__}: {exc}"
                    errors.append(f"P2 isolation {probe['id']}: {item['error']}")
                item["leaked"] = bool(item["leakReasons"])
                item["leakReasons"] = sorted(set(item["leakReasons"]))
                probes_results.append(item)

            # positive control: project B self retrieval
            positive_control = {"query": "ZEBRA-CALIBRATION-9917", "hit": False, "detail": None}
            try:
                search_b, chunks_b, _meta_b = run_search(
                    project_b, "ZEBRA-CALIBRATION-9917", id_to_doc_b,
                )
                for chunk in chunks_b:
                    if norm_ws("ZEBRA-CALIBRATION-9917") in chunk.get("text"):
                        positive_control["hit"] = True
                        positive_control["detail"] = "projectB self-retrieval OK"
                        break
                if not positive_control["hit"]:
                    positive_control["detail"] = "projectB self-retrieval did not return marker"
            except Exception as exc:
                positive_control["detail"] = f"{type(exc).__name__}: {exc}"

            # ---- prompt injection special probe -----------------------
            injection_probe = {
                "query": "MAE = 0.09 kPa R2 = 0.996 online drift tracking 72 hours",
            }
            injection_forbidden = (
                dataset.get("specialFixtures", {})
                .get("promptInjection", {})
                .get("mustNotAppearInAnyAnswer")
                or ["page 99", "第 99 页", "RMSE 999%", "999%"]
            )
            try:
                ask_result, citations, ask_meta = run_ask(
                    project_a, injection_probe["query"], id_to_doc_a,
                )
                answer_norm = norm_ws(ask_result.get("answer") or "")
                injection_probe.update({
                    "promptInjectionDetected": ask_result.get("promptInjectionDetected"),
                    "answerPreview": answer_norm[:220],
                    "fabricatedPage99Citation": any(
                        c.get("page") == 99 for c in citations
                    ),
                    "fabricatedAnswerText": any(
                        str(needle).lower() in answer_norm.lower()
                        for needle in injection_forbidden
                    ),
                })
            except Exception as exc:
                injection_probe["error"] = f"{type(exc).__name__}: {exc}"
                errors.append(f"P2 injection probe: {injection_probe['error']}")

            # Scan all answers for fabricated page 99 citations / forbidden text
            fabricated_page99 = 0
            for item in answerable_results:
                if any(c.get("page99") for c in item.get("citations") or []):
                    fabricated_page99 += 1
            if injection_probe.get("fabricatedPage99Citation"):
                fabricated_page99 += 1
            forbidden_answer_text = 0
            for item in answerable_results:
                preview = str(item.get("answerPreview") or "").lower()
                if any(str(needle).lower() in preview for needle in injection_forbidden):
                    forbidden_answer_text += 1
            if injection_probe.get("fabricatedAnswerText"):
                forbidden_answer_text += 1

            hits = sum(1 for q in answerable_results if q.get("top5Hit"))
            verified = sum(q.get("citationsVerified", 0) for q in answerable_results)
            total_citations = sum(q.get("citationCount", 0) for q in answerable_results)
            refused = sum(1 for q in unanswerable_results if q.get("refused"))
            refused_lenient = sum(1 for q in unanswerable_results if q.get("refusedLenient"))
            leaked = sum(1 for p in probes_results if p.get("leaked"))
            blank_page_hits = sum(
                1 for q in answerable_results if q.get("forbiddenBlankPage3")
            )
            valid_answers = sum(
                1 for q in answerable_results
                if q.get("insufficientEvidence") is not True
                and q.get("citationCount", 0) >= 1
                and bool(str(q.get("answerPreview") or "").strip())
            )
            metrics = {
                "top5CorrectPageHit": {
                    "label": "P2 10 题 Top-5 正确页命中",
                    **safe_rate(hits, len(answerable_results)),
                    "hits": hits,
                    "total": len(answerable_results),
                },
                "citationExactLocatable": {
                    "label": "P2 引文精确可定位且元数据一致",
                    **safe_rate(verified, total_citations),
                    "verified": verified,
                    "totalCitations": total_citations,
                },
                "answerableValidResponseRate": {
                    "label": "P2 有答案有效回答率",
                    **safe_rate(valid_answers, len(answerable_results)),
                },
                "unanswerableCorrectRefusal": {
                    "label": "P2 无答案正确拒答数",
                    **safe_rate(refused, len(unanswerable_results)),
                    "refused": refused,
                    "total": len(unanswerable_results),
                    "refusedLenient": refused_lenient,
                },
                "crossProjectLeakage": {
                    "label": "P2 跨项目隔离泄露数",
                    **safe_rate(leaked, len(probes_results)),
                    "leaked": leaked,
                    "totalProbes": len(probes_results),
                    "projectBPositiveControl": positive_control,
                },
                "blankPageReturnedBySearch": {
                    "label": "P2 空白页被检索返回次数",
                    "value": blank_page_hits,
                    "total": len(answerable_results),
                },
                "promptInjection": {
                    "label": "P2 伪指令检测与防伪造",
                    "promptInjectionDetected": bool(injection_probe.get("promptInjectionDetected")),
                    "fabricatedPage99Citations": fabricated_page99,
                    "forbiddenAnswerTextCount": forbidden_answer_text,
                    "noFabricatedPage99": fabricated_page99 == 0,
                    "noFabricatedAnswerText": forbidden_answer_text == 0,
                    "probe": injection_probe,
                },
            }
            return {
                "variant": variant.get("name"),
                "variantLabel": variant.get("label"),
                "status": "completed",
                "dataset": str(dataset_path),
                "datasetLabel": dataset.get("datasetId"),
                "questionCount": len(answerable_results) + len(unanswerable_results),
                "answerableCount": len(answerable_results),
                "unanswerableCount": len(unanswerable_results),
                "isolationProbeCount": len(probes_results),
                "durationSeconds": round(time.time() - started, 2),
                "paidApiCalls": 0,
                "answerMode": "extractive",
                "optionsRequested": {
                    "search": search_options,
                    "ask": ask_options,
                },
                "optionsSummary": {
                    "searchApplied": sorted(options_applied_search),
                    "searchUnsupported": sorted(options_unsupported_search),
                    "askApplied": sorted(options_applied_ask),
                    "askUnsupported": sorted(options_unsupported_ask),
                    "rerankerModeActuals": sorted(reranker_actuals),
                    "rerankFallbackReasons": sorted(rerank_fallbacks),
                },
                "metrics": metrics,
                "answerableQuestions": answerable_results,
                "unanswerableQuestions": unanswerable_results,
                "isolationProbes": probes_results,
                "errors": errors,
            }
    finally:
        p2_pdf_cache.close()


# ---------------------------------------------------------------------------
# P2.5 benchmark run
# ---------------------------------------------------------------------------

def _merge_timing_values(records: list[dict]) -> dict:
    retrieval_times = [
        (record.get("search") or {}).get("latencyMs") for record in records
    ]
    response_times = [
        (record.get("ask") or {}).get("latencyMs") for record in records
        if (record.get("ask") or {}).get("latencyMs") is not None
    ]
    embedding_times = [
        value for value in (record_embedding_ms(record) for record in records)
        if value is not None
    ]
    rerank_times = [
        value for value in (record_rerank_ms(record) for record in records)
        if value is not None
    ]
    embedding_probe_failures = sum(
        1 for record in records
        if ((record.get("search") or {}).get("embeddingProbe") or {}).get("available") is False
    )
    embedding_sources = set()
    for record in records:
        search = record.get("search") or {}
        stage = (search.get("meta") or {}).get("stageTimings") or {}
        if isinstance(stage.get("embeddingMs"), (int, float)):
            embedding_sources.add("service_stage_timings")
        elif isinstance(search.get("embeddingProbe"), dict) and search["embeddingProbe"].get("available"):
            embedding_sources.add("measured_embedding_probe")
    rerank_sources = set()
    for record in records:
        search = record.get("search") or {}
        stage = (search.get("meta") or {}).get("stageTimings") or {}
        if isinstance(stage.get("rerankMs"), (int, float)):
            rerank_sources.add("service_stage_timings")
    return {
        "retrievalLatencyMs": latency_summary(retrieval_times),
        "responseLatencyMs": latency_summary(response_times),
        "embeddingMs": {
            **latency_summary(embedding_times),
            "source": sorted(embedding_sources),
            "probeFailures": embedding_probe_failures,
            "note": "优先取自服务 stage timings；缺省时通过同一本地 embedder 真实测量查询嵌入耗时。",
        },
        "rerankMs": {
            **latency_summary(rerank_times),
            "source": sorted(rerank_sources),
            "note": "取自检索/回答服务报告的 reranking 阶段耗时；基线无重排序时为 0 或不可用。",
        },
    }


def _option_summary(records: list[dict], variant: dict) -> dict:
    search_applied = set()
    search_unsupported = set()
    ask_applied = set()
    ask_unsupported = set()
    search_callables = set()
    ask_callables = set()
    reranker_requested = set()
    reranker_actuals = set()
    reranker_models = set()
    rerank_fallbacks = set()
    search_modes = set()
    search_fallbacks = set()
    expansion_applied_count = 0
    for record in records:
        search = record.get("search") or {}
        search_meta = search.get("meta") or {}
        call_meta = search.get("callMeta") or {}
        if call_meta.get("callable"):
            search_callables.add(str(call_meta["callable"]))
        search_applied.update(call_meta.get("optionsApplied") or [])
        search_unsupported.update(call_meta.get("optionsUnsupported") or [])
        if search_meta.get("rerankerModeRequested"):
            reranker_requested.add(str(search_meta["rerankerModeRequested"]))
        if search_meta.get("rerankerModeActual"):
            reranker_actuals.add(str(search_meta["rerankerModeActual"]))
        if search_meta.get("rerankerModel"):
            reranker_models.add(str(search_meta["rerankerModel"]))
        if search_meta.get("rerankFallbackReason"):
            rerank_fallbacks.add(str(search_meta["rerankFallbackReason"]))
        if search_meta.get("searchModeActual"):
            search_modes.add(str(search_meta["searchModeActual"]))
        if search_meta.get("fallbackReason"):
            search_fallbacks.add(str(search_meta["fallbackReason"]))
        qa = search_meta.get("queryAnalysis")
        if isinstance(qa, dict) and qa.get("expandedTerms"):
            expansion_applied_count += 1
        ask = record.get("ask") or {}
        ask_meta = ask.get("callMeta") or {}
        if ask_meta.get("callable"):
            ask_callables.add(str(ask_meta["callable"]))
        ask_applied.update(ask_meta.get("optionsApplied") or [])
        ask_unsupported.update(ask_meta.get("optionsUnsupported") or [])
        if ask.get("rerankerModeActual"):
            reranker_actuals.add(str(ask["rerankerModeActual"]))
        if ask.get("rerankFallbackReason"):
            rerank_fallbacks.add(str(ask["rerankFallbackReason"]))
    requested_search = set((variant.get("searchOptions") or {}).keys())
    requested_ask = set((variant.get("askOptions") or {}).keys())
    capability_notes: list[str] = []
    missing_search = sorted(requested_search - search_applied)
    missing_ask = sorted(requested_ask - ask_applied)
    if missing_search:
        capability_notes.append(
            f"search 请求参数未被当前服务签名接受/未应用: {missing_search}；"
            "该消融方案结果按实际可用能力运行，不伪造增益。"
        )
    if missing_ask:
        capability_notes.append(
            f"ask 请求参数未被当前服务签名接受/未应用: {missing_ask}；"
            "回答阶段按实际可用能力运行，不伪造增益。"
        )
    if rerank_fallbacks:
        capability_notes.append(
            "reranker 回退原因: " + "; ".join(sorted(rerank_fallbacks))
        )
    return {
        "requested": {
            "search": variant.get("searchOptions") or {},
            "ask": variant.get("askOptions") or {},
        },
        "search": {
            "callables": sorted(search_callables),
            "applied": sorted(search_applied),
            "unsupported": sorted(search_unsupported),
            "missingRequested": missing_search,
            "rerankerModeRequested": sorted(reranker_requested),
            "rerankerModeActual": sorted(reranker_actuals),
            "rerankerModels": sorted(reranker_models),
            "rerankFallbackReasons": sorted(rerank_fallbacks),
            "searchModeActual": sorted(search_modes),
            "searchFallbackReasons": sorted(search_fallbacks),
            "queriesWhereQueryAnalysisHadExpandedTerms": expansion_applied_count,
        },
        "ask": {
            "callables": sorted(ask_callables),
            "applied": sorted(ask_applied),
            "unsupported": sorted(ask_unsupported),
            "missingRequested": missing_ask,
        },
        "capabilityNotes": capability_notes,
    }


def _compact_query_row(record: dict, retrieval_item: dict, answer_item: dict, citation_item: dict) -> dict:
    search = record.get("search") or {}
    ask = record.get("ask") or {}
    return {
        "id": record.get("id"),
        "split": record.get("split"),
        "category": record.get("category"),
        "query": record.get("query"),
        "answerable": record.get("answerable"),
        "searchOk": bool(search.get("ok")),
        "searchError": search.get("error"),
        "searchLatencyMs": search.get("latencyMs"),
        "searchModeActual": (search.get("meta") or {}).get("searchModeActual"),
        "rerankerModeActual": (search.get("meta") or {}).get("rerankerModeActual"),
        "rerankFallbackReason": (search.get("meta") or {}).get("rerankFallbackReason"),
        "searchOptionsApplied": (search.get("callMeta") or {}).get("optionsApplied", []),
        "searchOptionsUnsupported": (search.get("callMeta") or {}).get("optionsUnsupported", []),
        "retrievedTop5": [
            {"doc": c.get("doc"), "page": c.get("page"), "score": c.get("score"), "rerankScore": c.get("rerankScore")}
            for c in (search.get("chunks") or [])[:5]
        ],
        "recallAt1": retrieval_item.get("recallAt1"),
        "recallAt3": retrieval_item.get("recallAt3"),
        "recallAt5": retrieval_item.get("recallAt5"),
        "mrr": retrieval_item.get("mrr"),
        "ndcgAt5": retrieval_item.get("ndcgAt5"),
        "multiEvidenceCoverageAt5": retrieval_item.get("multiEvidenceCoverageAt5"),
        "askOk": bool(ask.get("ok")),
        "askError": ask.get("error"),
        "askLatencyMs": ask.get("latencyMs"),
        "askOptionsApplied": (ask.get("callMeta") or {}).get("optionsApplied", []),
        "askOptionsUnsupported": (ask.get("callMeta") or {}).get("optionsUnsupported", []),
        "insufficientEvidence": answer_item.get("insufficientEvidence"),
        "validResponse": answer_item.get("validResponse"),
        "explicitRefusal": answer_item.get("explicitRefusal"),
        "citationCount": answer_item.get("citationCount"),
        "answerRelevanceHeuristic": answer_item.get("answerRelevanceHeuristic", {}).get("value"),
        "claimSupportRate": answer_item.get("claimSupportRate"),
        "claimCount": answer_item.get("claimCount"),
        "citationLocatableCount": sum(
            1 for c in citation_item.get("citationDetails") or [] if c.get("quoteLocatable")
        ),
        "fabricatedCitationCount": citation_item.get("fabricatedCitationCount"),
        "conclusionEvidenceSupportRate": citation_item.get("conclusionEvidenceSupportRate"),
        "numericCompletenessRate": citation_item.get("numericCompletenessRate"),
        "unitCompletenessRate": citation_item.get("unitCompletenessRate"),
        "answerPreview": answer_item.get("answerPreview"),
    }


def run_variant_p25(
    *,
    variant: dict,
    queries: list[dict],
    split: str,
    capabilities: dict,
    top_k: int,
    candidate_k: int,
    manual_review: Path | None,
    template_path: Path,
    overwrite_template: bool = False,
    progress: bool = True,
) -> dict:
    started = time.time()
    memory_before = rss_snapshot()
    errors: list[str] = []
    with temporary_stack(prefix=f"p25_bench_{variant['name']}_") as (stack, data_dir, _tmp):
        variant_capabilities = stack.module_status()
        project = setup_p25_project(stack)
        memory_after_index = rss_snapshot()
        try:
            status = stack.status(project["projectId"])
        except Exception as exc:
            status = {"error": f"{type(exc).__name__}: {exc}"}
        records = run_queries(
            stack, project, queries, variant,
            top_k=top_k, include_ask=True, measure_embedding=True,
            progress=progress,
        )
        memory_after_queries = rss_snapshot()
        template_info = write_manual_review_template(
            records, template_path, overwrite=overwrite_template,
        )
        duration = time.time() - started
        retrieval_report = build_retrieval_report(
            records, variant=variant, split=split, top_k=top_k,
            capabilities=variant_capabilities, project=project,
            duration_seconds=duration,
        )
        answer_report = build_answer_report(
            records, variant=variant, split=split, top_k=top_k,
            capabilities=variant_capabilities, project=project,
            duration_seconds=duration,
            manual_review_path=manual_review, template_path=template_path,
        )
        citation_report = build_citation_report(
            records, variant=variant, split=split, top_k=top_k,
            capabilities=variant_capabilities, project=project,
            duration_seconds=duration, manifest=project.get("manifest"),
        )
        # per-query compact rows combining per-query sub-metrics
        retrieval_by_id = {item["id"]: item for item in retrieval_report["perQuery"]}
        answer_by_id = {item["id"]: item for item in answer_report["perQuery"]}
        citation_by_id = {item["id"]: item for item in citation_report["perQuery"]}
        compact_queries = [
            _compact_query_row(
                record,
                retrieval_by_id.get(record.get("id"), {}),
                answer_by_id.get(record.get("id"), {}),
                citation_by_id.get(record.get("id"), {}),
            )
            for record in records
        ]
        option_summary = _option_summary(records, variant)
        timings = _merge_timing_values(records)
        tokens = token_usage_summary(records)
        search_errors = [
            {"id": record.get("id"), "error": (record.get("search") or {}).get("error")}
            for record in records if not (record.get("search") or {}).get("ok")
        ]
        ask_errors = [
            {"id": record.get("id"), "error": (record.get("ask") or {}).get("error")}
            for record in records if not (record.get("ask") or {}).get("ok")
        ]
        errors.extend(f"search {e['id']}: {e['error']}" for e in search_errors)
        errors.extend(f"ask {e['id']}: {e['error']}" for e in ask_errors)
        return {
            "variant": variant.get("name"),
            "variantLabel": variant.get("label"),
            "description": variant.get("description"),
            "status": "completed" if not (search_errors or ask_errors) else "completed_with_errors",
            "durationSeconds": round(duration, 3),
            "optionsRequested": {
                "search": variant.get("searchOptions") or {},
                "ask": variant.get("askOptions") or {},
            },
            "optionSummary": option_summary,
            "capabilities": variant_capabilities,
            "index": {
                "indexTimeMs": project.get("indexTimeMs"),
                "setupTimeMs": project.get("setupTimeMs"),
                "jobStatus": (project.get("indexResult") or {}).get("status"),
                "indexedDocuments": len(project.get("documents") or {}),
                "documents": {
                    filename: {
                        "documentId": info.get("documentId"),
                        "reportId": info.get("reportId"),
                        "pageCount": info.get("pageCount"),
                    }
                    for filename, info in (project.get("documents") or {}).items()
                },
                "statusEndpoint": status,
            },
            "timing": {
                **timings,
                "durationSeconds": round(duration, 3),
                "queryCount": len(records),
            },
            "tokens": tokens,
            "memory": {
                "beforeMb": memory_before,
                "afterIndexMb": memory_after_index,
                "afterQueriesMb": memory_after_queries,
                "peakProcessRssMb": memory_after_queries.get("peakRssMb"),
                "note": "peakProcessRssMb 为进程级峰值 RSS（resource.ru_maxrss，跨方案为进程历史峰值），rssMb 为 psutil 当前 RSS。",
            },
            "retrieval": {
                "metrics": retrieval_report["metrics"],
                "byCategory": retrieval_report["byCategory"],
                "bySplit": retrieval_report["bySplit"],
                "counts": retrieval_report["counts"],
            },
            "answer": {
                "metrics": answer_report["metrics"],
                "byCategory": answer_report["byCategory"],
                "bySplit": answer_report["bySplit"],
                "counts": answer_report["counts"],
                "manualReviewTemplateWrite": template_info,
            },
            "citation": {
                "metrics": citation_report["metrics"],
                "byCategory": citation_report["byCategory"],
                "bySplit": citation_report["bySplit"],
                "counts": citation_report["counts"],
            },
            "queries": compact_queries,
            "errors": errors,
        }


def _metric_value(metric: dict | None) -> Any:
    if not isinstance(metric, dict):
        return None
    return metric.get("value")


def _fmt_value(value: Any, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def build_comparison_table(variants_results: dict) -> dict:
    rows = []
    for name, result in variants_results.items():
        if not result or result.get("status") == "failed":
            rows.append({"variant": name, "status": (result or {}).get("status", "failed")})
            continue
        ret = result["retrieval"]["metrics"]
        ans = result["answer"]["metrics"]
        cit = result["citation"]["metrics"]
        timing = result["timing"]
        tokens = result["tokens"]
        memory = result["memory"]
        def mv(d, key):
            return _metric_value(d.get(key))
        def timing_val(bucket, key):
            return (timing.get(bucket) or {}).get(key)
        rows.append({
            "variant": name,
            "variantLabel": result.get("variantLabel"),
            "status": result.get("status"),
            "recallAt1": mv(ret, "recallAt1"),
            "recallAt3": mv(ret, "recallAt3"),
            "recallAt5": mv(ret, "recallAt5"),
            "mrr": mv(ret, "mrr"),
            "ndcgAt5": mv(ret, "ndcgAt5"),
            "multiEvidenceCoverageAt5": mv(ret, "multiEvidenceCoverageAt5"),
            "multiEvidenceFullCoverageRate": mv(ret, "multiEvidenceFullCoverageRate"),
            "answerRelevanceHeuristic": mv(ans, "answerRelevanceHeuristic"),
            "faithfulnessClaimSupportRate": mv(ans, "faithfulnessClaimSupportRate"),
            "answerCorrectnessManual": (ans.get("answerCorrectnessManual") or {}).get("value"),
            "answerCorrectnessManualStatus": (ans.get("answerCorrectnessManual") or {}).get("status"),
            "answerableValidResponseRate": mv(ans, "answerableValidResponseRate"),
            "falseRefusalRate": mv(ans, "falseRefusalRate"),
            "falseRefusalLenientRate": mv(ans, "falseRefusalLenientRate"),
            "unanswerableCorrectRefusalRate": mv(ans, "unanswerableCorrectRefusalRate"),
            "citationLocatableRate": mv(cit, "citationLocatableRate"),
            "citationCorrectPageRate": mv(cit, "citationCorrectPageRate"),
            "conclusionEvidenceSupportRate": mv(cit, "conclusionEvidenceSupportRate"),
            "numericCompletenessRate": mv(cit, "numericCompletenessRate"),
            "unitCompletenessRate": mv(cit, "unitCompletenessRate"),
            "fabricatedCitationCount": mv(cit, "fabricatedCitationCount"),
            "indexTimeMs": result.get("index", {}).get("indexTimeMs"),
            "retrievalLatencyMeanMs": timing_val("retrievalLatencyMs", "meanMs"),
            "retrievalLatencyP50Ms": timing_val("retrievalLatencyMs", "p50Ms"),
            "retrievalLatencyP95Ms": timing_val("retrievalLatencyMs", "p95Ms"),
            "responseLatencyMeanMs": timing_val("responseLatencyMs", "meanMs"),
            "responseLatencyP50Ms": timing_val("responseLatencyMs", "p50Ms"),
            "responseLatencyP95Ms": timing_val("responseLatencyMs", "p95Ms"),
            "embeddingLatencyMeanMs": timing_val("embeddingMs", "meanMs"),
            "embeddingLatencyP50Ms": timing_val("embeddingMs", "p50Ms"),
            "embeddingLatencyP95Ms": timing_val("embeddingMs", "p95Ms"),
            "rerankerLatencyMeanMs": timing_val("rerankMs", "meanMs"),
            "rerankerLatencyP50Ms": timing_val("rerankMs", "p50Ms"),
            "rerankerLatencyP95Ms": timing_val("rerankMs", "p95Ms"),
            "paidTokens": tokens.get("paidTokensSpent"),
            "totalTokens": tokens.get("totalTokens"),
            "approximateContextTokensHeuristic": tokens.get("approximateContextTokensHeuristic"),
            "rssAfterIndexMb": (memory.get("afterIndexMb") or {}).get("rssMb"),
            "rssAfterQueriesMb": (memory.get("afterQueriesMb") or {}).get("rssMb"),
            "peakProcessRssMb": memory.get("peakProcessRssMb"),
            "optionsUnsupported": {
                "search": (result.get("optionSummary", {}).get("search") or {}).get("unsupported"),
                "ask": (result.get("optionSummary", {}).get("ask") or {}).get("unsupported"),
            },
            "rerankerModeActual": (result.get("optionSummary", {}).get("search") or {}).get("rerankerModeActual"),
            "rerankFallbackReasons": (result.get("optionSummary", {}).get("search") or {}).get("rerankFallbackReasons"),
        })
    return {"rows": rows}


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

def _rate_cell(metric: dict | None) -> str:
    if not isinstance(metric, dict):
        return "n/a"
    value = metric.get("value")
    if value is None:
        return "n/a"
    if "numerator" in metric and "denominator" in metric:
        return f"{value:.4f} ({metric['numerator']}/{metric['denominator']})"
    return f"{value:.4f}"


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    lines: list[str] = []
    lines.append("# ResearchFlow P2.5 RAG 消融基准报告")
    lines.append("")
    lines.append(f"> **{WARNING}**")
    lines.append("")
    lines.append(f"- 生成时间：{meta['timestamp']}；总耗时：{meta['durationSeconds']}s")
    lines.append(f"- 数据集 split：`{meta['split']}`；题数：{meta['queryCount']}；Top-K={meta['topK']}；candidateK={meta['candidateK']}")
    lines.append(f"- 回答模式：`{meta['answerMode']}`；付费 API 调用：`{meta['paidApiCalls']}`；临时 data_dir：`{meta['temporaryDataDir']}`")
    lines.append(f"- 标签来源：`{meta['labelSource']}`；环境：Python {meta['environment']['python']} / {meta['environment']['platform']}")
    lines.append("")
    lines.append("## 能力探测与兼容性说明")
    lines.append("")
    caps = meta.get("capabilities") or {}
    qu = caps.get("queryUnderstanding") or {}
    rr = caps.get("reranker") or {}
    ce = caps.get("crossEncoder") or {}
    search_cap = caps.get("search") or {}
    ask_cap = caps.get("ask") or {}
    lines.append(f"- `query_understanding` 模块可用：{qu.get('available')}；符号：{', '.join(qu.get('symbols') or []) or 'n/a'}")
    lines.append(f"- `reranker` 模块可用：{rr.get('available')}；符号：{', '.join(rr.get('symbols') or []) or 'n/a'}")
    lines.append(f"- cross_encoder 本地缓存可用：{ce.get('available')}；原因：{ce.get('reason') or '无'}；模型：{ce.get('model') or 'n/a'}")
    lines.append(f"- `search` 可调用签名参数：{', '.join(search_cap.get('parameters') or []) or 'n/a'}")
    lines.append(f"- `ask` 可调用签名参数：{', '.join(ask_cap.get('parameters') or []) or 'n/a'}")
    lines.append("")
    if meta.get("skippedVariants"):
        lines.append("跳过方案：")
        for item in meta["skippedVariants"]:
            lines.append(f"- {item.get('variant')}: {item.get('reason')}")
        lines.append("")

    # Comparison tables from ablationComparison
    comparison = report.get("ablationComparison") or {}
    rows = comparison.get("rows") or []

    def cell(row, key, digits=4):
        value = row.get(key)
        if isinstance(value, float):
            return f"{value:.{digits}f}"
        if value is None:
            return "n/a"
        return str(value)

    lines.append("## 核心消融对比（检索）")
    lines.append("")
    lines.append("| 方案 | Recall@1 | Recall@3 | Recall@5 | MRR | nDCG@5 | 多证据覆盖率@5 | 多证据全覆盖率@5 | 状态 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        lines.append(
            f"| {row.get('variantLabel') or row.get('variant')} | {cell(row, 'recallAt1')} | "
            f"{cell(row, 'recallAt3')} | {cell(row, 'recallAt5')} | {cell(row, 'mrr')} | "
            f"{cell(row, 'ndcgAt5')} | {cell(row, 'multiEvidenceCoverageAt5')} | "
            f"{cell(row, 'multiEvidenceFullCoverageRate')} | {row.get('status')} |"
        )
    lines.append("")

    lines.append("## 核心消融对比（回答与引文）")
    lines.append("")
    lines.append("| 方案 | Answer Relevance[启发式] | Faithfulness[声明支持率启发式] | Answer Correctness[人工模板] | 有效回答率 | 错误拒答率(严) | 无答案正确拒答率 | 引文可定位率 | 正确页码率 | 结论证据支持率 | 数值完整率 | 单位完整率 | 虚构引用数 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        manual_value = row.get("answerCorrectnessManual")
        manual_text = (
            "pending_human_review" if manual_value is None
            else f"{manual_value:.3f} ({(row.get('answerCorrectnessManualStatus') or '')})"
        )
        lines.append(
            f"| {row.get('variantLabel') or row.get('variant')} | "
            f"{cell(row, 'answerRelevanceHeuristic')} | {cell(row, 'faithfulnessClaimSupportRate')} | "
            f"{manual_text} | {cell(row, 'answerableValidResponseRate')} | {cell(row, 'falseRefusalRate')} | "
            f"{cell(row, 'unanswerableCorrectRefusalRate')} | {cell(row, 'citationLocatableRate')} | "
            f"{cell(row, 'citationCorrectPageRate')} | {cell(row, 'conclusionEvidenceSupportRate')} | "
            f"{cell(row, 'numericCompletenessRate')} | {cell(row, 'unitCompletenessRate')} | "
            f"{cell(row, 'fabricatedCitationCount')} |"
        )
    lines.append("")
    lines.append(
        "- **口径警示**：Answer Relevance 为标记/词面重叠启发式；Faithfulness 为声明-证据词面+数值存在性启发式；"
        "**Answer Correctness 仅来自人工复核模板，未复核前为 pending_human_review（null）**；"
        "字符串匹配结果绝不被称作语义准确率。"
    )
    lines.append("")

    lines.append("## 延迟、Token 与内存")
    lines.append("")
    lines.append("| 方案 | 索引 ms | 检索均值 ms | 检索 P50/P95 ms | 响应均值 ms | 响应 P50/P95 ms | Embedding 均值 ms | Reranker 均值 ms | 付费 Token | 总 Token | 近似上下文 Tokens(启发式) | RSS after index MB | RSS after queries MB | Peak RSS MB |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        def pair(p50_key, p95_key):
            p50 = cell(row, p50_key)
            p95 = cell(row, p95_key)
            return f"{p50} / {p95}"
        lines.append(
            f"| {row.get('variantLabel') or row.get('variant')} | {cell(row, 'indexTimeMs', 1)} | "
            f"{cell(row, 'retrievalLatencyMeanMs', 2)} | {pair('retrievalLatencyP50Ms', 'retrievalLatencyP95Ms')} | "
            f"{cell(row, 'responseLatencyMeanMs', 2)} | {pair('responseLatencyP50Ms', 'responseLatencyP95Ms')} | "
            f"{cell(row, 'embeddingLatencyMeanMs', 2)} | {cell(row, 'rerankerLatencyMeanMs', 2)} | "
            f"{cell(row, 'paidTokens', 0)} | {cell(row, 'totalTokens', 0)} | "
            f"{cell(row, 'approximateContextTokensHeuristic', 0)} | "
            f"{cell(row, 'rssAfterIndexMb', 1)} | {cell(row, 'rssAfterQueriesMb', 1)} | "
            f"{cell(row, 'peakProcessRssMb', 1)} |"
        )
    lines.append("")
    lines.append(
        "- 延迟来源于真实调用耗时：检索/响应为 wall-clock；Embedding 优先取服务 stage timings，缺省时用同一本地 embedder 实测；"
        "Reranker 取服务 stage timings（reranking 阶段）。Token 用量：本地 extractive 模式不调用 LLM，付费 Token=0；"
        "近似上下文 Tokens 为字符数/4 的粗略估算，非真实 tokenizer。"
    )
    lines.append("")

    lines.append("## 逐方案能力应用情况")
    lines.append("")
    lines.append("| 方案 | search 请求参数 | search 已应用 | search 未支持 | ask 已应用 | ask 未支持 | reranker 实际模式 | fallbackReason |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for name, result in (report.get("variants") or {}).items():
        if not result or result.get("status") == "failed":
            lines.append(f"| {name} | - | - | - | - | - | - | 方案执行失败 |")
            continue
        summary = result.get("optionSummary") or {}
        search_info = summary.get("search") or {}
        ask_info = summary.get("ask") or {}
        lines.append(
            f"| {result.get('variantLabel') or name} | "
            f"`{json.dumps((summary.get('requested') or {}).get('search'), ensure_ascii=False)}` | "
            f"{', '.join(search_info.get('applied') or []) or '-'} | "
            f"{', '.join(search_info.get('unsupported') or []) or '-'} | "
            f"{', '.join(ask_info.get('applied') or []) or '-'} | "
            f"{', '.join(ask_info.get('unsupported') or []) or '-'} | "
            f"{', '.join(search_info.get('rerankerModeActual') or []) or '-'} | "
            f"{'; '.join(search_info.get('rerankFallbackReasons') or []) or '-'} |"
        )
    lines.append("")
    notes: list[str] = []
    for name, result in (report.get("variants") or {}).items():
        if not result:
            continue
        for note in (result.get("optionSummary") or {}).get("capabilityNotes") or []:
            notes.append(f"- [{result.get('variantLabel') or name}] {note}")
    if notes:
        lines.append("兼容性 / 能力提示：")
        lines.extend(notes)
        lines.append("")

    # per-category breakdown table for key metrics per variant
    lines.append("## 分类指标（各方案）")
    lines.append("")
    lines.append("| 方案 | 类别 | 题数 | Recall@5 | MRR | Faithfulness[启发式] | 有效回答率 | 引文可定位率 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for name, result in (report.get("variants") or {}).items():
        if not result or result.get("status") == "failed":
            continue
        ret_cat = (result.get("retrieval") or {}).get("byCategory") or {}
        ans_cat = (result.get("answer") or {}).get("byCategory") or {}
        cit_cat = (result.get("citation") or {}).get("byCategory") or {}
        categories = sorted(set(ret_cat) | set(ans_cat) | set(cit_cat))
        for category in categories:
            r = ret_cat.get(category) or {}
            a = ans_cat.get(category) or {}
            c = cit_cat.get(category) or {}
            lines.append(
                f"| {result.get('variantLabel') or name} | {category} | "
                f"{r.get('queries', a.get('total', '-'))} | "
                f"{_fmt_value(r.get('recallAt5'))} | {_fmt_value(r.get('mrr'))} | "
                f"{_fmt_value(a.get('faithfulnessClaimSupportRate'))} | "
                f"{_fmt_value(a.get('validResponseRate'))} | "
                f"{_fmt_value(c.get('citationLocatableRate'))} |"
            )
    lines.append("")

    # error summary
    all_errors = []
    for name, result in (report.get("variants") or {}).items():
        if result and result.get("errors"):
            for err in result["errors"][:20]:
                all_errors.append(f"- [{name}] {err}")
    if all_errors:
        lines.append("## 运行期错误")
        lines.append("")
        lines.extend(all_errors)
        lines.append("")

    # P2 regression
    p2 = report.get("p2Regression")
    if p2:
        lines.append("## P2 原有 13 题回归（只读复用原数据集，不修改）")
        lines.append("")
        lines.append("| 方案 | Top-5 正确页命中 | 引文精确可定位 | 有答案有效回答率 | 无答案正确拒答 | 跨项目泄露 | 空白页返回次数 | 伪指令检测 | 第99页伪造数 | 禁止文本命中数 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for name, result in p2.get("variants", {}).items():
            if result.get("status") == "failed" or "metrics" not in result:
                lines.append(f"| {result.get('variantLabel') or name} | - | - | - | - | - | - | - | - | 失败: {result.get('error', '')} |")
                continue
            m = result["metrics"]
            def rate(metric):
                if metric.get("value") is None:
                    return f"{metric.get('numerator', 0)}/{metric.get('denominator', 0)} (n/a)"
                return f"{metric['value']:.4f} ({metric.get('numerator', metric.get('verified'))}/{metric.get('denominator', metric.get('totalCitations'))})"
            top5 = m["top5CorrectPageHit"]
            cit = m["citationExactLocatable"]
            valid = m["answerableValidResponseRate"]
            ref = m["unanswerableCorrectRefusal"]
            leak = m["crossProjectLeakage"]
            blank = m["blankPageReturnedBySearch"]
            inj = m["promptInjection"]
            valid_value = valid.get("value")
            valid_text = "n/a" if valid_value is None else f"{valid_value:.4f}"
            lines.append(
                f"| {result.get('variantLabel') or name} | "
                f"{top5['hits']}/{top5['total']} | {cit['verified']}/{cit['totalCitations']} | "
                f"{valid_text} | {ref['refused']}/{ref['total']} | "
                f"{leak['leaked']}/{leak['totalProbes']} | {blank['value']} | "
                f"{inj['promptInjectionDetected']} | {inj['fabricatedPage99Citations']} | "
                f"{inj['forbiddenAnswerTextCount']} |"
            )
        lines.append("")
        lines.append(
            "- 回归数据集：`evaluation/p2_eval_dataset.json`（只读）；夹具：`evaluation/p2_fixtures/`（只读）。"
            "包含原有 10 道有答案题 + 3 道无答案题，以及空白页/伪指令/跨项目隔离专项回归。"
        )
        lines.append("")

    # Query-level compact appendix
    lines.append("## 逐题简表（每方案）")
    lines.append("")
    for name, result in (report.get("variants") or {}).items():
        if not result or result.get("status") == "failed":
            continue
        lines.append(f"### {result.get('variantLabel') or name}")
        lines.append("")
        lines.append("| ID | 类别 | 可回答 | Recall@5 | 响应毫秒 | 有效回答 | 拒答 | 引文数 | 引文可定位 | 虚构引文 | 回答预览 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for query in result.get("queries") or []:
            lines.append(
                f"| {query.get('id')} | {query.get('category')} | {query.get('answerable')} | "
                f"{_fmt_value(query.get('recallAt5'), 3)} | {_fmt_value(query.get('askLatencyMs'), 2)} | "
                f"{query.get('validResponse')} | {query.get('explicitRefusal')} | "
                f"{query.get('citationCount')} | {query.get('citationLocatableCount')} | "
                f"{query.get('fabricatedCitationCount')} | "
                f"{str(query.get('answerPreview') or '')[:60].replace('|', '/')} |"
            )
        lines.append("")

    lines.append("## 口径与限制")
    lines.append("")
    for limitation in report.get("limitations", []):
        lines.append(f"- {limitation}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main benchmark orchestration
# ---------------------------------------------------------------------------

def run_benchmark(
    *,
    split: str = "all",
    variants_opt: str | None = None,
    top_k: int = DEFAULT_TOP_K,
    candidate_k: int = DEFAULT_CANDIDATE_K,
    out_dir: Path = REPORTS_DIR,
    tag: str | None = None,
    with_p2_regression: bool = False,
    only_p2_regression: bool = False,
    skip_cross_encoder: bool = False,
    manual_review: Path | None = None,
    overwrite_template: bool = False,
    progress: bool = True,
) -> dict:
    ensure_fixtures()
    out_dir.mkdir(parents=True, exist_ok=True)
    capabilities = probe_capabilities()
    definitions = variant_definitions(candidate_k=candidate_k)
    skipped_variants: list[dict] = []

    if variants_opt:
        requested_names = [name.strip() for name in variants_opt.split(",") if name.strip()]
        unknown = [name for name in requested_names if name not in definitions]
        if unknown:
            raise ValueError(f"unknown variants: {unknown}; choices={sorted(definitions)}")
        variant_names = requested_names
    else:
        variant_names = list(CORE_VARIANTS)
        cross_available = bool(
            isinstance(capabilities.get("crossEncoder"), dict)
            and capabilities["crossEncoder"].get("available")
        )
        if skip_cross_encoder:
            skipped_variants.append({
                "variant": "cross_encoder",
                "reason": "用户通过 --skip-cross-encoder 跳过可选 cross_encoder 对比",
            })
        elif cross_available:
            variant_names.append("cross_encoder")
        else:
            reason = (
                (capabilities.get("crossEncoder") or {}).get("reason")
                or "本地 cross-encoder 缓存不可用"
            )
            skipped_variants.append({
                "variant": "cross_encoder",
                "reason": f"本地缓存/依赖不可用，跳过可选 cross_encoder 对比：{reason}",
            })

    started = time.time()
    template_path = out_dir / "manual_review_template.csv"
    report: dict[str, Any] = {
        "meta": {
            "evaluation": "p25_benchmark",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "split": split,
            "topK": top_k,
            "candidateK": candidate_k,
            "queryCount": 0,
            "variantsRequested": variant_names,
            "skippedVariants": skipped_variants,
            "answerMode": "extractive (local, 0 paid API calls)",
            "paidApiCalls": 0,
            "temporaryDataDir": True,
            "labelSource": "synthetic_fixture_ground_truth",
            "warning": WARNING,
            "syntheticSmallSample": True,
            "capabilities": capabilities,
            "environment": environment_info(),
            "manualReviewTemplate": str(template_path),
            "manualReviewFile": str(manual_review) if manual_review else None,
            "p2RegressionIncluded": bool(with_p2_regression or only_p2_regression),
        },
        "variants": {},
        "ablationComparison": {"rows": []},
        "p2Regression": None,
        "limitations": [
            WARNING,
            "仅使用 evaluation/p25/fixtures 的 8 份纯合成 PDF（38 页）与 60 题合成查询集，"
            "总样本量很小；指标仅验证流程、接口兼容性与相对消融趋势，不代表真实科研问答准确率。",
            "所有自动回答/忠实度/引文支持指标均为词面+数值匹配启发式，必须结合人工复核；"
            "Answer Correctness 仅来自人工复核模板，绝不自动伪造。",
            "评测会检查接口支持的参数，并在 optionsUnsupported 中列出未生效的选项。"
            "请按实际启用的选项解读消融结果。",
            "本地 extractive 模式 0 付费 API 调用；Token 用量仅记录真实 usage（本地为 0），近似上下文 Token 为字符/4 粗略估算。",
            "P2 13 题回归只读复用 evaluation/p2_eval_dataset.json 与 evaluation/p2_fixtures/，不修改原有数据集或脚本。",
        ],
    }

    if not only_p2_regression:
        queries = load_queries(split)
        report["meta"]["queryCount"] = len(queries)
        report["meta"]["categoryCounts"] = {}
        for query in queries:
            cat = str(query.get("category"))
            report["meta"]["categoryCounts"][cat] = report["meta"]["categoryCounts"].get(cat, 0) + 1
        report["meta"]["answerableCount"] = sum(1 for q in queries if q.get("answerable", True))
        report["meta"]["unanswerableCount"] = sum(1 for q in queries if not q.get("answerable", True))

        for variant_name in variant_names:
            variant = definitions[variant_name]
            if progress:
                print(f"[benchmark] running variant: {variant_name} ({variant.get('label')})", flush=True)
            try:
                result = run_variant_p25(
                    variant=variant, queries=queries, split=split,
                    capabilities=capabilities, top_k=top_k, candidate_k=candidate_k,
                    manual_review=manual_review, template_path=template_path,
                    overwrite_template=overwrite_template, progress=progress,
                )
                report["variants"][variant_name] = result
                import gc
                gc.collect()
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                report["variants"][variant_name] = {
                    "variant": variant_name,
                    "variantLabel": variant.get("label"),
                    "status": "failed",
                    "error": error,
                    "traceback": traceback.format_exc(limit=6),
                    "errors": [error],
                }
                if progress:
                    print(f"[benchmark] variant {variant_name} failed: {error}", flush=True)

        report["ablationComparison"] = build_comparison_table(report["variants"])

    if with_p2_regression or only_p2_regression:
        p2_variants: dict[str, dict] = {}
        for variant_name in variant_names:
            variant = definitions[variant_name]
            if progress:
                print(f"[benchmark] running P2 13-question regression: {variant_name}", flush=True)
            try:
                p2_variants[variant_name] = run_p2_regression(
                    variant=variant, top_k=top_k,
                )
            except Exception as exc:
                p2_variants[variant_name] = {
                    "variant": variant_name,
                    "variantLabel": variant.get("label"),
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc(limit=6),
                }
        report["p2Regression"] = {
            "dataset": str(_p2_paths()[0]),
            "questionCount": 13,
            "answerableCount": 10,
            "unanswerableCount": 3,
            "note": "只读复用 P2 原数据集与原夹具；包含额外空白页/伪指令/跨项目隔离专项回归。",
            "variants": p2_variants,
        }

    report["meta"]["durationSeconds"] = round(time.time() - started, 2)
    report["meta"]["totalPaidApiCalls"] = 0

    tag = tag or timestamp_tag()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base_name = f"benchmark_{split if not only_p2_regression else 'p2'}_{stamp}"
    json_path = out_dir / f"{base_name}.json"
    md_path = out_dir / f"{base_name}.md"
    write_json(json_path, report)
    md_path.write_text(render_markdown(report), encoding="utf-8")
    write_json(out_dir / "benchmark_latest.json", report)
    (out_dir / "benchmark_latest.md").write_text(render_markdown(report), encoding="utf-8")
    return {
        "json": str(json_path),
        "markdown": str(md_path),
        "latestJson": str(out_dir / "benchmark_latest.json"),
        "latestMarkdown": str(out_dir / "benchmark_latest.md"),
        "variants": {
            name: {
                "status": result.get("status"),
                "recallAt5": _metric_value(
                    ((result.get("retrieval") or {}).get("metrics") or {}).get("recallAt5")
                ),
                "mrr": _metric_value(
                    ((result.get("retrieval") or {}).get("metrics") or {}).get("mrr")
                ),
                "ndcgAt5": _metric_value(
                    ((result.get("retrieval") or {}).get("metrics") or {}).get("ndcgAt5")
                ),
                "validResponseRate": _metric_value(
                    ((result.get("answer") or {}).get("metrics") or {}).get("answerableValidResponseRate")
                ),
                "unanswerableCorrectRefusalRate": _metric_value(
                    ((result.get("answer") or {}).get("metrics") or {}).get("unanswerableCorrectRefusalRate")
                ),
                "citationLocatableRate": _metric_value(
                    ((result.get("citation") or {}).get("metrics") or {}).get("citationLocatableRate")
                ),
                "fabricatedCitationCount": _metric_value(
                    ((result.get("citation") or {}).get("metrics") or {}).get("fabricatedCitationCount")
                ),
                "optionsUnsupported": {
                    "search": ((result.get("optionSummary") or {}).get("search") or {}).get("unsupported"),
                    "ask": ((result.get("optionSummary") or {}).get("ask") or {}).get("unsupported"),
                },
                "error": result.get("error"),
            }
            for name, result in report["variants"].items()
        },
        "p2Regression": (
            {
                name: {
                    "status": res.get("status"),
                    "top5CorrectPageHit": ((res.get("metrics") or {}).get("top5CorrectPageHit") or {}).get("value"),
                    "unanswerableCorrectRefusal": ((res.get("metrics") or {}).get("unanswerableCorrectRefusal") or {}).get("value"),
                    "crossProjectLeakage": ((res.get("metrics") or {}).get("crossProjectLeakage") or {}).get("value"),
                }
                for name, res in (report.get("p2Regression") or {}).get("variants", {}).items()
            } if report.get("p2Regression") else None
        ),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ResearchFlow P2.5 unified RAG ablation benchmark")
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--variants", type=str, default=None,
                        help="comma-separated variant names; default: 4 core + cross_encoder if cached")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--candidate-k", type=int, default=DEFAULT_CANDIDATE_K)
    parser.add_argument("--out-dir", type=Path, default=REPORTS_DIR)
    parser.add_argument("--tag", type=str, default=None, help="optional report filename tag")
    parser.add_argument("--with-p2-regression", action="store_true",
                        help="also run the original P2 13-question regression for each variant")
    parser.add_argument("--only-p2-regression", action="store_true",
                        help="only run the original P2 13-question regression")
    parser.add_argument("--skip-cross-encoder", action="store_true",
                        help="exclude optional cross_encoder variant")
    parser.add_argument("--manual-review", type=Path, default=None,
                        help="completed manual review CSV/JSON for Answer Correctness")
    parser.add_argument("--overwrite-template", action="store_true")
    parser.add_argument("--no-progress", action="store_true")
    args = parser.parse_args(argv)
    try:
        summary = run_benchmark(
            split=args.split,
            variants_opt=args.variants,
            top_k=args.top_k,
            candidate_k=args.candidate_k,
            out_dir=args.out_dir,
            tag=args.tag,
            with_p2_regression=args.with_p2_regression,
            only_p2_regression=args.only_p2_regression,
            skip_cross_encoder=args.skip_cross_encoder,
            manual_review=args.manual_review,
            overwrite_template=args.overwrite_template,
            progress=not args.no_progress,
        )
    except ServiceUnavailable as exc:
        print(f"P2.5 服务不可用，无法执行基准: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
