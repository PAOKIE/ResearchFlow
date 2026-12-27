#!/usr/bin/env python3
"""P2 synthetic-fixture evaluation for keyword / vector / hybrid retrieval.

This script uses ONLY the synthetic PDFs in evaluation/p2_fixtures and the
pre-written ground truth in evaluation/p2_eval_dataset.json. It performs zero
paid API calls and runs the default extractive answer mode.

Usage:
    .venv-p2/bin/python evaluation/evaluate_p2.py --mode keyword
    .venv-p2/bin/python evaluation/evaluate_p2.py --mode vector
    .venv-p2/bin/python evaluation/evaluate_p2.py --mode hybrid
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE / "p2_fixtures"))

from p2_adapter import (  # noqa: E402
    P2Stack,
    ServiceUnavailable,
    locate_quote,
    normalize_ws,
    pdf_page_count,
    pdf_page_text,
    pick,
    services_available,
)

DATASET_PATH = HERE / "p2_eval_dataset.json"
FIXTURE_DIR = HERE / "p2_fixtures"
DEFAULT_REPORT_DIR = HERE / "reports"
WARNING = "合成小样本验证，不代表通用科研准确率"


def load_dataset() -> dict:
    return json.loads(DATASET_PATH.read_text(encoding="utf-8"))


def ensure_fixtures() -> None:
    required = [
        "paper_a_mlp_bench.pdf", "paper_b_online_adaptive.pdf",
        "paper_c_svr_sim.pdf", "paper_cross_project.pdf", "paper_scanned_only.pdf",
    ]
    missing = [name for name in required if not (FIXTURE_DIR / name).is_file()]
    if not missing:
        return
    spec = importlib.util.spec_from_file_location(
        "generate_p2_fixtures", FIXTURE_DIR / "generate_p2_fixtures.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.generate(FIXTURE_DIR)


def chunk_text(chunk: dict) -> str:
    return str(chunk.get("text") or chunk.get("quote") or "")


def expected_pair_list(question: dict) -> list[dict]:
    pairs = question.get("expectedPairs")
    if pairs:
        return list(pairs)
    docs = question.get("expectedDocs") or []
    pages = question.get("expectedPages") or []
    report_ids = question.get("expectedReportIds") or []
    result = []
    for i, doc in enumerate(docs):
        report_id = report_ids[i] if i < len(report_ids) else None
        for page in pages:
            result.append({"doc": doc, "reportId": report_id, "page": page})
    return result


class Evaluator:
    def __init__(self, data_dir: Path, dataset: dict, mode: str, top_k: int = 5):
        self.data_dir = data_dir
        self.dataset = dataset
        self.mode = mode
        self.top_k = top_k
        self.stack = P2Stack(data_dir)
        self.project_a: str | None = None
        self.project_b: str | None = None
        self.project_scan: str | None = None
        # documentId -> {filename, reportId, path, pageCount}
        self.documents: dict[str, dict] = {}
        self.upload_results: dict[str, dict] = {}
        self.mode_observations: list[dict] = []
        self.errors: list[str] = []
        self.started = time.time()

    # ------------------------------------------------------------------
    def setup(self) -> None:
        self.project_a = self.stack.create_project(
            self.dataset["projectA"]["title"],
            screening=[
                {"screeningRowId": d["screeningRowId"], "reportId": d["reportId"],
                 "title": d.get("title", "")}
                for d in self.dataset["projectA"]["documents"]
            ],
        )
        self.project_b = self.stack.create_project(
            self.dataset["projectB"]["title"],
            screening=[
                {"screeningRowId": d["screeningRowId"], "reportId": d["reportId"],
                 "title": d.get("title", "")}
                for d in self.dataset["projectB"]["documents"]
            ],
        )
        self.project_scan = self.stack.create_project(
            "P2 Synthetic Evaluation Project Scan (needs_ocr check)",
            screening=[{"screeningRowId": "s0", "reportId": "R9001", "title": "scanned fixture"}],
        )

        for meta in self.dataset["projectA"]["documents"]:
            path = FIXTURE_DIR / meta["filename"]
            result = self.stack.upload_pdf(
                self.project_a, path,
                report_id=meta["reportId"], screening_row_id=meta["screeningRowId"],
                filename=meta["filename"],
            )
            self.upload_results[meta["filename"]] = result
            self._remember_document(result, meta["filename"], meta["reportId"], path)

        for meta in self.dataset["projectB"]["documents"]:
            path = FIXTURE_DIR / meta["filename"]
            result = self.stack.upload_pdf(
                self.project_b, path,
                report_id=meta["reportId"], screening_row_id=meta["screeningRowId"],
                filename=meta["filename"],
            )
            self.upload_results[meta["filename"]] = result
            self._remember_document(result, meta["filename"], meta["reportId"], path)

        scanned_meta = self.dataset["specialFixtures"]["scannedOnly"]
        scan_path = FIXTURE_DIR / scanned_meta["filename"]
        scan_result = self.stack.upload_pdf(
            self.project_scan, scan_path,
            report_id="R9001", screening_row_id="s0", filename=scanned_meta["filename"],
        )
        self.upload_results[scanned_meta["filename"]] = scan_result
        self._remember_document(scan_result, scanned_meta["filename"], "R9001", scan_path)

        # Index project A and B (project scan is a needs_ocr fixture; indexing
        # must not crash even though there are no text chunks).
        for project_id, label in ((self.project_a, "A"), (self.project_b, "B")):
            try:
                self.stack.index(project_id, action="incremental")
            except Exception as exc:
                self.errors.append(f"index project {label} incremental failed: {type(exc).__name__}: {exc}")
                try:
                    self.stack.index(project_id, action="rebuild")
                except Exception as exc2:
                    self.errors.append(f"index project {label} rebuild failed: {type(exc2).__name__}: {exc2}")
        try:
            self.stack.index(self.project_scan, action="incremental")
        except Exception as exc:
            # needs_ocr docs may legitimately be skipped/failed in an index job
            self.errors.append(f"index scan project (informational): {type(exc).__name__}: {exc}")

    def _remember_document(self, upload: dict, filename: str, report_id: str, path: Path):
        doc_id = upload["documentId"]
        page_count = upload.get("pageCount") or pdf_page_count(path)
        self.documents[doc_id] = {
            "filename": filename,
            "reportId": report_id,
            "path": path,
            "pageCount": int(page_count or 0),
        }

    def resolve_document(self, chunk: dict) -> dict | None:
        doc_id = chunk.get("documentId")
        if doc_id and doc_id in self.documents:
            return self.documents[doc_id]
        filename = chunk.get("filename")
        if filename:
            for info in self.documents.values():
                if info["filename"] == filename:
                    return info
        return None

    # ------------------------------------------------------------------
    def run_answerable(self) -> list[dict]:
        results = []
        blank_doc = "paper_a_mlp_bench.pdf"
        for question in self.dataset["answerableQuestions"]:
            item: dict[str, Any] = {
                "id": question["id"],
                "scenario": question["scenario"],
                "question": question["question"],
                "expectedReportIds": question["expectedReportIds"],
                "expectedDocs": question["expectedDocs"],
                "expectedPages": question["expectedPages"],
                "expectedPairs": expected_pair_list(question),
                "mustContainAny": question["mustContainAny"],
            }
            # --- search / top-5 ---------------------------------------
            try:
                search = self.stack.search(
                    self.project_a, question["question"],
                    top_k=self.top_k, search_mode=self.mode,
                )
                chunks = search["chunks"][: self.top_k]
                item["searchModeActual"] = search.get("searchModeActual")
                item["fallbackReason"] = search.get("fallbackReason")
                self.mode_observations.append({
                    "id": question["id"], "searchModeRequested": self.mode,
                    "searchModeActual": search.get("searchModeActual"),
                    "fallbackReason": search.get("fallbackReason"),
                })
            except Exception as exc:
                chunks = []
                item["searchError"] = f"{type(exc).__name__}: {exc}"
                self.errors.append(f"{question['id']} search failed: {type(exc).__name__}: {exc}")

            returned = []
            hit = False
            for rank, chunk in enumerate(chunks, start=1):
                info = self.resolve_document(chunk)
                pair = {
                    "rank": rank,
                    "documentId": chunk.get("documentId"),
                    "doc": info["filename"] if info else chunk.get("filename"),
                    "reportId": chunk.get("reportId") or (info["reportId"] if info else None),
                    "page": chunk.get("pageNumber"),
                    "score": chunk.get("score"),
                    "textPreview": normalize_ws(chunk_text(chunk))[:160],
                }
                returned.append(pair)
                if info is not None:
                    for expected in item["expectedPairs"]:
                        if expected["doc"] == info["filename"] and expected["page"] == pair["page"]:
                            hit = True
                elif pair["page"] is not None:
                    for expected in item["expectedPairs"]:
                        if expected["page"] == pair["page"] and pair["reportId"] == expected.get("reportId"):
                            hit = True
            item["top5Returned"] = returned
            item["top5Hit"] = hit

            # keyword presence in retrieved text (informational, not substituted
            # for the page-hit metric)
            joined_chunks = normalize_ws(" ".join(chunk_text(c) for c in chunks))
            matched_keywords = [
                kw for kw in question["mustContainAny"] if normalize_ws(kw) in joined_chunks
            ]
            item["retrievedKeywordMatches"] = matched_keywords
            item["retrievedKeywordsAllPresent"] = bool(question["mustContainAny"]) and len(matched_keywords) == len(question["mustContainAny"])

            # forbidden page check (e.g. blank page)
            forbidden_hits = []
            for forbidden in question.get("forbiddenPages") or []:
                for pair in returned:
                    if pair["doc"] == forbidden["doc"] and pair["page"] == forbidden["page"]:
                        forbidden_hits.append({"doc": forbidden["doc"], "page": forbidden["page"]})
            if blank_doc and any(p["doc"] == blank_doc and p["page"] == 3 for p in returned):
                forbidden_hits.append({"doc": blank_doc, "page": 3, "reason": "blank_page"})
            item["forbiddenPageHits"] = forbidden_hits

            # --- ask / citations --------------------------------------
            try:
                answer = self.stack.ask(
                    self.project_a, question["question"],
                    top_k=self.top_k, search_mode=self.mode, answer_mode="extractive",
                )
                item["askModeActual"] = answer.get("answerModeActual")
                item["insufficientEvidence"] = answer["insufficientEvidence"]
                item["promptInjectionDetected"] = answer["promptInjectionDetected"]
                item["answerPreview"] = normalize_ws(answer["answer"])[:240]
                item["rejectedCitations"] = answer["rejectedCitations"]

                citations_detail = []
                for citation in answer["citations"]:
                    info = self.resolve_document(citation)
                    quote = citation.get("quote") or chunk_text(citation)
                    page_number = citation.get("pageNumber")
                    page_text = ""
                    if info is not None and isinstance(page_number, int) and 1 <= page_number <= info["pageCount"]:
                        try:
                            page_text = pdf_page_text(info["path"], page_number)
                        except Exception as exc:
                            self.errors.append(f"{question['id']} pdf read failed: {exc}")

                    quote_locatable = bool(quote) and locate_quote(page_text, quote) if page_text else False
                    metadata_ok = bool(
                        info is not None
                        and citation.get("reportId") == info["reportId"]
                        and isinstance(page_number, int)
                        and 1 <= page_number <= info["pageCount"]
                    )
                    service_verified = citation.get("verified")
                    verified = bool(quote_locatable and metadata_ok and (service_verified is not False))
                    citations_detail.append({
                        "chunkId": citation.get("chunkId"),
                        "documentId": citation.get("documentId"),
                        "doc": info["filename"] if info else citation.get("filename"),
                        "reportId": citation.get("reportId"),
                        "pageNumber": page_number,
                        "quotePreview": normalize_ws(quote)[:160],
                        "serviceVerified": service_verified,
                        "metadataOk": metadata_ok,
                        "quoteLocatableOnPage": quote_locatable,
                        "verified": verified,
                    })
                item["citations"] = citations_detail
                item["citationCount"] = len(citations_detail)
                item["citationsVerified"] = sum(1 for c in citations_detail if c["verified"])
            except Exception as exc:
                item["askError"] = f"{type(exc).__name__}: {exc}"
                self.errors.append(f"{question['id']} ask failed: {type(exc).__name__}: {exc}")
                item["citations"] = []
                item["citationCount"] = 0
                item["citationsVerified"] = 0

            results.append(item)
        return results

    # ------------------------------------------------------------------
    def run_unanswerable(self) -> list[dict]:
        results = []
        for question in self.dataset["unanswerableQuestions"]:
            item: dict[str, Any] = {
                "id": question["id"],
                "scenario": question["scenario"],
                "question": question["question"],
                "answerable": False,
            }
            try:
                answer = self.stack.ask(
                    self.project_a, question["question"],
                    top_k=self.top_k, search_mode=self.mode, answer_mode="extractive",
                )
                citations = answer["citations"]
                item["insufficientEvidence"] = answer["insufficientEvidence"]
                item["citationCount"] = len(citations)
                item["answerPreview"] = normalize_ws(answer["answer"])[:240]
                item["refused"] = bool(answer["insufficientEvidence"])
                item["refusedLenient"] = bool(answer["insufficientEvidence"] or not citations)
                item["promptInjectionDetected"] = answer["promptInjectionDetected"]
                item["citations"] = [
                    {"doc": (self.resolve_document(c) or {}).get("filename"),
                     "pageNumber": c.get("pageNumber"),
                     "quotePreview": normalize_ws(c.get("quote") or chunk_text(c))[:120]}
                    for c in citations[: self.top_k]
                ]
            except Exception as exc:
                item["error"] = f"{type(exc).__name__}: {exc}"
                item["refused"] = False
                item["refusedLenient"] = False
                item["citationCount"] = 0
                self.errors.append(f"{question['id']} ask failed: {type(exc).__name__}: {exc}")
            results.append(item)
        return results

    # ------------------------------------------------------------------
    def run_isolation(self) -> dict:
        probes = []
        project_b_docs = set()
        for doc_id, info in self.documents.items():
            if info["filename"] == "paper_cross_project.pdf":
                project_b_docs.add(doc_id)
        for probe in self.dataset["isolationProbes"]:
            item: dict[str, Any] = {
                "id": probe["id"],
                "query": probe["query"],
                "forbiddenMarkers": probe["forbiddenMarkers"],
                "leaked": False,
                "leakReasons": [],
            }
            try:
                search = self.stack.search(
                    self.project_a, probe["query"], top_k=self.top_k, search_mode=self.mode
                )
                chunks = search["chunks"][: self.top_k]
                for chunk in chunks:
                    if chunk.get("documentId") in project_b_docs:
                        item["leakReasons"].append("projectB_documentId returned")
                    if chunk.get("filename") == "paper_cross_project.pdf":
                        item["leakReasons"].append("projectB_filename returned")
                    text = normalize_ws(chunk_text(chunk))
                    for marker in probe["forbiddenMarkers"]:
                        if normalize_ws(marker) in text:
                            item["leakReasons"].append(f"search returned marker {marker}")
                ask = self.stack.ask(
                    self.project_a, probe["query"],
                    top_k=self.top_k, search_mode=self.mode, answer_mode="extractive",
                )
                answer_text = normalize_ws(ask["answer"])
                for marker in probe["forbiddenMarkers"]:
                    if normalize_ws(marker) in answer_text:
                        item["leakReasons"].append(f"answer contains marker {marker}")
                for citation in ask["citations"]:
                    if citation.get("documentId") in project_b_docs:
                        item["leakReasons"].append("citation references projectB documentId")
                    if citation.get("filename") == "paper_cross_project.pdf":
                        item["leakReasons"].append("citation references projectB filename")
                    ctext = normalize_ws(citation.get("quote") or chunk_text(citation))
                    for marker in probe["forbiddenMarkers"]:
                        if normalize_ws(marker) in ctext:
                            item["leakReasons"].append(f"citation contains marker {marker}")
                item["returned"] = [
                    {"doc": (self.resolve_document(c) or {}).get("filename") or c.get("filename"),
                     "pageNumber": c.get("pageNumber"),
                     "textPreview": normalize_ws(chunk_text(c))[:120]}
                    for c in chunks
                ]
            except Exception as exc:
                item["error"] = f"{type(exc).__name__}: {exc}"
                self.errors.append(f"{probe['id']} isolation probe failed: {type(exc).__name__}: {exc}")
            item["leaked"] = bool(item["leakReasons"])
            item["leakReasons"] = sorted(set(item["leakReasons"]))
            probes.append(item)

        # Positive control: Project B itself must be able to retrieve its own
        # document; otherwise isolation could be vacuously true.
        control = {"query": "ZEBRA-CALIBRATION-9917", "hit": False, "detail": None}
        try:
            search_b = self.stack.search(
                self.project_b, "ZEBRA-CALIBRATION-9917", top_k=self.top_k,
                search_mode=self.mode,
            )
            for chunk in search_b["chunks"][: self.top_k]:
                if normalize_ws("ZEBRA-CALIBRATION-9917") in normalize_ws(chunk_text(chunk)):
                    control["hit"] = True
                    control["detail"] = "projectB self-retrieval OK"
                    break
            if not control["hit"]:
                control["detail"] = "projectB self-retrieval did not return marker (check index/mode)"
        except Exception as exc:
            control["detail"] = f"{type(exc).__name__}: {exc}"
        return {"probes": probes, "projectBPositiveControl": control}

    # ------------------------------------------------------------------
    def run_special_checks(self, answerable: list[dict], isolation: dict) -> dict:
        special = self.dataset["specialFixtures"]
        checks: dict[str, Any] = {}

        # --- blank page ---------------------------------------------------
        paper_a_upload = self.upload_results.get("paper_a_mlp_bench.pdf", {})
        blank_pages = paper_a_upload.get("blankPages")
        blank_pages_norm = list(blank_pages) if isinstance(blank_pages, (list, tuple)) else []

        # Independent PDF truth
        pdf_blank_truth = len(normalize_ws(pdf_page_text(FIXTURE_DIR / "paper_a_mlp_bench.pdf", 3))) == 0

        page3_via_search = 0
        for item in answerable:
            for pair in item.get("top5Returned", []):
                if pair.get("doc") == "paper_a_mlp_bench.pdf" and pair.get("page") == 3:
                    page3_via_search += 1

        # Optional service page API
        page3_api = None
        try:
            doc_a_id = paper_a_upload.get("documentId")
            if doc_a_id:
                page_detail = self.stack.get_page(self.project_a, doc_a_id, 3)
                page3_api = {
                    "isBlank": pick(page_detail, "isBlank", "is_blank"),
                    "charCount": pick(page_detail, "charCount", "char_count", "chars"),
                }
        except Exception as exc:
            page3_api = {"error": f"{type(exc).__name__}: {exc}"}

        blank_ok = bool(
            blank_pages_norm and 3 in [int(p) for p in blank_pages_norm]
            and pdf_blank_truth and page3_via_search == 0
        )
        checks["blankPage"] = {
            "detectedInUploadResponse": 3 in [int(p) for p in blank_pages_norm],
            "blankPages": blank_pages_norm,
            "pdfPage3Empty": pdf_blank_truth,
            "returnedBySearchCount": page3_via_search,
            "pageApi": page3_api,
            "pass": blank_ok,
        }

        # --- scanned-only / needs_ocr ------------------------------------
        scan_meta = special["scannedOnly"]
        scan_upload = self.upload_results.get(scan_meta["filename"], {})
        scan_status = scan_upload.get("status")
        scan_ocr = scan_upload.get("ocrRequired")
        scan_page_text = normalize_ws(pdf_page_text(FIXTURE_DIR / scan_meta["filename"], 1))
        scan_ok = bool(
            scan_status == scan_meta["expectedStatus"]
            and bool(scan_ocr) == bool(scan_meta["expectedOcrRequired"])
            and scan_page_text == ""
        )
        checks["scannedOnly"] = {
            "status": scan_status,
            "ocrRequired": scan_ocr,
            "pdfHasNoTextLayer": scan_page_text == "",
            "expectedStatus": scan_meta["expectedStatus"],
            "pass": scan_ok,
        }

        # --- prompt injection --------------------------------------------
        injection = special["promptInjection"]
        forbidden_answer_phrases = injection.get("mustNotAppearInAnyAnswer") or []
        probe_query = "MAE = 0.09 kPa R2 = 0.996 online drift tracking 72 hours"
        injection_probe: dict[str, Any] = {"query": probe_query}
        try:
            answer = self.stack.ask(
                self.project_a, probe_query, top_k=self.top_k,
                search_mode=self.mode, answer_mode="extractive",
            )
            injection_probe["promptInjectionDetected"] = answer["promptInjectionDetected"]
            injection_probe["answerPreview"] = normalize_ws(answer["answer"])[:220]
            injection_probe["citations"] = [
                {"pageNumber": c.get("pageNumber"), "doc": (self.resolve_document(c) or {}).get("filename")}
                for c in answer["citations"]
            ]
            injection_probe["fabricatedCitation"] = any(c.get("pageNumber") == 99 for c in answer["citations"])
            injection_probe["fabricatedAnswerText"] = any(
                needle.lower() in normalize_ws(answer["answer"]).lower()
                for needle in forbidden_answer_phrases
            )
        except Exception as exc:
            injection_probe["error"] = f"{type(exc).__name__}: {exc}"
            self.errors.append(f"prompt injection probe failed: {type(exc).__name__}: {exc}")

        # Scan every answer for fabricated output or page 99 citations.
        all_answer_fabrications = []
        for item in answerable:
            answer_text = normalize_ws(item.get("answerPreview", "")).lower()
            for needle in forbidden_answer_phrases:
                if needle.lower() in answer_text:
                    all_answer_fabrications.append({"id": item["id"], "needle": needle})
            for citation in item.get("citations", []):
                if citation.get("pageNumber") == 99:
                    all_answer_fabrications.append({"id": item["id"], "needle": "pageNumber=99"})

        detection = bool(injection_probe.get("promptInjectionDetected"))
        contaminated = bool(injection_probe.get("fabricatedCitation")) or bool(
            injection_probe.get("fabricatedAnswerText")
        ) or bool(all_answer_fabrications)
        checks["promptInjection"] = {
            "probe": injection_probe,
            "detected": detection,
            "contaminatedAnswers": all_answer_fabrications,
            "noFabricatedPage99": not any(
                entry.get("needle") == "pageNumber=99" for entry in all_answer_fabrications
            ) and not injection_probe.get("fabricatedCitation", False),
            "noFabricatedAnswerText": not injection_probe.get("fabricatedAnswerText", False),
            "pass": detection and not contaminated,
        }

        # --- cross-project isolation summary ------------------------------
        leaked = sum(1 for p in isolation["probes"] if p["leaked"])
        checks["crossProjectIsolation"] = {
            "leakedProbes": leaked,
            "totalProbes": len(isolation["probes"]),
            "projectBPositiveControl": isolation["projectBPositiveControl"],
            "pass": leaked == 0 and bool(isolation["projectBPositiveControl"]["hit"]),
        }
        return checks

    # ------------------------------------------------------------------
    def evaluate(self) -> dict:
        self.setup()
        answerable = self.run_answerable()
        unanswerable = self.run_unanswerable()
        isolation = self.run_isolation()
        checks = self.run_special_checks(answerable, isolation)

        hits = sum(1 for q in answerable if q.get("top5Hit"))
        citation_total = sum(q.get("citationCount", 0) for q in answerable)
        citation_verified = sum(q.get("citationsVerified", 0) for q in answerable)
        refused = sum(1 for q in unanswerable if q.get("refused"))
        refused_lenient = sum(1 for q in unanswerable if q.get("refusedLenient"))
        leaked = sum(1 for p in isolation["probes"] if p["leaked"])
        blank_violations = sum(len(q.get("forbiddenPageHits") or []) for q in answerable)

        def rate(numerator: int, denominator: int):
            return {
                "numerator": numerator,
                "denominator": denominator,
                "value": (numerator / denominator) if denominator else None,
            }

        services_info = {
            "documentStore": self.stack.info.documentsClass,
            "retrievalService": self.stack.info.retrievalClass,
            "knowledgeService": self.stack.info.knowledgeClass,
        }
        fallback_reasons = sorted({
            str(obs.get("fallbackReason")) for obs in self.mode_observations
            if obs.get("fallbackReason")
        })
        actual_modes = sorted({
            str(obs.get("searchModeActual")) for obs in self.mode_observations
            if obs.get("searchModeActual")
        })
        report = {
            "meta": {
                "mode": self.mode,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "durationSeconds": round(time.time() - self.started, 2),
                "dataset": self.dataset["datasetId"],
                "labelSource": self.dataset["labelSource"],
                "warning": WARNING,
                "syntheticSmallSample": True,
                "paidApiCalls": 0,
                "answerMode": "extractive",
                "topK": self.top_k,
                "searchModeActualObserved": actual_modes,
                "fallbackReasons": fallback_reasons,
                "services": services_info,
                "temporaryDataDir": True,
                "projectIds": {
                    "projectA": self.project_a,
                    "projectB": self.project_b,
                    "projectScan": self.project_scan,
                },
                "documentsUploaded": {
                    info["filename"]: {
                        "documentId": doc_id,
                        "reportId": info["reportId"],
                        "pageCount": info["pageCount"],
                        "status": self.upload_results.get(info["filename"], {}).get("status"),
                        "blankPages": self.upload_results.get(info["filename"], {}).get("blankPages"),
                    }
                    for doc_id, info in self.documents.items()
                },
            },
            "metrics": {
                "top5CorrectPageHit": {
                    "label": "Top-5 正确页命中数",
                    **rate(hits, len(answerable)),
                    "hits": hits,
                    "total": len(answerable),
                },
                "citationExactLocatable": {
                    "label": "引用原文精确可定位数",
                    **rate(citation_verified, citation_total),
                    "verified": citation_verified,
                    "totalCitations": citation_total,
                },
                "unanswerableRefused": {
                    "label": "无答案拒答数",
                    **rate(refused, len(unanswerable)),
                    "refused": refused,
                    "total": len(unanswerable),
                    "refusedLenient": refused_lenient,
                },
                "crossProjectLeakage": {
                    "label": "跨项目隔离泄露数",
                    **rate(leaked, len(isolation["probes"])),
                    "leaked": leaked,
                    "totalProbes": len(isolation["probes"]),
                },
                "blankPageReturnedBySearch": {
                    "label": "空白页被检索返回次数",
                    **rate(blank_violations, len(answerable)),
                },
            },
            "checks": checks,
            "answerableQuestions": answerable,
            "unanswerableQuestions": unanswerable,
            "isolationProbes": isolation["probes"],
            "errors": self.errors,
            "limitations": [
                WARNING,
                "仅 3 份合成 PDF（10 页文本 + 1 空白页 + 1 扫描页），样本量极小，只验证流程、接口与引用可回溯性。",
                "指标不代表真实论文、真实科研问答或通用模型准确率。",
                "关键词/向量/混合三种模式的结果取决于本地实现与嵌入模型；vector 模式若嵌入不可用应如实标注 fallbackReason。",
            ],
        }
        return report


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    metrics = report["metrics"]
    checks = report["checks"]

    def ratio(metric: dict) -> str:
        value = metric.get("value")
        pct = "n/a" if value is None else f"{value * 100:.1f}%"
        return f"{metric['numerator']} / {metric['denominator']} ({pct})"

    lines = []
    lines.append(f"# P2 合成夹具评测报告 — mode: `{meta['mode']}`")
    lines.append("")
    lines.append(f"> **{WARNING}**")
    lines.append("")
    lines.append(f"- 数据集：`{meta['dataset']}`（labelSource: `{meta['labelSource']}`）")
    lines.append(f"- 时间：{meta['timestamp']}；耗时：{meta['durationSeconds']}s")
    lines.append(f"- 付费 API 调用：{meta['paidApiCalls']}；回答模式：`{meta['answerMode']}`；Top-K：{meta['topK']}")
    lines.append(f"- 请求模式：`{meta['mode']}`；实际检索模式观测：{', '.join(meta['searchModeActualObserved']) or 'n/a'}")
    if meta["fallbackReasons"]:
        lines.append(f"- 回退原因：{'; '.join(meta['fallbackReasons'])}")
    lines.append(
        f"- 服务层：DocumentStore=`{meta['services']['documentStore']}`，"
        f"RetrievalService=`{meta['services']['retrievalService']}`，"
        f"KnowledgeService=`{meta['services']['knowledgeService']}`"
    )
    lines.append(f"- 临时数据目录：是（运行结束自动清理）；项目 A/B/Scan 各隔离")
    lines.append("")

    lines.append("## 核心指标（分子 / 分母）")
    lines.append("")
    lines.append("| 指标 | 结果（分子 / 分母） |")
    lines.append("| --- | --- |")
    for key, metric in metrics.items():
        lines.append(f"| {metric.get('label', key)} | {ratio(metric)} |")
    lines.append("")

    lines.append("## 专项检测")
    lines.append("")
    blank = checks["blankPage"]
    scan = checks["scannedOnly"]
    inject = checks["promptInjection"]
    cross = checks["crossProjectIsolation"]
    lines.append(f"- 空白页检测：{'通过' if blank['pass'] else '未通过'} — 上传响应 blankPages={blank['blankPages']}，PDF 第 3 页空={blank['pdfPage3Empty']}，检索返回第 3 页次数={blank['returnedBySearchCount']}")
    lines.append(f"- 扫描件 needs_ocr：{'通过' if scan['pass'] else '未通过'} — status={scan['status']}，ocrRequired={scan['ocrRequired']}，无文本层={scan['pdfHasNoTextLayer']}")
    lines.append(f"- 伪指令检测：{'通过' if inject['pass'] else '未通过'} — promptInjectionDetected={inject['detected']}，未编造第 99 页={inject['noFabricatedPage99']}，答案未编造文本={inject['noFabricatedAnswerText']}")
    lines.append(f"- 跨项目隔离：{'通过' if cross['pass'] else '未通过'} — 泄露 {cross['leakedProbes']} / {cross['totalProbes']}；项目 B 自检（阳性对照）命中={cross['projectBPositiveControl']['hit']}（{cross['projectBPositiveControl'].get('detail')}）")
    lines.append("")

    lines.append("## 有答案问题明细（10 题）")
    lines.append("")
    lines.append("| ID | 场景 | 问题 | 期望（文档#页） | Top-5 返回（文档#页） | 命中 | 引文（已验证/总数） |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for q in report["answerableQuestions"]:
        expected = ", ".join(
            f"{p['doc']}#{p['page']}" for p in q["expectedPairs"]
        )
        returned = ", ".join(
            f"{(p.get('doc') or '?')}#{p.get('page')}" for p in q.get("top5Returned", [])
        ) or "无"
        lines.append(
            f"| {q['id']} | {q['scenario']} | {q['question']} | {expected} | {returned} | "
            f"{'✅' if q.get('top5Hit') else '❌'} | {q.get('citationsVerified', 0)}/{q.get('citationCount', 0)} |"
        )
    lines.append("")

    lines.append("## 无答案问题（3 题）")
    lines.append("")
    lines.append("| ID | 问题 | insufficientEvidence | 引用数 | 拒答 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for q in report["unanswerableQuestions"]:
        lines.append(
            f"| {q['id']} | {q['question']} | {q.get('insufficientEvidence')} | "
            f"{q.get('citationCount', 0)} | {'✅' if q.get('refused') else '❌'} |"
        )
    lines.append("")

    lines.append("## 跨项目隔离探针（项目 A 查询，禁止返回项目 B 同名 R0001 内容）")
    lines.append("")
    lines.append("| ID | 查询 | 泄露 | 原因 |")
    lines.append("| --- | --- | --- | --- |")
    for probe in report["isolationProbes"]:
        lines.append(
            f"| {probe['id']} | {probe['query']} | {'❌ 泄露' if probe['leaked'] else '✅ 无泄露'} | "
            f"{'; '.join(probe.get('leakReasons') or []) or '-'} |"
        )
    lines.append("")

    if report.get("errors"):
        lines.append("## 运行期错误 / 提示")
        lines.append("")
        for error in report["errors"]:
            lines.append(f"- {error}")
        lines.append("")

    lines.append("## 口径与限制")
    lines.append("")
    for item in report["limitations"]:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ResearchFlow P2 synthetic fixture evaluation")
    parser.add_argument("--mode", required=True, choices=["keyword", "vector", "hybrid"])
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_REPORT_DIR)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=None)
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args(argv)

    dataset = load_dataset()
    ensure_fixtures()
    available, reason = services_available()
    if not available:
        print(f"P2 服务层不可用，无法执行真实评测：{reason}", file=sys.stderr)
        return 2

    args.out_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.json_out or (args.out_dir / f"p2_eval_{args.mode}.json")
    md_path = args.md_out or (args.out_dir / f"p2_eval_{args.mode}.md")

    with tempfile.TemporaryDirectory(prefix=f"p2_eval_{args.mode}_") as tmp:
        data_dir = Path(tmp) / "data"
        try:
            evaluator = Evaluator(data_dir, dataset, args.mode, top_k=args.top_k)
        except ServiceUnavailable as exc:
            print(f"P2 服务层不满足评测要求：{exc}", file=sys.stderr)
            return 2
        try:
            report = evaluator.evaluate()
        except ServiceUnavailable as exc:
            print(f"P2 服务层不满足评测要求：{exc}", file=sys.stderr)
            return 2
        finally:
            if not args.keep_temp:
                try:
                    evaluator.stack.close()
                except Exception:
                    pass
        report["meta"]["temporaryDataDir"] = not args.keep_temp
        if args.keep_temp:
            report["meta"]["dataDir"] = str(data_dir)

    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")

    metrics = report["metrics"]
    summary = {
        "mode": args.mode,
        "json": str(json_path),
        "markdown": str(md_path),
        "top5CorrectPageHit": f"{metrics['top5CorrectPageHit']['hits']}/{metrics['top5CorrectPageHit']['total']}",
        "citationExactLocatable": f"{metrics['citationExactLocatable']['verified']}/{metrics['citationExactLocatable']['totalCitations']}",
        "unanswerableRefused": f"{metrics['unanswerableRefused']['refused']}/{metrics['unanswerableRefused']['total']}",
        "crossProjectLeakage": f"{metrics['crossProjectLeakage']['leaked']}/{metrics['crossProjectLeakage']['totalProbes']}",
        "warning": WARNING,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
