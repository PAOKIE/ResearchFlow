"""P3 backend tests: SQLite store guarantees, extraction/comparison APIs, n8n callbacks,
launcher 05/06 registration. Local-only: no real LLM or external network calls."""

from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.test_tasks import PairServer, request, serve
from workbench.server import Handler, WorkbenchServer
from workbench.services.extraction_store import ExtractionStore
from workbench.services.tasks import ApiError


ROOT = Path(__file__).resolve().parents[1]
TOKEN = "synthetic-p3-token-4417"
ID_HEX = set("0123456789abcdef")
TEMPLATE = "sensor_ml_v1"
PROMPT = "scientific_extraction_v1"

PAPER_TEXT = (
    "A piezoresistive pressure sensor with machine learning temperature compensation. "
    "Methods: A CNN model was trained on bench data from 0 to 100 kPa at 25 °C. "
    "Results: The MAE = 0.25 kPa and accuracy 95% on an independent test set. "
    "The sensor range is 0-100 kPa. Deployment on an STM32 MCU with 12 kB RAM. "
    "Limitations: long-term drift was not evaluated by the authors."
)

TABLES = (
    "extraction_jobs", "extraction_documents", "extraction_experiments",
    "extraction_fields", "extraction_evidence", "extraction_reviews",
    "comparison_runs", "comparison_results",
)


def wait_until(predicate, timeout=15.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def request_full(server, method, path, data=None, headers=None, timeout=15):
    """Like tests.test_tasks.request but also returns response headers."""
    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)) as client:
        if isinstance(server, PairServer):
            import socket
            client.sock, peer = socket.socketpair()
            client.sock.settimeout(timeout)
            server.process_request(peer, ("127.0.0.1", 0))
        body = None
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        client.request(method, path, body, headers or {})
        with client.getresponse() as result:
            return result.status, dict(result.headers), result.read()


def is_hex_id(value):
    return isinstance(value, str) and len(value) == 32 and set(value) <= ID_HEX


def fake_result(project_id, document_id, *, algorithm="CNN", marker="v1"):
    """One deterministic extract_document()-shaped result (no network)."""
    return {
        "documentId": document_id, "reportId": "R-" + document_id[:6],
        "title": f"合成论文 {marker}", "docType": "research",
        "templateId": TEMPLATE, "mode": "rule", "modelName": "rule-based",
        "promptVersion": PROMPT, "extractionSource": "rule",
        "documentSummary": "合成摘要",
        "experiments": [{
            "experimentId": "EXP1", "templateId": TEMPLATE, "label": "实验 1",
            "experimentType": "bench", "conditions": {"temperature": "25 °C"},
            "evidenceIds": ["E01"], "fieldCount": 2,
        }],
        "fields": [
            {"field": "algorithm", "label": "算法名称", "group": "algorithm",
             "valueType": "text", "isMetric": False, "templateId": TEMPLATE,
             "experimentId": "EXP1", "status": "reported", "value": algorithm,
             "rawValue": algorithm, "numericValue": None, "unit": "",
             "evidenceId": "E01", "quote": f"{algorithm} model ({marker})",
             "pageNumber": 1, "verificationStatus": "pending", "confidence": 0.9},
            {"field": "sensorRange", "label": "传感器量程", "group": "sensor",
             "valueType": "text", "isMetric": False, "templateId": TEMPLATE,
             "experimentId": "EXP1", "status": "reported", "value": "0-100 kPa",
             "rawValue": "0-100 kPa", "numericValue": None, "unit": "kPa",
             "evidenceId": "E01", "quote": "0 to 100 kPa", "pageNumber": 1,
             "verificationStatus": "pending", "confidence": 0.9},
        ],
        "evidenceMap": {
            "E01": {"evidenceId": "E01", "chunkId": "c1", "documentId": document_id,
                    "projectId": project_id, "pageNumber": 1, "chunkIndex": 0,
                    "charStart": 0, "charEnd": 40, "section": "Results",
                    "text": f"{algorithm} model ({marker})", "textContent": f"{algorithm} model ({marker})",
                    "quote": f"{algorithm} model ({marker})", "score": 1.0,
                    "injectionFlag": False},
        },
        "warnings": [], "parseQuality": {"score": 0.9},
        "tokenUsage": {"promptTokens": 0, "completionTokens": 0, "totalTokens": 0},
        "latencyMs": 1,
    }


class FakeExtractionModule:
    """Stands in for workbench.services.extraction with controllable behaviour."""

    RULE_MODEL_NAME = "rule-based"
    MOCK_MODEL_NAME = "mock"
    PROMPT_VERSION = PROMPT
    DEFAULT_TEMPLATE_ID = TEMPLATE
    EXTRACTION_MODES = ("rule", "mock", "live")

    def __init__(self):
        self.calls = []
        self.fail_docs = set()
        self.block = None
        self.marker = "v1"
        self.algorithm = "CNN"

    def extract_document(self, project_id, document_id, **kwargs):
        self.calls.append(document_id)
        if self.block is not None:
            self.block.wait(10)
        if document_id in self.fail_docs:
            raise ApiError(500, "合成提取失败。", "EXTRACTION_FAILED")
        return fake_result(project_id, document_id,
                           algorithm=self.algorithm, marker=self.marker)


class FakeN8nHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        payload = json.loads(raw.decode("utf-8")) if raw else None
        self.server.received.append(("POST", self.path, dict(self.headers), payload))
        status, body = (self.server.webhook_replies.pop(0)
                        if self.server.webhook_replies else (200, b'{"accepted": true}'))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeOrchestrator:
    def __init__(self, base_url, reachable=True):
        self.base_url = base_url
        self.reachable = reachable

    def workflow_status(self, check_health=False):
        if self.reachable:
            return {"n8nReachable": True, "webhookConfigured": True, "errorCode": None, "error": None}
        return {"n8nReachable": False, "webhookConfigured": False,
                "errorCode": "N8N_UNREACHABLE", "error": "n8n 服务未启动或不可达。"}


class P3TestCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        log = patch.object(Handler, "log_message", lambda *args: None)
        log.start()
        self.addCleanup(log.stop)
        env = patch.dict(os.environ, {
            "RESEARCHFLOW_WEBHOOK_TOKEN": "",
            "RESEARCHFLOW_EXTRACTION_WEBHOOK_URL": "",
            "RESEARCHFLOW_COMPARISON_WEBHOOK_URL": "",
        })
        env.start()
        self.addCleanup(env.stop)
        manager = serve(self.directory)
        self.server = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        self.store = self.server.extraction_store
        self.project = self.api("POST", "/api/projects",
                                {"title": "P3 合成项目", "plan": {"question": "传感器精度"}},
                                status=201)
        self.project_id = self.project["id"]

    def api(self, method, path, data=None, *, status=200, code=None, **kwargs):
        actual, body = request(self.server, method, path, data, **kwargs)
        self.assertEqual(actual, status, body)
        if code:
            self.assertEqual(set(body), {"error", "code"})
            self.assertEqual(body["code"], code)
        return body

    def add_document(self, project_id=None, text=PAPER_TEXT, filename="paper.pdf"):
        project_id = project_id or self.project_id
        document_id = uuid4().hex
        digest = sha256(text.encode("utf-8")).hexdigest()
        timestamp = "2026-01-01T00:00:00+00:00"
        with closing(sqlite3.connect(self.server.store.path)) as db, db:
            db.execute("""
                INSERT INTO documents
                (document_id, project_id, sha256, filename, storage_relpath, mime_type,
                 byte_size, page_count, status, ocr_required, text_fingerprint, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'application/pdf', ?, 1, 'parsed', 0, ?, ?, ?)
            """, (document_id, project_id, digest, filename,
                  f"{project_id}/{document_id}.pdf", len(text), digest, timestamp, timestamp))
            db.execute("""
                INSERT INTO document_pages
                (id, project_id, document_id, page_number, char_count, is_blank,
                 ocr_required, text_content, page_hash)
                VALUES (?, ?, ?, 1, ?, 0, 0, ?, ?)
            """, (uuid4().hex, project_id, document_id, len(text), text, digest))
            db.execute("""
                INSERT INTO document_chunks
                (chunk_id, project_id, document_id, page_number, chunk_index,
                 char_start, char_end, text_content, chunk_hash, section,
                 is_header_footer, created_at)
                VALUES (?, ?, ?, 1, 0, 0, ?, ?, ?, 'Results', 0, ?)
            """, (uuid4().hex, project_id, document_id, len(text), text, digest, timestamp))
        return document_id

    def use_fake_module(self, fake):
        patcher = patch.object(WorkbenchServer, "_extraction_module", return_value=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def start_job(self, document_ids, *, mode="rule", request_id=None, use_workflow=False,
                  status=202, **extra):
        body = {"projectId": self.project_id, "documentIds": document_ids,
                "template": TEMPLATE, "mode": mode, "useWorkflow": use_workflow, **extra}
        if request_id:
            body["requestId"] = request_id
        return self.api("POST", "/api/extraction/start", body, status=status)

    def job(self, job_id, project_id=None):
        return self.api("GET", f"/api/extraction/jobs/{job_id}?projectId={project_id or self.project_id}")

    def wait_job(self, job_id, statuses=("completed", "partial", "failed", "cancelled"), timeout=20):
        ok = wait_until(lambda: self.job(job_id)["status"] in statuses, timeout=timeout)
        detail = self.job(job_id)
        self.assertTrue(ok, detail)
        return detail

    def results(self, **params):
        query = f"projectId={self.project_id}"
        for key, value in params.items():
            if value is not None:
                query += f"&{key}={value}"
        return self.api("GET", f"/api/extraction/results?{query}")

    def review(self, field_id, action, *, project_id=None, status=200, code=None, **extra):
        return self.api("POST", f"/api/extraction/fields/{field_id}/review",
                        {"projectId": project_id or self.project_id, "action": action,
                         "reviewer": "复核员", "comment": "合成复核", **extra},
                        status=status, code=code)

    def process_callback(self, job_id, document_id, *, token=TOKEN, project_id=None, status=200):
        headers = {"X-ResearchFlow-Token": token} if token is not None else {}
        return self.api("POST", f"/api/extraction/jobs/{job_id}/documents/{document_id}/process",
                        {"projectId": project_id or self.project_id}, status=status, headers=headers)

    def fake_job(self, document_ids):
        """Create a job row directly (no worker) for callback-driven tests."""
        return self.store.create_job(
            self.project_id, mode="rule", template_id=TEMPLATE,
            model_name="rule-based", prompt_version=PROMPT, document_ids=document_ids,
        )


class StoreSchemaTests(P3TestCase):
    def test_eight_tables_with_project_id_and_indexes(self):
        with closing(sqlite3.connect(self.server.store.path)) as db:
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table in TABLES:
                self.assertIn(table, names)
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                self.assertIn("project_id", columns, table)
            indexes = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            for index in ("extraction_jobs_project", "extraction_documents_project",
                          "extraction_fields_project", "extraction_evidence_project",
                          "extraction_reviews_field", "comparison_runs_project",
                          "comparison_results_project"):
                self.assertIn(index, indexes)

    def test_mark_document_stale_keeps_manual_rows(self):
        fake = self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        job = self.start_job([doc])
        self.wait_job(job["jobId"])
        fields = self.results()["fields"]
        self.assertTrue(fields)
        target = fields[0]
        self.review(target["fieldId"], "accept")
        self.store.mark_document_stale(self.project_id, doc)
        remaining = self.results()["fields"]
        self.assertEqual([f["fieldId"] for f in remaining], [target["fieldId"]])
        self.assertEqual(remaining[0]["reviewStatus"], "accepted")
        self.assertEqual(fake.calls, [doc])

    def test_save_result_skips_manual_and_refreshes_auto(self):
        fake = self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        job1 = self.start_job([doc])
        self.wait_job(job1["jobId"])
        by_name = {f["fieldKey"]: f for f in self.results()["fields"]}
        manual = by_name["algorithm"]
        self.review(manual["fieldId"], "modify", value="RandomForest", unit="")
        # A second job re-saves a changed auto result for the same content hash.
        job2 = self.fake_job([doc])
        changed = fake_result(self.project_id, doc, algorithm="Transformer", marker="v2")
        saved = self.store.save_document_result(
            job2["jobId"], self.project_id, doc, changed,
            content_hash=sha256(PAPER_TEXT.encode()).hexdigest())
        self.assertEqual(saved["skippedManual"], 1)
        by_name = {f["fieldKey"]: f for f in self.results()["fields"]}
        self.assertEqual(by_name["algorithm"]["reviewStatus"], "modified")
        self.assertEqual(by_name["algorithm"]["rawValue"], "RandomForest")
        self.assertEqual(by_name["algorithm"]["autoValue"], "CNN")
        self.assertEqual(by_name["sensorRange"]["reviewStatus"], "pending")
        # Evidence referenced by the manual field must not be overwritten.
        evidence = self.results()["evidence"]
        self.assertIn("CNN", evidence[0]["quote"])

    def test_content_hash_change_marks_stale(self):
        self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        job1 = self.start_job([doc])
        self.wait_job(job1["jobId"])
        old_field = self.results()["fields"][0]
        job2 = self.fake_job([doc])
        result = fake_result(self.project_id, doc, marker="v2")
        self.store.save_document_result(job2["jobId"], self.project_id, doc, result,
                                        content_hash="f" * 64)
        fields = self.results()["fields"]
        self.assertTrue(fields)
        self.assertNotIn(old_field["fieldId"], {f["fieldId"] for f in fields})
        with closing(sqlite3.connect(self.server.store.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT stale FROM extraction_fields WHERE field_id=?",
                             (old_field["fieldId"],)).fetchone()
            self.assertEqual(row["stale"], 1)


class ExtractionApiTests(P3TestCase):
    def test_preflight_shape_and_blockers(self):
        doc = self.add_document()
        pre = self.api("POST", "/api/extraction/preflight",
                       {"projectId": self.project_id, "documentIds": [doc],
                        "template": TEMPLATE, "mode": "rule", "useWorkflow": False})
        self.assertTrue(pre["canStart"])
        self.assertEqual(pre["blockers"], [])
        self.assertEqual(pre["estimatedApiCalls"], 0)
        self.assertEqual(pre["documentCount"], 1)
        self.assertEqual(pre["needsOcrCount"], 0)
        self.assertTrue(pre["fieldGroups"])
        for group in pre["fieldGroups"]:
            self.assertTrue(group["key"] and group["label"])
            self.assertTrue(group["fields"])
        self.assertEqual(pre["dataScope"]["willSend"], [])
        self.assertTrue(pre["dataScope"]["willNotSend"])
        # Unknown template and empty selection are rejected.
        self.api("POST", "/api/extraction/preflight",
                 {"projectId": self.project_id, "documentIds": [doc], "template": "nope"},
                 status=400, code="INVALID_TEMPLATE")
        self.api("POST", "/api/extraction/preflight",
                 {"projectId": self.project_id, "documentIds": []},
                 status=400, code="NO_DOCUMENTS")

    def test_start_poll_results_with_real_rule_engine(self):
        doc = self.add_document()
        job = self.start_job([doc], request_id="ui-" + uuid4().hex)
        self.assertTrue(is_hex_id(job["jobId"]))
        detail = self.wait_job(job["jobId"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(detail["processedDocs"], 1)
        self.assertEqual(detail["pendingDocumentIds"], [])
        self.assertEqual(detail["mode"], "rule")
        results = self.results(jobId=job["jobId"])
        self.assertTrue(results["fields"])
        for field in results["fields"]:
            self.assertTrue(is_hex_id(field["fieldId"]))
            self.assertEqual(field["reviewStatus"], "pending")
            self.assertIn(field["extractionStatus"],
                          ("reported", "not_reported", "uncertain", "conflicting", "not_applicable"))
        self.assertEqual(results["summary"]["documentCount"], 1)
        self.assertEqual(results["summary"]["pendingReviewCount"], len(results["fields"]))
        # requestId idempotency: same requestId reuses the job.
        again = self.start_job([doc], request_id=None, status=202)
        self.assertNotEqual(again["jobId"], job["jobId"])
        jobs = self.api("GET", f"/api/extraction/jobs?projectId={self.project_id}")["jobs"]
        self.assertEqual(len(jobs), 2)

    def test_request_id_reuse(self):
        self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        rid = "ui-" + uuid4().hex
        job1 = self.start_job([doc], request_id=rid)
        self.wait_job(job1["jobId"])
        job2 = self.start_job([doc], request_id=rid, status=200)
        self.assertEqual(job2["jobId"], job1["jobId"])
        self.assertTrue(job2["reused"])

    def test_cache_hit_on_second_job(self):
        fake = self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        job1 = self.start_job([doc])
        self.wait_job(job1["jobId"])
        self.assertEqual(fake.calls, [doc])
        job2 = self.start_job([doc])
        detail = self.wait_job(job2["jobId"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(fake.calls, [doc])  # no second extraction call
        self.assertTrue(detail["documents"][0]["cacheHit"])
        self.assertFalse(self.job(job1["jobId"])["documents"][0]["cacheHit"])

    def test_live_mode_guards(self):
        doc = self.add_document()
        with patch("workbench.server.llm.is_live_configured", return_value=False):
            self.api("POST", "/api/extraction/start",
                     {"projectId": self.project_id, "documentIds": [doc], "mode": "live"},
                     status=400, code="LIVE_CONFIRMATION_REQUIRED")
            pre = self.api("POST", "/api/extraction/preflight",
                           {"projectId": self.project_id, "documentIds": [doc], "mode": "live"})
            self.assertFalse(pre["canStart"])
            self.assertIn("LLM_NOT_CONFIGURED", {b["code"] for b in pre["blockers"]})
            self.api("POST", "/api/extraction/start",
                     {"projectId": self.project_id, "documentIds": [doc],
                      "mode": "live", "confirmedLive": True},
                     status=409, code="PREFLIGHT_BLOCKED")

    def test_cancel_blocks_unstarted_documents(self):
        fake = self.use_fake_module(FakeExtractionModule())
        gate = Event()
        fake.block = gate
        doc_a, doc_b = self.add_document(filename="a.pdf"), self.add_document(text=PAPER_TEXT + " B", filename="b.pdf")
        job = self.start_job([doc_a, doc_b])
        self.assertTrue(wait_until(lambda: self.job(job["jobId"])["status"] == "running"))
        cancelled = self.api("POST", f"/api/extraction/jobs/{job['jobId']}/cancel",
                             {"projectId": self.project_id})
        self.assertTrue(cancelled["cancelRequested"])
        gate.set()
        detail = self.wait_job(job["jobId"])
        self.assertEqual(detail["status"], "cancelled")
        self.assertEqual({d["status"] for d in detail["documents"]}, {"cancelled"})
        self.assertEqual(self.results()["fields"], [])

    def test_retry_only_failed_documents(self):
        fake = self.use_fake_module(FakeExtractionModule())
        doc_a = self.add_document(filename="a.pdf")
        doc_b = self.add_document(text=PAPER_TEXT + " B", filename="b.pdf")
        fake.fail_docs = {doc_a}
        job = self.start_job([doc_a, doc_b])
        detail = self.wait_job(job["jobId"])
        self.assertEqual(detail["status"], "partial")
        self.assertEqual(detail["failedDocs"], 1)
        fake.fail_docs = set()
        retried = self.api("POST", f"/api/extraction/jobs/{job['jobId']}/retry-failed",
                           {"projectId": self.project_id}, status=202)
        self.assertEqual(retried["retriedDocuments"], [doc_a])
        detail = self.wait_job(job["jobId"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(fake.calls.count(doc_b), 1)
        self.assertEqual(fake.calls.count(doc_a), 2)
        # Alias route /retry behaves identically; nothing failed now.
        self.api("POST", f"/api/extraction/jobs/{job['jobId']}/retry",
                 {"projectId": self.project_id}, status=409, code="NO_FAILED_DOCUMENTS")

    def test_review_actions_and_audit_trail(self):
        self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        job = self.start_job([doc])
        self.wait_job(job["jobId"])
        field = next(f for f in self.results()["fields"] if f["fieldKey"] == "algorithm")
        fid = field["fieldId"]
        self.assertEqual(self.review(fid, "accept")["reviewStatus"], "accepted")
        modified = self.review(fid, "modify", value="SVM", unit="")
        self.assertEqual(modified["reviewStatus"], "modified")
        self.assertEqual(modified["rawValue"], "SVM")
        self.assertEqual(self.review(fid, "reject")["reviewStatus"], "rejected")
        self.assertEqual(self.review(fid, "conflict")["reviewStatus"], "conflicted")
        self.assertEqual(self.review(fid, "dispute")["reviewStatus"], "conflicted")
        reset = self.review(fid, "reset")
        self.assertEqual(reset["reviewStatus"], "pending")
        self.assertEqual(reset["rawValue"], "CNN")
        self.assertIsNone(reset["manualValue"])
        self.review(fid, "edit", value="MLP", unit="")
        reviews = self.store.list_reviews(self.project_id, fid)
        self.assertEqual([r["action"] for r in reviews],
                         ["accept", "modify", "reject", "conflict", "dispute", "reset", "edit"])
        self.assertEqual(reviews[1]["manualValue"], "SVM")
        self.assertEqual(reviews[0]["previousStatus"], "pending")
        self.assertEqual(reviews[0]["newStatus"], "accepted")
        self.assertTrue(all(is_hex_id(r["reviewId"]) for r in reviews))
        self.api("POST", f"/api/extraction/fields/{fid}/review",
                 {"projectId": self.project_id, "action": "modify"},
                 status=400, code="MANUAL_VALUE_REQUIRED")
        self.api("POST", f"/api/extraction/fields/{fid}/review",
                 {"projectId": self.project_id, "action": "bogus"},
                 status=400, code="INVALID_REVIEW_ACTION")

    def test_import_to_manual_defaults_pending_and_dedupes(self):
        self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        job = self.start_job([doc])
        self.wait_job(job["jobId"])
        fields = self.results()["fields"]
        ids = [f["fieldId"] for f in fields[:2]]
        imported = self.api("POST", "/api/extraction/import-to-manual",
                            {"projectId": self.project_id, "fieldIds": ids, "jobId": job["jobId"]})
        self.assertEqual(imported["imported"], 2)
        project = self.api("GET", f"/api/projects/{self.project_id}")
        rows = project["extractions"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["verified"], "待复核")
            self.assertTrue(all(isinstance(v, str) for v in row.values()))
            self.assertTrue(is_hex_id(row["id"]))
        again = self.api("POST", "/api/extraction/import-to-manual",
                         {"projectId": self.project_id, "fieldIds": ids})
        self.assertEqual(again["imported"], 0)
        self.assertEqual(again["skipped"], 2)
        project = self.api("GET", f"/api/projects/{self.project_id}")
        self.assertEqual(len(project["extractions"]), 2)
        # Model output must never set verified itself.
        self.assertNotIn("已复核", {row["verified"] for row in rows})

    def test_project_isolation(self):
        self.use_fake_module(FakeExtractionModule())
        doc = self.add_document()
        job = self.start_job([doc])
        self.wait_job(job["jobId"])
        field = self.results()["fields"][0]
        other = self.api("POST", "/api/projects", {"title": "另一项目"}, status=201)
        other_id = other["id"]
        self.api("GET", f"/api/extraction/jobs/{job['jobId']}?projectId={other_id}",
                 status=404, code="JOB_NOT_FOUND")
        self.api("GET", f"/api/extraction/results?projectId={other_id}&jobId={job['jobId']}",
                 status=404, code="JOB_NOT_FOUND")
        self.review(field["fieldId"], "accept", project_id=other_id,
                    status=404, code="FIELD_NOT_FOUND")
        self.api("POST", "/api/extraction/import-to-manual",
                 {"projectId": other_id, "fieldIds": [field["fieldId"]]},
                 status=404, code="FIELD_NOT_FOUND")
        self.api("POST", f"/api/extraction/jobs/{job['jobId']}/cancel",
                 {"projectId": other_id}, status=404, code="JOB_NOT_FOUND")
        # A document from another project cannot be attached to this project's job.
        foreign_doc = self.add_document(project_id=other_id, text=PAPER_TEXT + " X")
        self.api("POST", "/api/extraction/start",
                 {"projectId": self.project_id, "documentIds": [foreign_doc], "mode": "rule"},
                 status=409, code="PROJECT_MISMATCH")
        self.assertEqual(self.api("GET", f"/api/extraction/results?projectId={other_id}")["fields"], [])


class CallbackAuthTests(P3TestCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"RESEARCHFLOW_WEBHOOK_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)
        self.fake = self.use_fake_module(FakeExtractionModule())

    def test_process_callback_requires_valid_token(self):
        doc = self.add_document()
        job = self.fake_job([doc])
        self.process_callback(job["jobId"], doc, token=None, status=401)
        self.process_callback(job["jobId"], doc, token="wrong-token", status=401)
        result = self.process_callback(job["jobId"], doc)
        self.assertEqual(result["documentId"], doc)
        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["verificationStatus"], "pending")
        self.assertIn("warningsCount", result)
        detail = self.job(job["jobId"])
        self.assertEqual(detail["processedDocs"], 1)
        self.assertEqual(detail["status"], "completed")

    def test_process_callback_token_missing_in_env_rejected(self):
        doc = self.add_document()
        job = self.fake_job([doc])
        with patch.dict(os.environ, {"RESEARCHFLOW_WEBHOOK_TOKEN": ""}):
            self.process_callback(job["jobId"], doc, status=401)

    def test_process_callback_project_isolation(self):
        doc = self.add_document()
        job = self.fake_job([doc])
        other = self.api("POST", "/api/projects", {"title": "另一项目"}, status=201)
        self.process_callback(job["jobId"], doc, project_id=other["id"], status=404)

    def test_execute_callback_runs_comparison(self):
        docs = [self.add_document(), self.add_document(text=PAPER_TEXT + " Second paper.", filename="b.pdf")]
        job = self.fake_job(docs)
        for doc in docs:
            self.process_callback(job["jobId"], doc)
        run = self.store.create_comparison_run(self.project_id, document_ids=docs)
        headers = {"X-ResearchFlow-Token": TOKEN}
        self.api("POST", f"/api/comparison/{run['runId']}/execute",
                 {"projectId": self.project_id, "documentIds": docs}, status=401)
        result = self.api("POST", f"/api/comparison/{run['runId']}/execute",
                          {"projectId": self.project_id, "documentIds": docs}, headers=headers)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(set(result["comparabilityCounts"]),
                         {"comparable", "partially_comparable", "not_comparable", "insufficient_information"})
        self.assertEqual(set(result["matrixCounts"]), {"methods", "performance", "deployment", "evidence"})
        detail = self.api("GET", f"/api/comparison/{run['runId']}?projectId={self.project_id}")
        self.assertEqual(detail["status"], "completed")


class ComparisonApiTests(P3TestCase):
    def extracted_docs(self, count=2):
        fake = self.use_fake_module(FakeExtractionModule())
        docs = []
        for index in range(count):
            doc = self.add_document(text=PAPER_TEXT + f" Variant {index}.", filename=f"p{index}.pdf")
            fake.algorithm = ["CNN", "SVM", "LSTM"][index % 3]
            docs.append(doc)
        job = self.start_job(docs)
        self.wait_job(job["jobId"])
        return docs

    def test_local_comparison_run_and_detail_shape(self):
        docs = self.extracted_docs(2)
        run = self.api("POST", "/api/comparison/run",
                       {"projectId": self.project_id, "requestId": "ui-" + uuid4().hex,
                        "documentIds": docs, "useWorkflow": False}, status=202)
        self.assertTrue(is_hex_id(run["runId"]))
        ok = wait_until(lambda: self.api(
            "GET", f"/api/comparison/{run['runId']}?projectId={self.project_id}")["status"] == "completed")
        self.assertTrue(ok)
        detail = self.api("GET", f"/api/comparison/{run['runId']}?projectId={self.project_id}")
        self.assertEqual(set(detail["matrices"]), {"methods", "performance", "deployment", "evidence"})
        self.assertEqual(len(detail["papers"]), 2)
        self.assertTrue(detail["metrics"])
        self.assertTrue(detail["results"])
        for metric in detail["metrics"]:
            self.assertIn(metric["tab"], ("methods", "performance", "deployment", "evidence"))
        for cell in detail["results"]:
            self.assertIn("metricKey", cell)
            self.assertIn(cell["documentId"], docs)
        # Frontend eaDistribution needs arrays of {name, count}.
        self.assertIsInstance(detail["distributions"]["methods"], list)
        for entry in detail["distributions"]["methods"]:
            self.assertIn("name", entry)
            self.assertIn("count", entry)
        self.assertIn("researchGaps", detail)
        self.assertIn("limitations", detail)
        self.assertIn("observations", detail)
        self.assertIn("hypotheses", detail)
        self.assertIn("reviewStatusSummary", detail)
        self.assertEqual(detail["reviewStatusSummary"]["pendingReviewCount"],
                         len(self.results()["fields"]))
        self.assertIn("rankingAllowed", detail)
        self.assertEqual(set(detail["comparabilityCounts"]),
                         {"comparable", "partially_comparable", "not_comparable", "insufficient_information"})
        # Non-comparable / insufficient records must block ranking.
        counts = detail["comparabilityCounts"]
        if counts.get("not_comparable") or counts.get("insufficient_information"):
            self.assertFalse(detail["rankingAllowed"])
            self.assertTrue(detail["rankingWarning"])
        runs = self.api("GET", f"/api/comparison?projectId={self.project_id}")["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["runId"], run["runId"])
        # Isolation.
        other = self.api("POST", "/api/projects", {"title": "另一项目"}, status=201)
        self.api("GET", f"/api/comparison/{run['runId']}?projectId={other['id']}",
                 status=404, code="COMPARISON_NOT_FOUND")

    def test_comparison_without_extraction_fails_honestly(self):
        doc = self.add_document()
        run = self.api("POST", "/api/comparison/run",
                       {"projectId": self.project_id, "documentIds": [doc]}, status=202)
        ok = wait_until(lambda: self.api(
            "GET", f"/api/comparison/{run['runId']}?projectId={self.project_id}")["status"] == "failed")
        self.assertTrue(ok)
        detail = self.api("GET", f"/api/comparison/{run['runId']}?projectId={self.project_id}")
        self.assertEqual(detail["errorCode"], "NO_EXTRACTION_DATA")

    def test_comparison_request_id_reuse(self):
        docs = self.extracted_docs(1)
        rid = "ui-" + uuid4().hex
        run1 = self.api("POST", "/api/comparison/run",
                        {"projectId": self.project_id, "requestId": rid, "documentIds": docs},
                        status=202)
        run2 = self.api("POST", "/api/comparison/run",
                        {"projectId": self.project_id, "requestId": rid, "documentIds": docs},
                        status=200)
        self.assertEqual(run2["runId"], run1["runId"])
        self.assertTrue(run2["reused"])


class ExportTests(P3TestCase):
    def setUp(self):
        super().setUp()
        self.fake = self.use_fake_module(FakeExtractionModule())
        self.docs = [self.add_document(), self.add_document(text=PAPER_TEXT + " B", filename="b.pdf")]
        job = self.start_job(self.docs)
        self.wait_job(job["jobId"])
        self.job_id = job["jobId"]
        run = self.api("POST", "/api/comparison/run",
                       {"projectId": self.project_id, "documentIds": self.docs}, status=202)
        self.run_id = run["runId"]
        ok = wait_until(lambda: self.api(
            "GET", f"/api/comparison/{self.run_id}?projectId={self.project_id}")["status"] == "completed")
        self.assertTrue(ok)

    def export(self, body, *, status=200):
        return request_full(self.server, "POST", "/api/extraction/export", body)

    def test_extraction_export_formats(self):
        status, headers, body = self.export({"projectId": self.project_id, "scope": "extraction",
                                             "format": "xlsx", "jobId": self.job_id})
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"PK"))
        self.assertIn("spreadsheetml", headers["Content-Type"])
        self.assertIn("attachment", headers["Content-Disposition"])
        status, headers, body = self.export({"projectId": self.project_id, "scope": "extraction", "format": "csv"})
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        self.assertIn("text/csv", headers["Content-Type"])
        status, headers, body = self.export({"projectId": self.project_id, "scope": "extraction", "format": "markdown"})
        self.assertEqual(status, 200)
        self.assertIn("text/markdown", headers["Content-Type"])
        self.assertIn("|".encode(), body)
        # Selected field subset export.
        field_id = self.results()["fields"][0]["fieldId"]
        status, _, body = self.export({"projectId": self.project_id, "scope": "extraction",
                                       "format": "csv", "fieldIds": [field_id]})
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))

    def test_comparison_export_formats(self):
        status, headers, body = self.export({"projectId": self.project_id, "scope": "comparison",
                                             "format": "xlsx", "runId": self.run_id})
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"PK"))
        self.assertIn("attachment", headers["Content-Disposition"])
        status, _, body = self.export({"projectId": self.project_id, "scope": "comparison",
                                       "format": "csv", "runId": self.run_id, "tab": "methods"})
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        status, _, body = self.export({"projectId": self.project_id, "scope": "comparison",
                                       "format": "markdown", "runId": self.run_id})
        self.assertEqual(status, 200)
        self.assertIn("#".encode(), body)
        self.api("POST", "/api/extraction/export",
                 {"projectId": self.project_id, "scope": "comparison", "format": "csv",
                  "runId": self.run_id, "tab": "bogus"}, status=400, code="INVALID_EXPORT_TAB")
        self.api("POST", "/api/extraction/export",
                 {"projectId": self.project_id, "scope": "bogus"}, status=400, code="INVALID_EXPORT_SCOPE")
        self.api("POST", "/api/extraction/export",
                 {"projectId": self.project_id, "format": "pdf"}, status=400, code="INVALID_EXPORT_FORMAT")


class WorkflowModeTests(P3TestCase):
    def setUp(self):
        super().setUp()
        self.fake = self.use_fake_module(FakeExtractionModule())
        self.n8n = ThreadingHTTPServer(("127.0.0.1", 0), FakeN8nHandler)
        self.n8n.received = []
        self.n8n.webhook_replies = []
        thread = Thread(target=self.n8n.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(self.n8n.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.n8n.shutdown)
        self.base_url = f"http://127.0.0.1:{self.n8n.server_port}"
        self.server.orchestrator = FakeOrchestrator(self.base_url)
        env = patch.dict(os.environ, {
            "RESEARCHFLOW_WEBHOOK_TOKEN": TOKEN,
            "RESEARCHFLOW_EXTRACTION_WEBHOOK_URL": f"{self.base_url}/webhook/researchflow-extraction",
            "RESEARCHFLOW_COMPARISON_WEBHOOK_URL": f"{self.base_url}/webhook/researchflow-comparison",
        })
        env.start()
        self.addCleanup(env.stop)

    def test_workflow_extraction_end_to_end_with_callbacks(self):
        docs = [self.add_document(), self.add_document(text=PAPER_TEXT + " B", filename="b.pdf")]
        job = self.start_job(docs, use_workflow=True)
        self.assertEqual(job["n8nStatus"], "triggering")
        self.assertTrue(wait_until(lambda: any(
            path == "/webhook/researchflow-extraction" for _, path, _, _ in self.n8n.received)))
        method, path, headers, payload = next(
            item for item in self.n8n.received if item[1] == "/webhook/researchflow-extraction")
        self.assertEqual({k.lower(): v for k, v in headers.items()}.get("x-researchflow-token"), TOKEN)
        self.assertEqual(payload["jobId"], job["jobId"])
        self.assertEqual(payload["projectId"], self.project_id)
        self.assertEqual(payload["documentIds"], docs)
        self.assertEqual(payload["workbenchUrl"], f"http://127.0.0.1:{self.server.server_port}")
        # ID-only payload: no PDF text or field content ever leaves for n8n.
        self.assertEqual(set(payload), {"jobId", "projectId", "documentIds", "workbenchUrl"})
        # n8n drives per-document callbacks; job stays queued until then.
        self.assertEqual(self.job(job["jobId"])["status"], "queued")
        self.assertEqual(self.fake.calls, [])
        for doc in docs:
            self.process_callback(job["jobId"], doc)
        detail = self.job(job["jobId"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(detail["processedDocs"], 2)

    def test_workflow_comparison_trigger_and_execute(self):
        docs = [self.add_document()]
        job = self.fake_job(docs)
        for doc in docs:
            self.process_callback(job["jobId"], doc)
        run = self.api("POST", "/api/comparison/run",
                       {"projectId": self.project_id, "documentIds": docs, "useWorkflow": True},
                       status=202)
        self.assertTrue(wait_until(lambda: any(
            path == "/webhook/researchflow-comparison" for _, path, _, _ in self.n8n.received)))
        _, _, headers, payload = next(
            item for item in self.n8n.received if item[1] == "/webhook/researchflow-comparison")
        self.assertEqual({k.lower(): v for k, v in headers.items()}.get("x-researchflow-token"), TOKEN)
        self.assertEqual(payload["comparisonId"], run["runId"])
        self.assertEqual(payload["documentIds"], docs)
        result = self.api("POST", f"/api/comparison/{run['runId']}/execute",
                          {"projectId": self.project_id, "documentIds": docs},
                          headers={"X-ResearchFlow-Token": TOKEN})
        self.assertTrue(result["ok"])

    def test_workflow_webhook_404_marks_job_failed_not_faked(self):
        self.n8n.webhook_replies.append((404, b'{"message": "not registered"}'))
        doc = self.add_document()
        job = self.start_job([doc], use_workflow=True)
        detail = self.wait_job(job["jobId"], statuses=("failed",))
        self.assertEqual(detail["status"], "failed")
        self.assertEqual(detail["workflowErrorCode"], "N8N_UNREACHABLE")
        self.assertIn("05-paper-extraction.json", detail["workflowError"])
        self.assertEqual(self.fake.calls, [])  # never silently fell back to local
        self.assertEqual(self.results()["fields"], [])

    def test_workflow_unreachable_fails_loudly(self):
        self.server.orchestrator = FakeOrchestrator(self.base_url, reachable=False)
        doc = self.add_document()
        pre = self.api("POST", "/api/extraction/preflight",
                       {"projectId": self.project_id, "documentIds": [doc], "useWorkflow": True})
        self.assertFalse(pre["canStart"])
        self.assertIn("N8N_UNREACHABLE", {b["code"] for b in pre["blockers"]})
        self.api("POST", "/api/extraction/start",
                 {"projectId": self.project_id, "documentIds": [doc], "useWorkflow": True},
                 status=409, code="PREFLIGHT_BLOCKED")
        self.api("POST", "/api/comparison/run",
                 {"projectId": self.project_id, "documentIds": [doc], "useWorkflow": True},
                 status=503, code="N8N_UNREACHABLE")
        self.assertEqual(self.api("GET", f"/api/extraction/jobs?projectId={self.project_id}")["jobs"], [])
        self.assertEqual(self.api("GET", f"/api/comparison?projectId={self.project_id}")["runs"], [])

    def test_workflow_token_missing_blocks_start(self):
        with patch.dict(os.environ, {"RESEARCHFLOW_WEBHOOK_TOKEN": ""}):
            doc = self.add_document()
            self.api("POST", "/api/extraction/start",
                     {"projectId": self.project_id, "documentIds": [doc], "useWorkflow": True},
                     status=409, code="PREFLIGHT_BLOCKED")

    def test_webhook_url_fallback_derives_from_orchestrator(self):
        with patch.dict(os.environ, {"RESEARCHFLOW_EXTRACTION_WEBHOOK_URL": "",
                                     "RESEARCHFLOW_COMPARISON_WEBHOOK_URL": ""}):
            self.assertEqual(self.server._p3_webhook_url("extraction"),
                             f"{self.base_url}/webhook/researchflow-extraction")
            self.assertEqual(self.server._p3_webhook_url("comparison"),
                             f"{self.base_url}/webhook/researchflow-comparison")


class LauncherP3Tests(unittest.TestCase):
    def test_workbench_env_passes_p3_webhook_urls(self):
        import start_researchflow as launcher
        env = launcher.build_workbench_env(5699, "tok-1", base_env={})
        self.assertEqual(env["RESEARCHFLOW_EXTRACTION_WEBHOOK_URL"],
                         "http://127.0.0.1:5699/webhook/researchflow-extraction")
        self.assertEqual(env["RESEARCHFLOW_COMPARISON_WEBHOOK_URL"],
                         "http://127.0.0.1:5699/webhook/researchflow-comparison")
        self.assertEqual(env["RESEARCHFLOW_WEBHOOK_TOKEN"], "tok-1")
        self.assertEqual(env["RESEARCHFLOW_INDEX_WEBHOOK_URL"],
                         "http://127.0.0.1:5699/webhook/researchflow-index")

    def test_n8n_env_gets_backend_url_and_shared_token(self):
        import start_researchflow as launcher
        with TemporaryDirectory() as tmp:
            env = launcher.build_n8n_env(tmp, 5678, "tok-1", base_env={}, wb_port=8899)
            self.assertEqual(env["RESEARCHFLOW_BACKEND_URL"], "http://127.0.0.1:8899")
            self.assertEqual(env["RESEARCHFLOW_WEBHOOK_TOKEN"], "tok-1")
            self.assertEqual(env["N8N_BLOCK_ENV_ACCESS_IN_NODE"], "false")
            default = launcher.build_n8n_env(tmp, 5678, "tok-1", base_env={})
            self.assertEqual(default["RESEARCHFLOW_BACKEND_URL"], "http://127.0.0.1:8765")
            wb_env = launcher.build_workbench_env(5678, "tok-1", base_env={})
            self.assertEqual(wb_env["RESEARCHFLOW_WEBHOOK_TOKEN"], env["RESEARCHFLOW_WEBHOOK_TOKEN"])

    def test_import_and_activate_05_06_with_injected_runner(self):
        import start_researchflow as launcher
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            stdout = "rfP3ExtractWf005\nrfP3CompareWf006\n" if "list:workflow" in cmd[1] else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

        with TemporaryDirectory() as tmp:
            for name, workflow_id in (("05-paper-extraction.json", "rfP3ExtractWf005"),
                                      ("06-paper-comparison.json", "rfP3CompareWf006")):
                path = ROOT / "workflows" / name
                self.assertTrue(path.is_file(), path)
                got = launcher.import_and_activate_workflow(
                    Path("n8n"), path, Path(tmp),
                    {"RESEARCHFLOW_WEBHOOK_TOKEN": "tok-1"}, runner=runner)
                self.assertEqual(got, workflow_id)
                self.assertTrue(any(c[1] == "publish:workflow" and c[2] == f"--id={workflow_id}"
                                    for c in calls), calls)

    def test_main_registers_p3_workflows(self):
        source = (ROOT / "start_researchflow.py").read_text(encoding="utf-8")
        self.assertIn('workflows/05-paper-extraction.json', source)
        self.assertIn('workflows/06-paper-comparison.json', source)
        self.assertIn("结构化提取", source)
        self.assertIn("对比分析", source)


if __name__ == "__main__":
    unittest.main()