"""P4 end-to-end integration tests.

All tests run in isolated temporary directories with ephemeral loopback ports,
a synthetic Zotero local API v3 HTTP server and injected offline OA transports.
No real Zotero data/storage, no external network, no paid LLM, and no real
ports 8765/5678/23119 are ever contacted.
"""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import pymupdf

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_oa_downloader import (  # noqa: E402
    PUBLIC_IP, MockTransport, make_resolver, pdf_resp, resp,
)
from tests.test_zotero_client import (  # noqa: E402
    MockZoteroHandler, RAW_KEY, SERVER_ID, make_state, seed_item,
)
from workbench.server import Handler, WorkbenchServer  # noqa: E402
from workbench.services.oa_downloader import (  # noqa: E402
    OADownloader, validate_public_https_url,
)
from workbench.services.tasks import ApiError  # noqa: E402
from workbench.services.zotero_client import ZoteroLocalClient  # noqa: E402


TARGET_TITLE = "Neural Temperature Compensation for Pressure Sensors"
TARGET_DOI = "10.1234/p4.main"
CONFLICT_TITLE = "Shared Title Conflict Calibration Study"
MISSING_TITLE = "Missing Local Attachment Study"
EXTERNAL_TITLE = "Linked External File Study"
MAIN_PHRASE = "P4TRACE-ZEBRA-9917"

DIRECT_URL = "https://oa.example/paper.pdf"
URL_OK = "https://oa.example/ok.pdf"
URL_HTML = "https://oa.example/login.html"
URL_WRONG = "https://oa.example/wrong.pdf"
URL_RATE = "https://oa.example/rate-limited.pdf"

HTML_LOGIN = (
    b"<!DOCTYPE html><html><head><title>Sign in</title></head>"
    b"<body>Please login to access this article. captcha required. subscribe now.</body></html>"
)
TOKEN = "synthetic-p4-callback-token-4477"


def make_pdf(pages):
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        rc = page.insert_textbox(pymupdf.Rect(36, 36, 560, 805), text, fontsize=10)
        if rc < 0:
            raise AssertionError("synthetic text does not fit the page")
    data = doc.tobytes()
    doc.close()
    return data


def build_main_pdf():
    return make_pdf([
        (
            f"{TARGET_TITLE}\n"
            "Synthetic multi-page fixture for ResearchFlow P4 integration.\n"
            "Authors: Alice Smith, Bob Jones\n"
            "Journal of Synthetic Instrumentation, 2024\n"
            f"DOI: {TARGET_DOI}\n"
            "Abstract\n"
            "This paper evaluates a neural temperature compensation method for pressure sensors.\n"
            "The calibrated device was tested from 0 to 100 kPa.\n"
        ),
        (
            "Results\n"
            f"The calibrated sensor drift trace {MAIN_PHRASE} was observed at 25 C.\n"
            "The MAE improved from 0.42 kPa to 0.18 kPa after compensation.\n"
            "Independent validation confirms stable output over repeated thermal cycles.\n"
        ),
        (
            "Conclusions\n"
            "Neural compensation reduces thermal drift in piezoresistive pressure sensors.\n"
            "Limitations and future work are discussed in the final section.\n"
        ),
    ])


def build_si_pdf():
    return make_pdf([
        "Supplementary Information\n"
        "Table S1. Additional calibration measurements.\n"
        "This supplementary file must never be treated as the main manuscript.\n",
        "Supplementary Methods\n"
        "Extra details that are not part of the main text PDF.\n",
    ])


def build_wrong_pdf():
    return make_pdf([
        "An entirely unrelated study of quantum chromodynamics lattice simulations.\n"
        "Lattice hadron spectra were computed with synthetic gauge fields.\n"
        "DOI: 10.9999/unrelated\n"
        "The results concern hadron masses and gluon flux tubes only.\n",
        "Unrelated appendix on lattice spacing extrapolation.\n",
    ])


def build_second_pdf():
    return make_pdf([
        "Second synthetic full text document.\n"
        "This PDF belongs to a retried batch item.\n"
        "It describes a separate deterministic calibration experiment.\n",
    ])


def free_closed_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_until(predicate, timeout=8.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class KeywordOnlyEmbedder:
    """Deterministic local embedder stand-in that forces keyword mode."""

    model_name = "keyword-only-test"
    available = False
    fallback_reason = "测试替身：本地向量模型不可用，已降级为离线关键词检索。"

    def embed_texts(self, texts):  # pragma: no cover - must never be invoked
        raise AssertionError("keyword-only embedder must not be called")


def scripted_ok(pdf_bytes, source="direct_url", filename="downloaded.pdf"):
    return {
        "ok": True, "status": "downloaded", "source": source,
        "pdfBytes": pdf_bytes, "filename": filename,
        "errorCode": None, "error": None, "manualUrl": None,
    }


def scripted_fail(code="OA_RATE_LIMITED", message="simulated failure"):
    return {
        "ok": False, "status": "failed", "errorCode": code,
        "error": message, "pdfBytes": None, "manualUrl": None,
    }


class ScriptedDownloader:
    """Injectable fake OA downloader with call tracking and optional blocking."""

    def __init__(self, script):
        self.script = {key: list(value) if isinstance(value, list) else [value]
                       for key, value in script.items()}
        self.calls = []
        self.block_row = None
        self.started = Event()
        self.release = Event()
        self.release.set()

    def fetch_fulltext(self, row, cancel_event=None):
        row_id = row.get("id")
        self.calls.append(row_id)
        if row_id == self.block_row:
            self.started.set()
            self.release.wait(5.0)
        queue = self.script.get(row_id) or [scripted_fail("OA_NO_SOURCE", "no scripted result")]
        if len(queue) > 1:
            result = queue.pop(0)
        else:
            result = queue[0]
        if callable(result):
            result = result(row)
        return dict(result)


class P4IntegrationBase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        tmp = TemporaryDirectory(prefix="rf-p4-it-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data_dir = self.root / "data"
        self.storage = self.root / "zotero_storage"
        self.storage.mkdir(parents=True)
        self.allowed_linked = self.root / "linked_allowed"
        self.allowed_linked.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.logs = []
        self.api_responses = []

        log_patcher = patch.object(
            Handler, "log_message",
            lambda *args, **kwargs: self.logs.append(" ".join(str(arg) for arg in args)),
        )
        log_patcher.start()
        self.addCleanup(log_patcher.stop)

        env_patcher = patch.dict(os.environ, {
            "RESEARCHFLOW_WEBHOOK_TOKEN": "",
            "RESEARCHFLOW_FULLTEXT_WEBHOOK_URL": "",
            "RESEARCHFLOW_UNPAYWALL_EMAIL": "",
            "UNPAYWALL_EMAIL": "",
            "RESEARCH_UNPAYWALL_EMAIL": "",
            "RESEARCHFLOW_ALLOW_MODEL_DOWNLOAD": "0",
        })
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        self.mock = ThreadingHTTPServer(("127.0.0.1", 0), MockZoteroHandler)
        self.mock.state = make_state()
        self.mock.requests = []
        self.mock_thread = Thread(
            target=self.mock.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.mock_thread.start()
        self.addCleanup(self._stop_mock)

        self.server = None
        self.thread = None
        self.start_workbench()
        self.addCleanup(self._stop_workbench_cleanup)

    # ------------------------------------------------------------ servers
    def _stop_mock(self):
        try:
            self.mock.shutdown()
        except Exception:
            pass
        try:
            self.mock.server_close()
        except Exception:
            pass
        try:
            self.mock_thread.join(timeout=5)
        except Exception:
            pass

    def _stop_workbench_cleanup(self):
        self.stop_workbench()

    def start_workbench(self):
        self.server = WorkbenchServer(0, self.data_dir)
        self.thread = Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        self.server.retrieval.embedder = KeywordOnlyEmbedder()
        self.inject_zotero(self.new_zotero_client())

    def stop_workbench(self):
        server, thread = self.server, self.thread
        self.server = None
        self.thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None:
            try:
                thread.join(timeout=5)
            except Exception:
                pass

    # -------------------------------------------------------------- HTTP
    def http(self, method, path, data=None, headers=None, raw_body=None, timeout=10):
        if raw_body is not None:
            body = raw_body
            request_headers = dict(headers or {})
        elif data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            request_headers = {"Content-Type": "application/json", **(headers or {})}
        else:
            body = None
            request_headers = dict(headers or {})
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=timeout)) as client:
            client.request(method, path, body, request_headers)
            with client.getresponse() as result:
                raw = result.read()
                status = result.status
                response_headers = {k.lower(): v for k, v in result.headers.items()}
        parsed = None
        if response_headers.get("content-type", "").startswith("application/json"):
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = None
        return status, response_headers, raw, parsed

    def api(self, method, path, data=None, *, expect=200, code=None, headers=None,
            raw_body=None):
        status, _, raw, body = self.http(method, path, data=data, headers=headers,
                                         raw_body=raw_body)
        text = raw.decode("utf-8", "replace")
        self.api_responses.append(text)
        self.assertEqual(status, expect, f"{method} {path} -> HTTP {status}: {text}")
        if code is not None:
            self.assertIsInstance(body, dict, text)
            self.assertEqual(body.get("code"), code, text)
        return body

    # ---------------------------------------------------------- fixtures
    def new_zotero_client(self, **kwargs):
        params = {
            "timeout": 5.0,
            "allowed_storage_roots": [self.storage],
            "allowed_linked_dirs": [],
        }
        params.update(kwargs)
        return ZoteroLocalClient(
            f"http://127.0.0.1:{self.mock.server_address[1]}/api/", **params
        )

    def inject_zotero(self, client):
        self.server.zotero_client = client
        self.server.fulltext_jobs.zotero_client = client

    def inject_oa(self, downloader):
        self.server.oa_downloader = downloader
        self.server.fulltext_jobs.oa_downloader = downloader

    def make_row(self, row_id, report_id, title, doi="", **extra):
        row = {
            "id": row_id,
            "reportId": report_id,
            "title": title,
            "year": "2024",
            "doi": doi,
            "identifier": doi,
            "authors": "Alice Smith; Bob Jones",
            "abstractText": "Synthetic abstract for P4 integration testing.",
            "abstractDecision": "待定",
            "fullDecision": "待定",
            "notes": "",
        }
        for key, value in extra.items():
            row[key] = str(value)
        return row

    def create_project(self, title, rows):
        return self.api(
            "POST", "/api/projects",
            {"title": title, "plan": {"question": "P4 合成", "include": "", "exclude": ""},
             "screening": rows},
            expect=201,
        )

    def seed_collection(self, key="COLAAAAA", name="ResearchFlow"):
        collection = {
            "key": key, "version": 1,
            "data": {"name": name, "parentCollection": False},
        }
        self.mock.state["collections"].append(collection)
        self.mock.state["members"].setdefault(key, [])
        return collection

    def seed_zotero_item(self, key, title, doi="", *, collection_key=None, date="2024-01-01",
                         version=1):
        item = seed_item(
            self.mock.state, key, title=title, doi=doi, date=date, version=version,
        )
        if collection_key:
            self.mock.state["members"].setdefault(collection_key, []).append(key)
        return item

    def seed_attachment(self, parent_key, key, *, filename, title=None,
                        link_mode="imported_file", content_type="application/pdf", path=None):
        attachment = seed_item(
            self.mock.state, key, item_type="attachment", title=title or filename,
            parent=parent_key, link_mode=link_mode, content_type=content_type,
            filename=filename,
        )
        if path is not None:
            self.mock.state["file_urls"][key] = Path(path).as_uri()
        return attachment

    def bind(self, project_id, collection_key="COLAAAAA", collection_name="ResearchFlow",
             **extra):
        body = {
            "projectId": project_id,
            "collectionKey": collection_key,
            "collectionName": collection_name,
            "libraryType": "user",
            "libraryId": "0",
            "serverId": self.mock.state["server_id"],
            **extra,
        }
        return self.api("POST", "/api/zotero/bind", body)

    def start_job(self, project_id, row_ids, *, expect=202, **options):
        body = {
            "projectId": project_id,
            "rowIds": row_ids,
            "mode": "local",
            "runAsync": False,
            **options,
        }
        return self.api("POST", "/api/fulltext/jobs/start", body, expect=expect)

    def upload_doc_api(self, project_id, filename, content, row_id, report_id):
        query = urlencode({"filename": filename, "screeningRowId": row_id,
                           "reportId": report_id})
        status, _, raw, body = self.http(
            "POST", f"/api/projects/{project_id}/documents?{query}",
            raw_body=content, headers={"Content-Type": "application/pdf"},
        )
        text = raw.decode("utf-8", "replace")
        self.api_responses.append(text)
        self.assertIn(status, (200, 201), f"upload failed: HTTP {status}: {text}")
        self.assertIsInstance(body, dict, text)
        return body


# ---------------------------------------------------------------------------
# P4.1 Zotero connection, collections preview, binding lifecycle
# ---------------------------------------------------------------------------
class P41ZoteroConnectionTests(P4IntegrationBase):
    def test_status_offline_and_api_disabled(self):
        project = self.create_project("P4.1 离线项目", [
            self.make_row("row-1", "REP-1", "Offline Test Paper", "10.1234/offline"),
        ])
        pid = project["id"]

        offline = ZoteroLocalClient(
            f"http://127.0.0.1:{free_closed_port()}/api/", timeout=0.5,
        )
        self.inject_zotero(offline)
        status = self.api("GET", "/api/zotero/status")
        self.assertFalse(status["ok"])
        self.assertFalse(status["online"])
        self.assertFalse(status["apiEnabled"])
        self.assertFalse(status["serviceOnline"])
        self.assertFalse(status["readAllowed"])
        self.assertEqual(status["errorCode"], "ZOTERO_OFFLINE")
        self.api("GET", "/api/zotero/collections", expect=503, code="ZOTERO_OFFLINE")
        self.api(
            "POST", "/api/zotero/bind",
            {"projectId": pid, "collectionKey": "COLAAAAA"},
            expect=503, code="ZOTERO_OFFLINE",
        )

        self.mock.state["api_enabled"] = False
        self.inject_zotero(self.new_zotero_client(timeout=1.0))
        status = self.api("GET", "/api/zotero/status")
        self.assertFalse(status["ok"])
        self.assertTrue(status["online"])
        self.assertFalse(status["apiEnabled"])
        self.assertEqual(status["errorCode"], "ZOTERO_API_DISABLED")
        self.api("GET", "/api/zotero/collections", expect=403, code="ZOTERO_API_DISABLED")

    def test_empty_multi_collections_and_paginated_preview(self):
        client = self.new_zotero_client()
        self.inject_zotero(client)
        empty = self.api("GET", "/api/zotero/collections")
        self.assertEqual(empty["collections"], [])

        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.seed_collection("COLBBBBB", "项目二")

        main_pdf = self.storage / "main_article.pdf"
        main_pdf.write_bytes(build_main_pdf())
        outside_pdf = self.outside / "linked_outside.pdf"
        outside_pdf.write_bytes(build_main_pdf())

        self.seed_zotero_item("ITEM0001", "Page One Paper", "10.1234/page1",
                              collection_key="COLAAAAA")
        self.seed_zotero_item("ITEM0002", "Page Two Paper", "10.1234/page2",
                              collection_key="COLAAAAA")
        self.seed_zotero_item("ITEM0003", "Page Three Paper", "10.1234/page3",
                              collection_key="COLAAAAA")
        self.seed_zotero_item("ITEM0004", "Page Four Paper", "10.1234/page4",
                              collection_key="COLAAAAA")
        self.seed_attachment("ITEM0001", "ATT00001", filename="main_article.pdf",
                             path=main_pdf)
        self.seed_attachment("ITEM0002", "ATT00002", filename="missing.pdf")
        self.seed_attachment("ITEM0003", "ATT00003", filename="linked.pdf",
                             link_mode="linked_file", path=outside_pdf)

        rows = [self.make_row("row-1", "REP-1", "Page One Paper", "10.1234/page1")]
        project = self.create_project("P4.1 预览项目", rows)
        pid = project["id"]
        self.bind(pid, "COLAAAAA")

        collections = self.api("GET", "/api/zotero/collections")
        names = [entry["name"] for entry in collections["collections"]]
        self.assertEqual(names, ["ResearchFlow", "项目二"])
        self.assertIsNone(collections["collections"][0]["parentCollection"])

        page1 = self.api(
            "GET",
            f"/api/zotero/items?projectId={pid}&collectionKey=COLAAAAA&start=0&limit=2",
        )
        self.assertEqual(page1["totalResults"], 4)
        self.assertEqual(page1["start"], 0)
        self.assertEqual(page1["limit"], 2)
        self.assertTrue(page1["hasMore"])
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual([item["localPdfStatus"] for item in page1["items"]],
                         ["available", "missing_local"])
        self.assertEqual(page1["items"][0]["title"], "Page One Paper")
        self.assertEqual(page1["items"][0]["DOI"], "10.1234/page1")
        self.assertEqual(page1["items"][0]["attachments"][0]["key"], "ATT00001")

        page2 = self.api(
            "GET",
            f"/api/zotero/items?projectId={pid}&collectionKey=COLAAAAA&start=2&limit=2",
        )
        self.assertEqual(page2["totalResults"], 4)
        self.assertFalse(page2["hasMore"])
        self.assertEqual([item["localPdfStatus"] for item in page2["items"]],
                         ["linked_external", "none"])

        empty_page = self.api(
            "GET",
            f"/api/zotero/items?projectId={pid}&collectionKey=COLBBBBB&start=0&limit=50",
        )
        self.assertEqual(empty_page["items"], [])
        self.assertEqual(empty_page["totalResults"], 0)
        self.assertFalse(empty_page["hasMore"])

        # Preview must not download/copy PDFs, modify the ledger or create documents.
        self.assertEqual(self.api("GET", f"/api/projects/{pid}/documents"), [])
        self.assertEqual(self.api("GET", f"/api/projects/{pid}")["screening"], rows)
        self.assertEqual(self.mock.state["members"]["COLAAAAA"],
                         ["ITEM0001", "ITEM0002", "ITEM0003", "ITEM0004"])
        self.assertTrue(main_pdf.is_file() and outside_pdf.is_file())
        self.assertEqual([r for r in self.mock.requests if r["method"] != "GET"], [])

    def test_bind_unbind_keeps_docs_mappings_and_server_change_invalidates_key(self):
        main_pdf = self.storage / "main.pdf"
        main_pdf.write_bytes(build_main_pdf())
        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.seed_zotero_item("ITEM0001", TARGET_TITLE, TARGET_DOI,
                              collection_key="COLAAAAA")
        self.seed_attachment("ITEM0001", "ATT00001", filename="main.pdf", path=main_pdf)
        row = self.make_row("row-main", "REP-MAIN", TARGET_TITLE, TARGET_DOI)
        project = self.create_project("P4.1 绑定生命周期项目", [row])
        pid = project["id"]

        result = self.bind(pid, "COLAAAAA")
        binding = result["binding"]
        self.assertEqual(binding["collectionKey"], "COLAAAAA")
        self.assertEqual(binding["serverId"], SERVER_ID)
        self.assertFalse(binding["writebackDefault"])

        # Authorize with a persistent key, then run one local reuse batch.
        self.mock.state["remember"] = True
        auth = self.api("POST", "/api/zotero/authorize", {})
        self.assertTrue(auth["authorized"], auth)
        self.assertNotIn(RAW_KEY, json.dumps(auth, ensure_ascii=False))
        client = self.server.zotero_client
        self.assertTrue(client.get_write_key_state(SERVER_ID)["authorized"])

        job = self.start_job(
            pid, ["row-main"], allowOaDownload=False, autoIndex=False,
            writebackEnabled=False,
        )
        item = job["items"][0]
        self.assertEqual(item["overallStatus"], "completed", item)
        doc_id = item["documentId"]
        self.assertTrue(doc_id)
        self.assertEqual(len(self.api("GET", f"/api/projects/{pid}/documents")), 1)
        mappings = self.server.fulltext_store.list_mappings(pid)
        self.assertEqual(len(mappings), 1)
        mapping_id = mappings[0]["mappingId"]
        self.assertEqual(mappings[0]["documentId"], doc_id)

        # Zotero-Server-ID changes -> server changed + old write key invalidated.
        self.mock.state["server_id"] = "srv-9999"
        status = self.api("GET", f"/api/zotero/status?projectId={pid}")
        self.assertFalse(status["ok"])
        self.assertTrue(status["serverChanged"])
        self.assertEqual(status["errorCode"], "ZOTERO_SERVER_CHANGED")
        self.assertNotIn(RAW_KEY, json.dumps(status, ensure_ascii=False))
        stored_binding = self.server.fulltext_store.get_binding(pid)
        self.assertEqual(stored_binding["status"], "server_changed")
        self.assertEqual(stored_binding["serverId"], SERVER_ID)
        self.api(
            "GET", f"/api/zotero/items?projectId={pid}&collectionKey=COLAAAAA",
            expect=409, code="ZOTERO_SERVER_CHANGED",
        )
        self.assertFalse(client.get_write_key_state(SERVER_ID)["authorized"])
        with self.assertRaises(ApiError) as ctx:
            client.create_or_update_item({"itemType": "journalArticle", "title": "x"})
        self.assertEqual(ctx.exception.code, "ZOTERO_WRITE_UNAUTHORIZED")

        # Unbind removes only the binding row: docs, mappings and jobs remain.
        unbound = self.api("POST", "/api/zotero/unbind", {"projectId": pid})
        self.assertTrue(unbound["ok"])
        self.assertTrue(unbound["unbound"])
        self.assertIsNone(self.server.fulltext_store.get_binding(pid))
        docs = self.api("GET", f"/api/projects/{pid}/documents")
        self.assertEqual([doc["documentId"] for doc in docs], [doc_id])
        self.assertEqual(len(self.server.fulltext_store.list_mappings(pid)), 1)
        kept_mapping = self.server.fulltext_store.get_mapping(pid, mapping_id=mapping_id)
        self.assertEqual(kept_mapping["documentId"], doc_id)
        kept_job = self.api("GET", f"/api/fulltext/jobs/{job['jobId']}?projectId={pid}")
        self.assertEqual(kept_job["status"], "completed")


# ---------------------------------------------------------------------------
# P4.2 matching ledger, local PDF reuse, idempotency, isolation, import
# ---------------------------------------------------------------------------
class P42MatchingAndLocalPdfTests(P4IntegrationBase):
    def prepare_standard(self):
        main_pdf_bytes = build_main_pdf()
        main_pdf_path = self.storage / "main_article.pdf"
        main_pdf_path.write_bytes(main_pdf_bytes)
        si_pdf_bytes = build_si_pdf()
        si_pdf_path = self.storage / "supplementary_information.pdf"
        si_pdf_path.write_bytes(si_pdf_bytes)
        outside_pdf_bytes = build_main_pdf()
        outside_pdf = self.outside / "external_linked.pdf"
        outside_pdf.write_bytes(outside_pdf_bytes)

        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.seed_zotero_item("ITEM0001", TARGET_TITLE, TARGET_DOI,
                              collection_key="COLAAAAA")
        self.seed_attachment("ITEM0001", "ATT00001", filename="main_article.pdf",
                             title="Full Text PDF", path=main_pdf_path)
        self.seed_attachment("ITEM0001", "ATT00002",
                             filename="Supplementary Information.pdf",
                             title="Supplementary Information", path=si_pdf_path)

        self.seed_zotero_item("ITEM0002", CONFLICT_TITLE, "10.1234/conflict.other",
                              collection_key="COLAAAAA")
        self.seed_zotero_item("ITEM0003", MISSING_TITLE, "10.1234/p4.missing",
                              collection_key="COLAAAAA")
        self.seed_attachment("ITEM0003", "ATT00003",
                             filename="missing_attachment.pdf")
        self.seed_zotero_item("ITEM0004", EXTERNAL_TITLE, "10.1234/p4.external",
                              collection_key="COLAAAAA")
        self.seed_attachment("ITEM0004", "ATT00004", filename="external_linked.pdf",
                             link_mode="linked_file", path=outside_pdf)

        rows = [
            self.make_row("row-main", "REP-MAIN", TARGET_TITLE, TARGET_DOI),
            self.make_row("row-conflict", "REP-CONFLICT", CONFLICT_TITLE,
                          "10.1234/conflict.row"),
            self.make_row("row-missing", "REP-MISSING", MISSING_TITLE,
                          "10.1234/p4.missing"),
            self.make_row("row-external", "REP-EXTERNAL", EXTERNAL_TITLE,
                          "10.1234/p4.external"),
            self.make_row("row-excluded", "REP-EXCLUDED", "Excluded Synthetic Study",
                          "10.1234/excluded", abstractDecision="排除"),
        ]
        project = self.create_project("P4.2 合成项目", rows)
        pid = project["id"]
        self.bind(pid, "COLAAAAA")
        return {
            "project": project, "pid": pid, "rows": rows,
            "row_ids": [row["id"] for row in rows],
            "main_pdf_path": main_pdf_path, "main_pdf_bytes": main_pdf_bytes,
            "si_pdf_path": si_pdf_path, "si_pdf_bytes": si_pdf_bytes,
            "outside_pdf": outside_pdf, "outside_pdf_bytes": outside_pdf_bytes,
        }

    def test_preview_excludes_excluded_rows_filters_si_and_flags_conflicts(self):
        ctx = self.prepare_standard()
        pid = ctx["pid"]
        prev = self.api("POST", "/api/fulltext/jobs/preview", {
            "projectId": pid,
            "rowIds": ctx["row_ids"],
            "allowOaDownload": False,
            "autoIndex": False,
            "writebackEnabled": False,
        })
        items = {item["screeningRowId"]: item for item in prev["items"]}
        self.assertEqual(len(items), 4)
        self.assertNotIn("row-excluded", items)
        self.assertEqual([entry["screeningRowId"] for entry in prev["excluded"]],
                         ["row-excluded"])
        self.assertEqual(prev["excluded"][0]["status"], "excluded")
        summary = prev["summary"]
        self.assertEqual(summary["totalSelected"], 5)
        self.assertEqual(summary["processableCount"], 4)
        self.assertEqual(summary["excludedCount"], 1)
        self.assertEqual(summary["conflictCount"], 1)
        self.assertEqual(prev["zotero"]["status"], "live")
        self.assertEqual(prev["zotero"]["itemCount"], 4)

        main = items["row-main"]
        self.assertEqual(main["status"], "matched_local")
        self.assertEqual(main["action"], "reuse_zotero_pdf")
        self.assertEqual(main["source"], "zotero_local")
        self.assertEqual(main["matchMethod"], "doi")
        self.assertEqual(main["attachmentKey"], "ATT00001")
        self.assertNotEqual(main["attachmentKey"], "ATT00002")
        self.assertEqual(main["localPdfStatus"], "available")
        self.assertTrue(main["reusableLocal"])
        self.assertFalse(main["needsManual"])

        conflict = items["row-conflict"]
        self.assertEqual(conflict["status"], "conflict")
        self.assertEqual(conflict["action"], "manual_confirm")
        self.assertTrue(conflict["needsManual"])
        self.assertIn("需人工确认", conflict.get("matchReason", ""))

        missing = items["row-missing"]
        self.assertEqual(missing["status"], "missing_fulltext")
        self.assertEqual(missing["localPdfStatus"], "missing_local")
        self.assertEqual(missing["attachmentKey"], "ATT00003")
        self.assertTrue(missing["needsManual"])
        self.assertFalse(missing["needsDownload"])
        self.assertEqual(missing["action"], "manual_required")

        external = items["row-external"]
        self.assertEqual(external["localPdfStatus"], "linked_external")
        self.assertEqual(external["attachmentKey"], "ATT00004")

        # Ledger untouched and no document copied during preview.
        self.assertEqual(self.api("GET", f"/api/projects/{pid}/documents"), [])
        self.assertEqual(self.api("GET", f"/api/projects/{pid}")["screening"], ctx["rows"])
        self.assertTrue(ctx["si_pdf_path"].is_file())

        # Cached matching preview via /api/fulltext/match/preview:
        self.api("GET", f"/api/zotero/items?projectId={pid}&collectionKey=COLAAAAA&start=0&limit=100")
        # P4.7 §8: omitting rowIds without scope="all" MUST return empty (never silently expand).
        empty_match = self.api("POST", "/api/fulltext/match/preview", {"projectId": pid})
        self.assertEqual(empty_match["items"], [])
        self.assertEqual(empty_match["summary"]["totalRows"], 0)
        # Explicit full-ledger preview requires scope="all".
        match = self.api("POST", "/api/fulltext/match/preview", {"projectId": pid, "scope": "all"})
        self.assertEqual(match["summary"]["excludedRows"], 1)
        self.assertEqual([entry["screeningRowId"] for entry in match["excluded"]],
                         ["row-excluded"])
        match_by_row = {entry["screeningRowId"]: entry for entry in match["items"]}
        self.assertNotIn("row-excluded", match_by_row)
        self.assertEqual(match_by_row["row-main"]["matchStatus"], "matched")
        self.assertEqual(match_by_row["row-main"]["matchMethod"], "doi")
        self.assertEqual(match_by_row["row-main"]["attachmentKey"], "ATT00001")
        self.assertEqual(match_by_row["row-conflict"]["matchStatus"], "conflict")

    def test_batch_reuse_associates_original_row_report_and_is_idempotent(self):
        ctx = self.prepare_standard()
        pid = ctx["pid"]
        upload_calls = []
        original_upload = self.server.documents.upload_pdf

        def spy_upload(*args, **kwargs):
            upload_calls.append({"args": args, "kwargs": dict(kwargs)})
            return original_upload(*args, **kwargs)

        self.server.documents.upload_pdf = spy_upload

        job = self.start_job(
            pid, ctx["row_ids"], allowOaDownload=False, autoIndex=False,
            writebackEnabled=False,
        )
        items = {item["screeningRowId"]: item for item in job["items"]}
        self.assertNotIn("row-excluded", items)
        self.assertEqual(len(items), 4)

        main = items["row-main"]
        self.assertEqual(main["overallStatus"], "completed", main)
        self.assertEqual(main["source"], "zotero_local")
        self.assertEqual(main["downloadStatus"], "completed")
        self.assertEqual(main["ingestStatus"], "completed")
        self.assertEqual(main["linkStatus"], "completed")
        doc_id = main["documentId"]
        self.assertTrue(doc_id)

        conflict = items["row-conflict"]
        self.assertEqual(conflict["overallStatus"], "manual_required")
        self.assertEqual(conflict["errorCode"], "MATCH_CONFLICT")
        self.assertEqual(conflict["downloadStatus"], "skipped")

        missing = items["row-missing"]
        self.assertEqual(missing["overallStatus"], "manual_required")
        self.assertEqual(missing["errorCode"], "MANUAL_REQUIRED")
        self.assertIn("尚未", missing["reason"])

        external = items["row-external"]
        self.assertEqual(external["overallStatus"], "manual_required")
        self.assertEqual(external["errorCode"], "ZOTERO_PATH_FORBIDDEN")

        # upload_pdf received the real screening_row_id and separate reportId.
        self.assertEqual(len(upload_calls), 1)
        call = upload_calls[0]
        kwargs = call["kwargs"]
        self.assertEqual(kwargs.get("screening_row_id"), "row-main")
        self.assertEqual(kwargs.get("report_id"), "REP-MAIN")
        self.assertNotEqual(kwargs.get("screening_row_id"), kwargs.get("report_id"))
        self.assertEqual(call["args"][0], pid)
        self.assertTrue(call["args"][2].startswith(b"%PDF-"))

        docs = self.api("GET", f"/api/projects/{pid}/documents")
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["documentId"], doc_id)
        self.assertEqual(docs[0]["links"], [
            {"screeningRowId": "row-main", "reportId": "REP-MAIN"},
        ])
        mappings = self.server.fulltext_store.list_mappings(pid)
        self.assertEqual(len(mappings), 1)
        mapping = mappings[0]
        self.assertEqual(mapping["screeningRowId"], "row-main")
        self.assertEqual(mapping["reportId"], "REP-MAIN")
        self.assertEqual(mapping["itemKey"], "ITEM0001")
        self.assertEqual(mapping["attachmentKey"], "ATT00001")
        self.assertEqual(mapping["documentId"], doc_id)
        self.assertEqual(mapping["matchMethod"], "doi")
        self.assertEqual(mapping["matchStatus"], "matched")
        # Original Zotero file is never moved or deleted.
        self.assertEqual(ctx["main_pdf_path"].read_bytes(), ctx["main_pdf_bytes"])
        self.assertEqual(ctx["si_pdf_path"].read_bytes(), ctx["si_pdf_bytes"])
        self.assertTrue(ctx["si_pdf_path"].is_file())

        conn = sqlite3.connect(self.server.store.path)
        try:
            links_before = conn.execute(
                "SELECT COUNT(*) FROM document_links WHERE project_id=?", (pid,)
            ).fetchone()[0]
            docs_before = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE project_id=?", (pid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(links_before, 1)
        self.assertEqual(docs_before, 1)

        # Second identical batch: docs/mappings/links/upload calls must not duplicate.
        second = self.start_job(
            pid, ctx["row_ids"], allowOaDownload=False, autoIndex=False,
            writebackEnabled=False,
        )
        self.assertNotEqual(second["jobId"], job["jobId"])
        second_items = {item["screeningRowId"]: item for item in second["items"]}
        self.assertEqual(second_items["row-main"]["overallStatus"], "completed")
        self.assertEqual(second_items["row-main"]["source"], "existing_doc")
        self.assertEqual(second_items["row-main"]["documentId"], doc_id)
        self.assertEqual(len(upload_calls), 1)

        docs_after = self.api("GET", f"/api/projects/{pid}/documents")
        self.assertEqual(len(docs_after), 1)
        self.assertEqual(docs_after[0]["links"], [
            {"screeningRowId": "row-main", "reportId": "REP-MAIN"},
        ])
        self.assertEqual(len(self.server.fulltext_store.list_mappings(pid)), 1)
        conn = sqlite3.connect(self.server.store.path)
        try:
            links_after = conn.execute(
                "SELECT COUNT(*) FROM document_links WHERE project_id=?", (pid,)
            ).fetchone()[0]
            docs_count_after = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE project_id=?", (pid,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(links_after, 1)
        self.assertEqual(docs_count_after, 1)

    def test_cross_project_isolation_returns_404_for_job_and_mapping(self):
        ctx = self.prepare_standard()
        pid_a = ctx["pid"]
        job = self.start_job(
            pid_a, ["row-main"], allowOaDownload=False, autoIndex=False,
            writebackEnabled=False,
        )
        self.assertEqual(job["items"][0]["overallStatus"], "completed")
        doc_id = job["items"][0]["documentId"]
        mapping = self.server.fulltext_store.list_mappings(pid_a)[0]

        row_b = self.make_row("row-b-main", "REP-MAIN", TARGET_TITLE, TARGET_DOI)
        project_b = self.create_project("P4.2 隔离项目", [row_b])
        pid_b = project_b["id"]

        self.api(
            "GET", f"/api/fulltext/jobs/{job['jobId']}?projectId={pid_b}",
            expect=404, code="JOB_NOT_FOUND",
        )
        jobs_b = self.api("GET", f"/api/fulltext/jobs?projectId={pid_b}")
        self.assertEqual(jobs_b["jobs"], [])
        with self.assertRaises(ApiError) as job_ctx:
            self.server.fulltext_store.get_job(job["jobId"], pid_b)
        self.assertEqual(job_ctx.exception.status, 404)
        self.assertEqual(job_ctx.exception.code, "JOB_NOT_FOUND")
        with self.assertRaises(ApiError) as map_ctx:
            self.server.fulltext_store.get_mapping(pid_b, mapping_id=mapping["mappingId"])
        self.assertEqual(map_ctx.exception.status, 404)
        self.assertEqual(map_ctx.exception.code, "MAPPING_NOT_FOUND")

        # Same reportId in another project is never chained to project A's doc.
        self.assertEqual(self.api("GET", f"/api/projects/{pid_b}/documents"), [])
        docs_a = self.api("GET", f"/api/projects/{pid_a}/documents")
        self.assertEqual([doc["documentId"] for doc in docs_a], [doc_id])

    def test_import_from_zotero_preview_confirm_and_version_conflict(self):
        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.seed_zotero_item("ITEM0001", TARGET_TITLE, TARGET_DOI,
                              collection_key="COLAAAAA")
        self.seed_zotero_item("ITEM0009", "New Zotero Import Study", "10.1234/p4.new",
                              collection_key="COLAAAAA")
        row = self.make_row("row-main", "REP-MAIN", TARGET_TITLE, TARGET_DOI)
        project = self.create_project("P4.2 补入台账项目", [row])
        pid = project["id"]
        self.bind(pid, "COLAAAAA")
        self.api("GET", f"/api/zotero/items?projectId={pid}&collectionKey=COLAAAAA&start=0&limit=100")

        preview = self.api("POST", "/api/fulltext/import-from-zotero", {"projectId": pid})
        self.assertTrue(preview["previewOnly"])
        candidate_keys = [item["itemKey"] for item in preview["items"]]
        self.assertEqual(candidate_keys, ["ITEM0009"])
        self.assertTrue(any(entry["itemKey"] == "ITEM0001"
                            and entry["reason"] == "doi_duplicate"
                            for entry in preview["skipped"]))
        self.assertEqual(preview["summary"]["candidateCount"], 1)
        self.assertEqual(preview["summary"]["duplicateCount"], 1)
        old_revision = preview["revision"]
        # Preview never writes the ledger.
        self.assertEqual(len(self.api("GET", f"/api/projects/{pid}")["screening"]), 1)

        confirmed = self.api("POST", "/api/fulltext/import-from-zotero", {
            "projectId": pid, "confirm": True, "revision": old_revision,
        })
        self.assertFalse(confirmed["previewOnly"])
        self.assertEqual(confirmed["added"], 1)
        updated = self.api("GET", f"/api/projects/{pid}")
        self.assertEqual(len(updated["screening"]), 2)
        imported = [entry for entry in updated["screening"] if entry["id"] != "row-main"]
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]["title"], "New Zotero Import Study")
        self.assertEqual(imported[0]["identifier"], "10.1234/p4.new")
        self.assertTrue(imported[0]["reportId"].startswith("ZOT-"))

        # Stale revision returns 409 before importing again.
        self.api("POST", "/api/fulltext/import-from-zotero", {
            "projectId": pid, "confirm": True, "revision": old_revision,
        }, expect=409, code="VERSION_CONFLICT")
        self.assertEqual(len(self.api("GET", f"/api/projects/{pid}")["screening"]), 2)


# ---------------------------------------------------------------------------
# P4.3 offline OA downloader safety + batch isolation/cancel/retry
# ---------------------------------------------------------------------------
class P43DownloaderSafetyTests(unittest.TestCase):
    def setUp(self):
        self.pdf = build_main_pdf()

    def make_downloader(self, routes, **kwargs):
        transport = MockTransport(routes)
        params = {
            "transport": transport,
            "resolver": make_resolver(),
            "min_interval_sec": 0,
            "timeout": 0.5,
            "max_retries": 0,
        }
        params.update(kwargs)
        downloader = OADownloader(**params)
        return downloader, transport

    def test_normal_pdf_success_with_public_https_resolution(self):
        downloader, transport = self.make_downloader({DIRECT_URL: pdf_resp(self.pdf)})
        result = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "doi": TARGET_DOI, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(result["source"], "direct_url")
        self.assertEqual(result["pdfBytes"], self.pdf)
        self.assertEqual(result["pageCount"], 3)
        self.assertEqual(result["sha256"], sha256(self.pdf).hexdigest())
        self.assertFalse(result["needsOcr"])
        self.assertEqual(result["filename"], "paper.pdf")
        self.assertIsNone(result["errorCode"])
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["pinned_ip"], PUBLIC_IP)
        self.assertEqual(transport.calls[0]["url"], DIRECT_URL)
        self.assertNotIn("127.0.0.1", transport.calls[0]["url"])
        self.assertNotIn("localhost", transport.calls[0]["url"])

    def test_html_login_and_wrong_paper_do_not_count_as_success(self):
        # HTML login/paywall masquerading as PDF.
        downloader, _ = self.make_downloader({
            DIRECT_URL: resp(200, body=HTML_LOGIN),
        })
        html = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "doi": TARGET_DOI, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertFalse(html["ok"])
        self.assertEqual(html["status"], "manual_required")
        self.assertEqual(html["errorCode"], "OA_PAYWALL_OR_MANUAL")
        self.assertIsNone(html["pdfBytes"])
        self.assertEqual(html["manualUrl"], DIRECT_URL)

        wrong = build_wrong_pdf()
        # DOI mismatch (target has DOI, returned PDF has another DOI).
        downloader, _ = self.make_downloader({DIRECT_URL: pdf_resp(wrong)})
        doi_conflict = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "doi": TARGET_DOI, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertFalse(doi_conflict["ok"])
        self.assertEqual(doi_conflict["errorCode"], "OA_IDENTITY_MISMATCH")
        self.assertIsNone(doi_conflict["pdfBytes"])
        self.assertIn("DOI", doi_conflict["error"])
        self.assertEqual(doi_conflict["attemptedSources"][0]["errorCode"],
                         "OA_IDENTITY_MISMATCH")

        # Title conflict (no DOI): unrelated PDF title.
        downloader, _ = self.make_downloader({DIRECT_URL: pdf_resp(wrong)})
        title_conflict = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertFalse(title_conflict["ok"])
        self.assertEqual(title_conflict["errorCode"], "OA_IDENTITY_MISMATCH")
        self.assertIn("标题", title_conflict["error"])
        self.assertIsNone(title_conflict["pdfBytes"])

        # Oversize by content-length header and by streamed chunk count.
        downloader, _ = self.make_downloader({
            DIRECT_URL: resp(200, headers={"content-length": "50000"},
                             body=b"%PDF-1.4 small body"),
        }, max_bytes=200)
        oversize = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertFalse(oversize["ok"])
        self.assertEqual(oversize["errorCode"], "OA_TOO_LARGE")
        self.assertIsNone(oversize["pdfBytes"])

        downloader, _ = self.make_downloader({DIRECT_URL: pdf_resp(self.pdf)},
                                             max_bytes=50)
        oversize2 = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertFalse(oversize2["ok"])
        self.assertEqual(oversize2["errorCode"], "OA_TOO_LARGE")

    def test_rate_limit_timeout_and_ssrf_redirect_are_blocked(self):
        # Permanent 429 stops after limited retries.
        downloader, transport = self.make_downloader({
            DIRECT_URL: resp(429, b"rate limited", headers={"retry-after": "0"}),
        }, max_retries=0)
        limited = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertFalse(limited["ok"])
        self.assertEqual(limited["errorCode"], "OA_RATE_LIMITED")
        self.assertEqual(len(transport.calls), 1)

        # 429 then success with one bounded retry.
        downloader, transport = self.make_downloader({
            DIRECT_URL: [
                resp(429, b"rate limited", headers={"retry-after": "0"}),
                pdf_resp(self.pdf),
            ],
        }, max_retries=1)
        retried = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "doi": TARGET_DOI, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertTrue(retried["ok"], retried)
        self.assertEqual(len(transport.calls), 2)

        # Timeout.
        downloader, transport = self.make_downloader({
            DIRECT_URL: TimeoutError("simulated timeout"),
        }, max_retries=0)
        timed_out = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "direct_url": DIRECT_URL},
            allowed_sources=["direct_url"],
        )
        self.assertFalse(timed_out["ok"])
        self.assertEqual(timed_out["errorCode"], "OA_TIMEOUT")
        self.assertEqual(len(transport.calls), 1)

        # Dangerous redirect hops to loopback/private/link-local are blocked before
        # any transport call is made to the dangerous target.
        for location in (
            "https://127.0.0.1/internal.pdf",
            "https://10.0.0.5/internal.pdf",
            "http://169.254.169.254/latest/meta-data",
        ):
            downloader, transport = self.make_downloader({
                DIRECT_URL: resp(302, b"", headers={"location": location}),
            }, max_retries=0)
            blocked = downloader.fetch_fulltext(
                {"title": TARGET_TITLE, "direct_url": DIRECT_URL},
                allowed_sources=["direct_url"],
            )
            self.assertFalse(blocked["ok"], location)
            self.assertEqual(blocked["errorCode"], "OA_SSRF_BLOCKED", location)
            self.assertEqual(len(transport.calls), 1, location)
            self.assertEqual(transport.calls[0]["url"], DIRECT_URL)

        self.assertFalse(validate_public_https_url(
            "https://127.0.0.1/internal.pdf", resolver=make_resolver())["ok"])
        self.assertEqual(validate_public_https_url(
            "https://10.0.0.5/internal.pdf", resolver=make_resolver()
        )["errorCode"], "OA_SSRF_BLOCKED")

    def test_unpaywall_missing_email_is_explicitly_skipped(self):
        transport = MockTransport({})
        downloader = OADownloader(
            transport=transport, resolver=make_resolver(), min_interval_sec=0,
            timeout=0.5, max_retries=0, unpaywall_email=None,
        )
        result = downloader.fetch_fulltext(
            {"title": TARGET_TITLE, "doi": TARGET_DOI},
            allowed_sources=["unpaywall"],
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "OA_NO_SOURCE")
        unpaywall_skips = [
            entry for entry in result["skippedSources"]
            if entry.get("source") == "unpaywall"
        ]
        self.assertEqual(len(unpaywall_skips), 1)
        self.assertEqual(unpaywall_skips[0]["errorCode"], "OA_UNPAYWALL_NO_EMAIL")
        self.assertEqual(transport.calls, [])


class P43BatchOaTests(P4IntegrationBase):
    def _real_downloader(self, routes, **kwargs):
        params = {
            "transport": MockTransport(routes),
            "resolver": make_resolver(),
            "min_interval_sec": 0,
            "timeout": 0.5,
            "max_retries": 0,
            "unpaywall_email": None,
        }
        params.update(kwargs)
        return OADownloader(**params)

    def test_batch_isolates_failures_and_records_five_independent_statuses(self):
        main_pdf = build_main_pdf()
        wrong_pdf = build_wrong_pdf()
        downloader = self._real_downloader({
            URL_OK: pdf_resp(main_pdf),
            URL_HTML: resp(200, body=HTML_LOGIN),
            URL_WRONG: pdf_resp(wrong_pdf),
            URL_RATE: resp(429, b"rate limited", headers={"retry-after": "0"}),
        })
        self.inject_oa(downloader)

        rows = [
            self.make_row("row-ok", "REP-OK", TARGET_TITLE, TARGET_DOI,
                          pdfUrl=URL_OK),
            self.make_row("row-html", "REP-HTML", "Login Wall Synthetic Paper", "",
                          pdfUrl=URL_HTML),
            self.make_row("row-wrong", "REP-WRONG", TARGET_TITLE, "",
                          pdfUrl=URL_WRONG),
            self.make_row("row-fail", "REP-FAIL", "Rate Limited Retrieval Study", "",
                          pdfUrl=URL_RATE),
        ]
        project = self.create_project("P4.3 批量下载项目", rows)
        pid = project["id"]
        row_ids = [row["id"] for row in rows]

        preview = self.api("POST", "/api/fulltext/jobs/preview", {
            "projectId": pid, "rowIds": row_ids, "allowOaDownload": True,
            "autoIndex": True, "writebackEnabled": False,
        })
        self.assertFalse(preview["externalSources"]["unpaywallEmailConfigured"])
        self.assertTrue(any("OA_UNPAYWALL_NO_EMAIL" in note
                            for note in preview["externalSources"]["notes"]))

        job = self.start_job(
            pid, row_ids, allowOaDownload=True, autoIndex=True,
            writebackEnabled=True, writebackConfirmed=True,
        )
        self.assertEqual(job["status"], "partial_success", job)
        self.assertEqual(job["indexStatus"], "completed")
        self.assertEqual(job["indexScope"], "project_incremental")
        self.assertTrue(job["indexJobId"])
        self.assertEqual(job["counts"]["completed"], 1)
        self.assertEqual(job["counts"]["failed"], 1)
        self.assertEqual(job["counts"]["manual_required"], 2)
        items = {item["screeningRowId"]: item for item in job["items"]}

        ok = items["row-ok"]
        self.assertEqual(ok["overallStatus"], "completed")
        self.assertEqual(ok["source"], "direct_url")
        self.assertEqual(ok["downloadStatus"], "completed")
        self.assertEqual(ok["ingestStatus"], "completed")
        self.assertEqual(ok["linkStatus"], "completed")
        self.assertEqual(ok["indexStatus"], "completed")
        self.assertEqual(ok["writebackStatus"], "skipped")
        self.assertTrue(ok["documentId"])
        self.assertFalse(ok["needsOcr"])

        html = items["row-html"]
        self.assertEqual(html["overallStatus"], "manual_required")
        self.assertEqual(html["errorCode"], "OA_PAYWALL_OR_MANUAL")
        self.assertEqual(html["downloadStatus"], "manual_required")
        self.assertEqual(html["ingestStatus"], "skipped")
        self.assertEqual(html["linkStatus"], "skipped")
        self.assertEqual(html["writebackStatus"], "skipped")
        self.assertEqual(html["manualUrl"], URL_HTML)

        wrong = items["row-wrong"]
        self.assertEqual(wrong["overallStatus"], "manual_required")
        self.assertEqual(wrong["errorCode"], "OA_IDENTITY_MISMATCH")
        self.assertEqual(wrong["downloadStatus"], "manual_required")

        failed = items["row-fail"]
        self.assertEqual(failed["overallStatus"], "failed")
        self.assertEqual(failed["errorCode"], "OA_RATE_LIMITED")
        self.assertEqual(failed["downloadStatus"], "failed")
        self.assertEqual(failed["ingestStatus"], "skipped")
        self.assertEqual(failed["linkStatus"], "skipped")
        self.assertEqual(failed["writebackStatus"], "skipped")

        docs = self.api("GET", f"/api/projects/{pid}/documents")
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["documentId"], ok["documentId"])
        self.assertEqual(docs[0]["links"], [
            {"screeningRowId": "row-ok", "reportId": "REP-OK"},
        ])
        # One failed item never blocks other items from succeeding.
        self.assertGreaterEqual(len(downloader._transport.calls), 4)

    def test_cancel_job_blocks_unstarted_items(self):
        pdf1 = build_main_pdf()
        pdf2 = build_second_pdf()
        downloader = ScriptedDownloader({
            "row-c1": [scripted_ok(pdf1)],
            "row-c2": [scripted_ok(pdf2)],
        })
        downloader.block_row = "row-c1"
        downloader.release.clear()
        self.inject_oa(downloader)
        rows = [
            self.make_row("row-c1", "REP-C1", "Cancel Test One", "",
                          pdfUrl="https://oa.example/c1.pdf"),
            self.make_row("row-c2", "REP-C2", "Cancel Test Two", "",
                          pdfUrl="https://oa.example/c2.pdf"),
        ]
        project = self.create_project("P4.3 取消项目", rows)
        pid = project["id"]
        job = self.start_job(
            pid, ["row-c1", "row-c2"], allowOaDownload=True, autoIndex=False,
            writebackEnabled=False, runAsync=True,
        )
        job_id = job["jobId"]
        self.assertTrue(downloader.started.wait(5.0), "first download never started")
        self.assertEqual(downloader.calls, ["row-c1"])

        cancelled = self.api("POST", f"/api/fulltext/jobs/{job_id}/cancel",
                             {"projectId": pid})
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(cancelled["status"], "cancelled")
        downloader.release.set()

        def terminal():
            detail = self.api("GET", f"/api/fulltext/jobs/{job_id}?projectId={pid}")
            return detail["status"] == "cancelled" and detail["pendingItems"] == 0

        self.assertTrue(wait_until(terminal, timeout=8.0))
        detail = self.api("GET", f"/api/fulltext/jobs/{job_id}?projectId={pid}")
        self.assertEqual(detail["status"], "cancelled")
        items = {item["screeningRowId"]: item for item in detail["items"]}
        self.assertEqual(items["row-c1"]["overallStatus"], "cancelled")
        self.assertEqual(items["row-c2"]["overallStatus"], "cancelled")
        self.assertEqual(items["row-c2"]["attempts"], 0)
        self.assertEqual(items["row-c2"]["errorCode"], "JOB_CANCELLED")
        # The unstarted item was never downloaded.
        self.assertEqual(downloader.calls, ["row-c1"])
        self.assertEqual(self.api("GET", f"/api/projects/{pid}/documents"), [])

    def test_retry_only_failed_items_does_not_redownload_success(self):
        pdf1 = build_main_pdf()
        pdf2 = build_second_pdf()
        downloader = ScriptedDownloader({
            "row-r1": [scripted_ok(pdf1)],
            "row-r2": [scripted_fail("OA_RATE_LIMITED", "simulated 429"),
                       scripted_ok(pdf2)],
        })
        self.inject_oa(downloader)
        rows = [
            self.make_row("row-r1", "REP-R1", TARGET_TITLE, "",
                          pdfUrl="https://oa.example/r1.pdf"),
            self.make_row("row-r2", "REP-R2", "Retry Candidate Paper", "",
                          pdfUrl="https://oa.example/r2.pdf"),
        ]
        project = self.create_project("P4.3 重试项目", rows)
        pid = project["id"]
        job = self.start_job(
            pid, ["row-r1", "row-r2"], allowOaDownload=True, autoIndex=False,
            writebackEnabled=False,
        )
        self.assertEqual(job["status"], "partial_success")
        items = {item["screeningRowId"]: item for item in job["items"]}
        self.assertEqual(items["row-r1"]["overallStatus"], "completed")
        self.assertEqual(items["row-r2"]["overallStatus"], "failed")
        doc1 = items["row-r1"]["documentId"]
        self.assertTrue(doc1)
        self.assertEqual(downloader.calls, ["row-r1", "row-r2"])

        retried = self.api(
            "POST", f"/api/fulltext/jobs/{job['jobId']}/retry",
            {"projectId": pid, "runAsync": False}, expect=202,
        )
        self.assertEqual(retried["retriedItemIds"], [items["row-r2"]["itemId"]])
        self.assertEqual(retried["status"], "completed", retried)
        after = {item["screeningRowId"]: item for item in retried["items"]}
        self.assertEqual(after["row-r1"]["overallStatus"], "completed")
        self.assertEqual(after["row-r1"]["documentId"], doc1)
        self.assertEqual(after["row-r2"]["overallStatus"], "completed")
        self.assertTrue(after["row-r2"]["documentId"])
        self.assertNotEqual(after["row-r2"]["documentId"], doc1)
        self.assertEqual(after["row-r1"]["attempts"], 1)
        self.assertEqual(after["row-r2"]["attempts"], 2)
        # Successful item downloaded exactly once; failed item retried once.
        self.assertEqual(downloader.calls, ["row-r1", "row-r2", "row-r2"])
        docs = self.api("GET", f"/api/projects/{pid}/documents")
        self.assertEqual(len(docs), 2)
        conn = sqlite3.connect(self.server.store.path)
        try:
            links_r1 = conn.execute(
                "SELECT COUNT(*) FROM document_links WHERE project_id=? AND screening_row_id=?",
                (pid, "row-r1"),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(links_r1, 1)


# ---------------------------------------------------------------------------
# P4.4 Zotero write-back (default off), auth, versioning, resume, dedupe
# ---------------------------------------------------------------------------
class P44WritebackTests(P4IntegrationBase):
    def test_default_off_preview_confirmation_denied_and_revocation(self):
        row = self.make_row("row-wb", "REP-WB", "Writeback Synthetic Study",
                            "10.1234/wb")
        project = self.create_project("P4.4 写回默认关闭项目", [row])
        pid = project["id"]
        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.bind(pid, "COLAAAAA")
        doc = self.upload_doc_api(pid, "manual_wb.pdf", build_main_pdf(),
                                  "row-wb", "REP-WB")
        self.assertTrue(doc["documentId"])
        self.assertFalse(self.server.fulltext_store.get_binding(pid)["writebackDefault"])

        preview = self.api("POST", "/api/fulltext/writeback/preview",
                           {"projectId": pid, "items": ["row-wb"]})
        self.assertTrue(preview["requiresConfirmation"])
        self.assertFalse(preview["writebackEnabledByDefault"])
        self.assertEqual(preview["targetCollection"]["collectionKey"], "COLAAAAA")
        plan = preview["items"][0]
        self.assertEqual(plan["parentAction"], "create_parent")
        self.assertEqual(plan["attachmentAction"], "upload_attachment")
        self.assertTrue(plan["canWrite"])

        # Start batch with writeback enabled but not confirmed -> 400.
        self.api("POST", "/api/fulltext/jobs/start", {
            "projectId": pid, "rowIds": ["row-wb"], "mode": "local",
            "runAsync": False, "allowOaDownload": False, "autoIndex": False,
            "writebackEnabled": True, "writebackConfirmed": False,
        }, expect=400, code="WRITEBACK_CONFIRM_REQUIRED")
        self.api("POST", "/api/fulltext/jobs/start", {
            "projectId": pid, "rowIds": ["row-wb"], "mode": "local",
            "runAsync": False, "allowOaDownload": False, "autoIndex": False,
            "writebackEnabled": True,
        }, expect=400, code="WRITEBACK_CONFIRM_REQUIRED")
        self.api("POST", "/api/fulltext/writeback/run", {
            "projectId": pid, "items": ["row-wb"], "confirmed": False,
        }, expect=400, code="WRITEBACK_CONFIRM_REQUIRED")

        # User denies authorization -> ZOTERO_WRITE_DENIED.
        self.mock.state["authorize"] = "deny"
        denied = self.api("POST", "/api/zotero/authorize", {})
        self.assertFalse(denied["authorized"])
        self.assertEqual(denied["errorCode"], "ZOTERO_WRITE_DENIED")
        self.assertNotIn(RAW_KEY, json.dumps(denied, ensure_ascii=False))
        self.api("POST", "/api/fulltext/writeback/run", {
            "projectId": pid, "items": ["row-wb"], "confirmed": True,
        }, expect=403, code="ZOTERO_WRITE_REQUIRED")
        self.assertEqual(
            self.server.fulltext_store.list_writeback_records(pid), [],
        )

        # Valid local key rejected by Zotero with 403 -> ZOTERO_WRITE_DENIED
        # and the in-memory key is cleared.
        self.mock.state["authorize"] = "grant"
        self.mock.state["remember"] = True
        auth = self.api("POST", "/api/zotero/authorize", {})
        self.assertTrue(auth["authorized"])
        self.assertNotIn(RAW_KEY, json.dumps(auth, ensure_ascii=False))
        client = self.server.zotero_client
        self.mock.state["valid_keys"].clear()
        rejected = client.create_or_update_item({
            "itemType": "journalArticle", "title": "Denied write",
        })
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["errorCode"], "ZOTERO_WRITE_DENIED")
        self.assertNotIn(RAW_KEY, json.dumps(rejected, ensure_ascii=False))
        self.assertFalse(client.get_write_key_state(SERVER_ID)["authorized"])

    def test_single_use_batch_failure_no_rollback_reauth_and_dedupe(self):
        pdf = build_main_pdf()
        downloader = ScriptedDownloader({
            "row-wb": [scripted_ok(pdf, source="direct_url", filename="downloaded.pdf")],
        })
        self.inject_oa(downloader)
        row = self.make_row("row-wb", "REP-WB", "Writeback Failure Synthetic Study",
                            "", pdfUrl="https://oa.example/wb.pdf")
        project = self.create_project("P4.4 单次密钥项目", [row])
        pid = project["id"]
        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.bind(pid, "COLAAAAA")

        # Single-use authorization (remember=False is the default).
        self.mock.state["remember"] = False
        auth = self.api("POST", "/api/zotero/authorize", {})
        self.assertTrue(auth["authorized"])
        self.assertFalse(auth["remember"])
        client = self.server.zotero_client

        job = self.start_job(
            pid, ["row-wb"], allowOaDownload=True, autoIndex=False,
            writebackEnabled=True, writebackConfirmed=True,
        )
        self.assertEqual(job["status"], "completed", job)
        item = job["items"][0]
        self.assertEqual(item["overallStatus"], "completed", item)
        self.assertEqual(item["writebackStatus"], "failed")
        self.assertEqual(item["downloadStatus"], "completed")
        self.assertEqual(item["ingestStatus"], "completed")
        self.assertEqual(item["linkStatus"], "completed")
        doc_id = item["documentId"]
        self.assertTrue(doc_id)

        # Write-back failure never rolls back the workbench ingestion/link.
        docs = self.api("GET", f"/api/projects/{pid}/documents")
        self.assertEqual([doc["documentId"] for doc in docs], [doc_id])
        stored_doc = self.api("GET", f"/api/documents/{doc_id}?projectId={pid}")
        self.assertEqual(stored_doc["documentId"], doc_id)
        self.assertEqual(stored_doc["links"], [
            {"screeningRowId": "row-wb", "reportId": "REP-WB"},
        ])
        page = self.api("GET", f"/api/documents/{doc_id}/pages/1?projectId={pid}")
        self.assertIn("Neural", page["textContent"])

        records = self.server.fulltext_store.list_writeback_records(pid)
        by_action = {}
        for record in records:
            by_action.setdefault(record["action"], []).append(record)
        self.assertEqual(len(by_action["create_parent"]), 1)
        self.assertEqual(by_action["create_parent"][0]["status"], "completed")
        parent_key = by_action["create_parent"][0]["parentItemKey"]
        self.assertTrue(parent_key)
        self.assertEqual(len(by_action["upload_attachment"]), 1)
        self.assertEqual(by_action["upload_attachment"][0]["status"], "failed")
        self.assertEqual(by_action["upload_attachment"][0]["errorCode"],
                         "ZOTERO_WRITE_REQUIRED")
        self.assertTrue(client.get_write_key_state(SERVER_ID)["consumed"])
        self.assertFalse(client.get_write_key_state(SERVER_ID)["authorized"])
        # Only one parent item was created; upload was stopped by single-use key.
        self.assertEqual(self.mock.state["children"].get(parent_key, []), [])

        # Reauthorization is required after single-use key consumption.
        self.api("POST", "/api/fulltext/writeback/run", {
            "projectId": pid, "items": ["row-wb"], "confirmed": True,
        }, expect=403, code="ZOTERO_WRITE_REQUIRED")
        self.assertEqual(
            len(self.server.fulltext_store.list_writeback_records(pid)), len(records),
        )

        # Reauthorize: parent is reused (no duplicate parent), attachment uploads.
        auth2 = self.api("POST", "/api/zotero/authorize", {})
        self.assertTrue(auth2["authorized"])
        run2 = self.api("POST", "/api/fulltext/writeback/run", {
            "projectId": pid, "items": ["row-wb"], "confirmed": True,
        })
        self.assertEqual(run2["writebackStatus"], "completed", run2)
        self.assertEqual(run2["summary"]["createdParents"], 0)
        self.assertEqual(run2["summary"]["reusedParents"], 1)
        self.assertEqual(run2["summary"]["uploadedAttachments"], 1)
        self.assertEqual(len(self.mock.state["children"].get(parent_key, [])), 1)
        # No second parent item was created.
        created_parents = [
            request for request in self.mock.requests
            if request["method"] == "POST"
            and request["path"] == "/api/users/0/items"
            and b'"parentItem"' not in request["body"]
        ]
        self.assertEqual(len(created_parents), 1)

        # Third run after reauthorization: zero duplicate attachments.
        auth3 = self.api("POST", "/api/zotero/authorize", {})
        self.assertTrue(auth3["authorized"])
        run3 = self.api("POST", "/api/fulltext/writeback/run", {
            "projectId": pid, "items": ["row-wb"], "confirmed": True,
        })
        self.assertEqual(run3["writebackStatus"], "skipped", run3)
        self.assertEqual(run3["summary"]["uploadedAttachments"], 0)
        self.assertEqual(run3["summary"]["existingAttachments"], 1)
        self.assertEqual(len(self.mock.state["children"].get(parent_key, [])), 1)
        completed_uploads = [
            record for record in self.server.fulltext_store.list_writeback_records(pid)
            if record["action"] == "upload_attachment" and record["status"] == "completed"
        ]
        self.assertEqual(len(completed_uploads), 1)

    def test_version_conflict_keeps_key_and_three_phase_upload_resumes(self):
        client = self.server.zotero_client
        pdf_bytes = build_main_pdf()
        seed_item(self.mock.state, "ITEM0001", title="Versioned Item",
                  doi="10.1234/versioned", version=3)
        self.mock.state["remember"] = False
        self.assertTrue(client.check_status()["ok"])
        auth = client.request_write_authorization()
        self.assertTrue(auth["authorized"], auth)

        # 412 version conflict does not consume the single-use key.
        conflict = client.create_or_update_item(
            {"title": "Conflicting update"}, item_key="ITEM0001", version=1,
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["errorCode"], "ZOTERO_VERSION_CONFLICT")
        key_state = client.get_write_key_state(SERVER_ID)
        self.assertTrue(key_state["authorized"])
        self.assertFalse(key_state["consumed"])
        updated = client.create_or_update_item(
            {"title": "Updated after conflict"}, item_key="ITEM0001", version=3,
        )
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(str(updated["version"]), "4")
        key_state = client.get_write_key_state(SERVER_ID)
        self.assertTrue(key_state["consumed"])
        self.assertFalse(key_state["authorized"])

        # Three-phase attachment upload interrupted at phase 3, then resumed.
        seed_item(self.mock.state, "ITEM0002", title="Resume Parent", doi="10.1234/resume")
        self.mock.state["remember"] = True
        self.assertTrue(client.request_write_authorization()["authorized"])
        self.mock.state["register_fail"] = True
        broken = client.upload_attachment_pdf("ITEM0002", "resume.pdf", pdf_bytes)
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["errorCode"], "ZOTERO_UPLOAD_INTERRUPTED")
        attachment_key = broken["attachmentKey"]
        upload_key = broken["uploadKey"]
        self.assertTrue(attachment_key and upload_key)

        def phase1_requests():
            return [
                request for request in self.mock.requests
                if request["method"] == "POST"
                and request["path"].endswith(f"/items/{attachment_key}/file")
                and b"md5=" in request["body"]
            ]

        def upload_requests():
            return [
                request for request in self.mock.requests
                if request["path"].startswith("/api/local/uploads/")
            ]

        self.assertEqual(len(phase1_requests()), 1)
        self.assertEqual(len(upload_requests()), 1)
        attachment_creates = [
            request for request in self.mock.requests
            if request["method"] == "POST"
            and request["path"] == "/api/users/0/items"
            and b'"itemType": "attachment"' in request["body"]
        ]
        self.assertEqual(len(attachment_creates), 1)

        self.mock.state["register_fail"] = False
        resumed = client.upload_attachment_pdf(
            "ITEM0002", "resume.pdf", pdf_bytes,
            attachment_key=attachment_key, resume_upload_key=upload_key,
        )
        self.assertTrue(resumed["ok"], resumed)
        self.assertFalse(resumed["exists"])
        self.assertEqual(len(phase1_requests()), 1)
        self.assertEqual(len(upload_requests()), 1)
        self.assertTrue(self.mock.state["uploads"][upload_key]["registered"])
        children = self.mock.state["children"].get("ITEM0002", [])
        self.assertEqual([child["key"] for child in children], [attachment_key])

    def test_raw_write_key_never_in_api_sqlite_or_logs(self):
        row = self.make_row("row-wb", "REP-WB", "Secret Leak Synthetic Study",
                            "10.1234/leak")
        project = self.create_project("P4.4 密钥泄漏检查项目", [row])
        pid = project["id"]
        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.bind(pid, "COLAAAAA")
        doc = self.upload_doc_api(pid, "leak_check.pdf", build_main_pdf(),
                                  "row-wb", "REP-WB")
        self.assertTrue(doc["documentId"])
        self.mock.state["remember"] = True
        auth = self.api("POST", "/api/zotero/authorize", {})
        self.assertTrue(auth["authorized"])
        self.assertNotIn("key", auth)
        run = self.api("POST", "/api/fulltext/writeback/run", {
            "projectId": pid, "items": ["row-wb"], "confirmed": True,
        })
        self.assertEqual(run["writebackStatus"], "completed", run)
        self.assertGreaterEqual(run["summary"]["uploadedAttachments"], 1)

        # 1) No API response body ever contains the raw key.
        api_blob = "\n".join(self.api_responses)
        self.assertNotIn(RAW_KEY, api_blob)
        for response in self.api_responses:
            self.assertNotIn(RAW_KEY, response)
        self.assertNotIn(RAW_KEY, json.dumps(auth, ensure_ascii=False))
        self.assertNotIn(RAW_KEY, json.dumps(run, ensure_ascii=False))

        # 2) No SQLite row or database/WAL byte contains the raw key.
        conn = sqlite3.connect(self.server.store.path)
        conn.row_factory = sqlite3.Row
        try:
            tables = [
                row_info[0] for row_info in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
            dump_parts = []
            for table in tables:
                for row_data in conn.execute(f"SELECT * FROM {table}").fetchall():
                    dump_parts.append(repr(tuple(row_data)))
            sql_dump = "\n".join(dump_parts)
        finally:
            conn.close()
        self.assertNotIn(RAW_KEY, sql_dump)
        for path in (
            Path(self.server.store.path),
            Path(str(self.server.store.path) + "-wal"),
            Path(str(self.server.store.path) + "-shm"),
        ):
            if path.exists():
                self.assertNotIn(RAW_KEY.encode("utf-8"), path.read_bytes(), str(path))

        # 3) No server log line contains the raw key.
        self.assertNotIn(RAW_KEY, "\n".join(self.logs))
        # The client only keeps key material in memory.
        state = self.server.zotero_client.get_write_key_state(SERVER_ID)
        self.assertNotIn(RAW_KEY, json.dumps(state, ensure_ascii=False))
        for entry in self.server.zotero_client._auth_keys.values():
            self.assertNotIn(RAW_KEY, json.dumps(
                {k: v for k, v in entry.items() if k != "key"}, ensure_ascii=False))


# ---------------------------------------------------------------------------
# P4.5 automatic incremental index, evidence traceback, restart persistence
# ---------------------------------------------------------------------------
class P45AutoIndexAndRestartTests(P4IntegrationBase):
    def prepare_chain_project(self):
        main_pdf = self.storage / "chain_main.pdf"
        main_pdf.write_bytes(build_main_pdf())
        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.seed_zotero_item("ITEM0001", TARGET_TITLE, TARGET_DOI,
                              collection_key="COLAAAAA")
        self.seed_attachment("ITEM0001", "ATT00001", filename="chain_main.pdf",
                             path=main_pdf)
        row = self.make_row("row-chain", "REP-CHAIN", TARGET_TITLE, TARGET_DOI)
        project = self.create_project("P4.5 全链路项目", [row])
        pid = project["id"]
        self.bind(pid, "COLAAAAA")
        return pid, row

    def run_chain(self):
        pid, row = self.prepare_chain_project()
        job = self.start_job(
            pid, [row["id"]], allowOaDownload=False, autoIndex=True,
            writebackEnabled=False,
        )
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["indexStatus"], "completed", job)
        self.assertEqual(job["indexScope"], "project_incremental")
        self.assertTrue(job["indexJobId"])
        item = job["items"][0]
        self.assertEqual(item["overallStatus"], "completed", item)
        self.assertEqual(item["indexStatus"], "completed")
        self.assertEqual(item["source"], "zotero_local")
        doc_id = item["documentId"]
        self.assertTrue(doc_id)
        return pid, row, job, doc_id

    def _search(self, pid):
        return self.api("POST", f"/api/projects/{pid}/knowledge/search", {
            "query": MAIN_PHRASE,
            "topK": 5,
            "searchMode": "keyword",
            "useExpansion": False,
            "rerankerMode": "none",
        })

    def _counts(self, pid):
        conn = sqlite3.connect(self.server.store.path)
        try:
            docs = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE project_id=?", (pid,)
            ).fetchone()[0]
            chunks = conn.execute(
                "SELECT COUNT(*) FROM document_chunks WHERE project_id=?", (pid,)
            ).fetchone()[0]
            vectors = conn.execute(
                "SELECT COUNT(*) FROM knowledge_chunk_vectors WHERE project_id=?", (pid,)
            ).fetchone()[0]
            index_jobs = conn.execute(
                "SELECT COUNT(*) FROM knowledge_index_jobs WHERE project_id=?", (pid,)
            ).fetchone()[0]
            mappings = conn.execute(
                "SELECT COUNT(*) FROM fulltext_mappings WHERE project_id=?", (pid,)
            ).fetchone()[0]
            links = conn.execute(
                "SELECT COUNT(*) FROM document_links WHERE project_id=?", (pid,)
            ).fetchone()[0]
        finally:
            conn.close()
        return {
            "docs": docs, "chunks": chunks, "vectors": vectors,
            "indexJobs": index_jobs, "mappings": mappings, "links": links,
        }

    def test_full_chain_auto_index_search_page_and_rerun_no_duplicate_chunks(self):
        pid, row, job, doc_id = self.run_chain()
        counts = self._counts(pid)
        self.assertEqual(counts["docs"], 1)
        self.assertEqual(counts["links"], 1)
        self.assertEqual(counts["mappings"], 1)
        self.assertGreater(counts["chunks"], 0)
        self.assertEqual(counts["vectors"], counts["chunks"])
        self.assertEqual(counts["indexJobs"], 1)

        search = self._search(pid)
        self.assertEqual(search["searchModeActual"], "keyword")
        self.assertTrue(search["chunks"], search)
        top = search["chunks"][0]
        self.assertEqual(top["documentId"], doc_id)
        self.assertEqual(top["pageNumber"], 2)
        self.assertEqual(top["reportId"], "REP-CHAIN")
        self.assertIn(MAIN_PHRASE, top["textContent"])
        self.assertIn("#page=2", top["openUrl"])

        page2 = self.api("GET", f"/api/documents/{doc_id}/pages/2?projectId={pid}")
        self.assertEqual(page2["pageNumber"], 2)
        self.assertIn(MAIN_PHRASE, page2["textContent"])
        self.assertTrue(page2["chunks"])
        page1 = self.api("GET", f"/api/documents/{doc_id}/pages/1?projectId={pid}")
        self.assertEqual(page1["pageNumber"], 1)
        self.assertNotIn(MAIN_PHRASE, page1["textContent"])
        self.assertIn("Neural", page1["textContent"])
        status, _, raw_pdf, _ = self.http(
            "GET", f"/api/documents/{doc_id}/file?projectId={pid}",
        )
        self.assertEqual(status, 200)
        self.assertTrue(raw_pdf.startswith(b"%PDF-"))

        # Re-run the exact same batch: local document reused, no new chunks/index job.
        job2 = self.start_job(
            pid, [row["id"]], allowOaDownload=False, autoIndex=True,
            writebackEnabled=False,
        )
        self.assertNotEqual(job2["jobId"], job["jobId"])
        item2 = job2["items"][0]
        self.assertEqual(item2["overallStatus"], "completed")
        self.assertEqual(item2["source"], "existing_doc")
        self.assertEqual(item2["downloadStatus"], "skipped")
        self.assertEqual(item2["documentId"], doc_id)
        self.assertEqual(job2["indexStatus"], "skipped")
        self.assertEqual(job2["indexSkipReason"], "no_new_or_changed_documents")
        self.assertEqual(self._counts(pid), counts)

        # Direct project-level incremental index is also idempotent: no new
        # chunks/vectors/docs, only a skipped index job record.
        direct = self.server.retrieval.index_project(pid, action="incremental")
        self.assertEqual(direct["processedDocs"], 0)
        self.assertGreaterEqual(direct["skippedDocs"], 1)
        counts_after_direct = self._counts(pid)
        for key in ("docs", "chunks", "vectors", "mappings", "links"):
            self.assertEqual(counts_after_direct[key], counts[key], key)
        self.assertEqual(counts_after_direct["indexJobs"], counts["indexJobs"] + 1)
        counts = counts_after_direct
        after_search = self._search(pid)
        self.assertEqual(after_search["chunks"][0]["documentId"], doc_id)
        self.assertEqual(after_search["chunks"][0]["pageNumber"], 2)

    def test_restart_preserves_binding_mappings_jobs_documents_and_search(self):
        pid, row, job, doc_id = self.run_chain()
        counts = self._counts(pid)
        mapping = self.server.fulltext_store.list_mappings(pid)[0]
        self.assertTrue(mapping["mappingId"])

        self.stop_workbench()
        self.start_workbench()

        binding = self.server.fulltext_store.get_binding(pid)
        self.assertIsNotNone(binding)
        self.assertEqual(binding["collectionKey"], "COLAAAAA")
        self.assertEqual(binding["serverId"], SERVER_ID)
        status = self.api("GET", f"/api/zotero/status?projectId={pid}")
        self.assertTrue(status["ok"], status)
        self.assertEqual(status["binding"]["collectionKey"], "COLAAAAA")

        mappings = self.server.fulltext_store.list_mappings(pid)
        self.assertEqual(len(mappings), 1)
        self.assertEqual(mappings[0]["mappingId"], mapping["mappingId"])
        self.assertEqual(mappings[0]["screeningRowId"], "row-chain")
        self.assertEqual(mappings[0]["reportId"], "REP-CHAIN")
        self.assertEqual(mappings[0]["documentId"], doc_id)

        stored_job = self.api("GET", f"/api/fulltext/jobs/{job['jobId']}?projectId={pid}")
        self.assertEqual(stored_job["status"], "completed")
        self.assertEqual(stored_job["indexStatus"], "completed")
        self.assertEqual(stored_job["items"][0]["documentId"], doc_id)
        job_list = self.api("GET", f"/api/fulltext/jobs?projectId={pid}")
        self.assertEqual([entry["jobId"] for entry in job_list["jobs"]], [job["jobId"]])

        docs = self.api("GET", f"/api/projects/{pid}/documents")
        self.assertEqual([doc["documentId"] for doc in docs], [doc_id])
        page2 = self.api("GET", f"/api/documents/{doc_id}/pages/2?projectId={pid}")
        self.assertIn(MAIN_PHRASE, page2["textContent"])

        search = self._search(pid)
        self.assertTrue(search["chunks"], search)
        top = search["chunks"][0]
        self.assertEqual(top["documentId"], doc_id)
        self.assertEqual(top["pageNumber"], 2)
        self.assertEqual(top["reportId"], "REP-CHAIN")
        self.assertEqual(self._counts(pid), counts)


# ---------------------------------------------------------------------------
# P4.6 n8n callback auth/idempotency and scheduled sync safety
# ---------------------------------------------------------------------------
class P46CallbackAndScheduleTests(P4IntegrationBase):
    def test_502_after_finalize_preserves_item_failure_but_gateway_failure_raises(self):
        from urllib.error import HTTPError

        row = self.make_row("row-none", "R00", "Missing PDF", "")
        pid = self.create_project("No open source", [row])["id"]

        def webhook(request, **kwargs):
            job_id = json.loads(request.data)["jobId"]
            if finalize:
                jobs = self.server.fulltext_jobs
                item = self.server.fulltext_store.get_job(job_id, pid)["items"][0]
                jobs.process_item(job_id, item["itemId"], pid)
                jobs.finalize_job(job_id, pid)
            raise HTTPError(request.full_url, 502, "Bad Gateway", {}, None)

        with patch.dict(os.environ, {"RESEARCHFLOW_WEBHOOK_TOKEN": TOKEN}), \
                patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = webhook
            finalize = True
            job = self.start_job(pid, [row["id"]], mode="n8n", allowOaDownload=True)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["items"][0]["errorCode"], "OA_NO_SOURCE")
            self.assertEqual(job["n8nStatus"], "finalized")
            self.assertNotEqual(job.get("errorCode"), "N8N_UNREACHABLE")
            finalize = False
            self.start_job(pid, [row["id"]], mode="n8n", expect=503)

    def prepare_callback_project(self):
        main_pdf = self.storage / "callback_main.pdf"
        main_pdf.write_bytes(build_main_pdf())
        self.seed_collection("COLAAAAA", "ResearchFlow")
        self.seed_zotero_item("ITEM0001", TARGET_TITLE, TARGET_DOI,
                              collection_key="COLAAAAA")
        self.seed_attachment("ITEM0001", "ATT00001", filename="callback_main.pdf",
                             path=main_pdf)
        row = self.make_row("row-cb", "REP-CB", TARGET_TITLE, TARGET_DOI)
        project = self.create_project("P4.6 回调与定时项目", [row])
        pid = project["id"]
        self.bind(pid, "COLAAAAA")
        return pid, row

    def test_callback_requires_token_and_repeated_callbacks_are_idempotent(self):
        pid, row = self.prepare_callback_project()
        item_payload = {
            "screeningRowId": row["id"],
            "reportId": row["reportId"],
            "title": row["title"],
            "doi": row["doi"],
        }
        job = self.server.fulltext_store.create_job(
            pid,
            items=[item_payload],
            options={
                "allowOaDownload": False,
                "autoIndex": True,
                "writebackEnabled": False,
                "writebackConfirmed": False,
                "includeExcluded": False,
                "checkLocal": True,
            },
            mode="n8n",
            project_version=self.server.store.get(pid)["revision"],
        )
        job_id = job["jobId"]
        item_id = job["items"][0]["itemId"]
        process_path = f"/api/fulltext/jobs/{job_id}/items/{item_id}/process"
        finalize_path = f"/api/fulltext/jobs/{job_id}/finalize"

        with patch.dict(os.environ, {"RESEARCHFLOW_WEBHOOK_TOKEN": TOKEN}):
            # Missing or wrong token -> 401 on both callbacks.
            self.api("POST", process_path, {"projectId": pid},
                     expect=401, code="UNAUTHORIZED")
            self.api("POST", process_path, {"projectId": pid},
                     headers={"X-ResearchFlow-Token": "wrong-token"},
                     expect=401, code="UNAUTHORIZED")
            self.api("POST", finalize_path, {"projectId": pid},
                     expect=401, code="UNAUTHORIZED")
            self.api("POST", finalize_path, {"projectId": pid},
                     headers={"X-ResearchFlow-Token": "wrong-token"},
                     expect=401, code="UNAUTHORIZED")
            self.assertEqual(self.api("GET", f"/api/projects/{pid}/documents"), [])
            self.assertEqual(self._counts(pid)["indexJobs"], 0)

            valid = {"X-ResearchFlow-Token": TOKEN}
            first = self.api("POST", process_path, {"projectId": pid}, headers=valid)
            self.assertEqual(first["overallStatus"], "completed", first)
            doc_id = first["documentId"]
            self.assertTrue(doc_id)
            self.assertEqual(first["attempts"], 1)
            counts_after_process = self._counts(pid)
            self.assertEqual(counts_after_process["docs"], 1)
            self.assertEqual(counts_after_process["mappings"], 1)
            self.assertEqual(counts_after_process["links"], 1)

            # Repeated process callback: no duplicate document/mapping/attempt.
            repeated = self.api("POST", process_path, {"projectId": pid}, headers=valid)
            self.assertEqual(repeated["overallStatus"], "completed")
            self.assertEqual(repeated["documentId"], doc_id)
            self.assertEqual(repeated["attempts"], 1)
            self.assertEqual(self._counts(pid), counts_after_process)

            finalized = self.api("POST", finalize_path, {"projectId": pid}, headers=valid)
            self.assertTrue(finalized["finalized"])
            self.assertFalse(finalized["alreadyFinalized"])
            self.assertTrue(finalized["indexTriggered"])
            self.assertEqual(finalized["indexScope"], "project_incremental")
            self.assertEqual(finalized["indexStatus"], "completed")
            counts_after_index = self._counts(pid)
            self.assertEqual(counts_after_index["indexJobs"], 1)
            self.assertGreater(counts_after_index["chunks"], 0)
            self.assertEqual(counts_after_index["vectors"], counts_after_index["chunks"])

            # Repeated finalize callback: no duplicate indexing/slices.
            again = self.api("POST", finalize_path, {"projectId": pid}, headers=valid)
            self.assertTrue(again["finalized"])
            self.assertTrue(again["alreadyFinalized"])
            self.assertEqual(again["indexStatus"], "completed")
            self.assertEqual(self._counts(pid), counts_after_index)
            self.assertEqual(
                self.api("GET", f"/api/fulltext/jobs/{job_id}?projectId={pid}")["status"],
                "completed",
            )
            # Repeated process after finalize still respects terminal state.
            after_final = self.api("POST", process_path, {"projectId": pid}, headers=valid)
            self.assertEqual(after_final["documentId"], doc_id)
            self.assertEqual(self._counts(pid), counts_after_index)

    def _counts(self, pid):
        conn = sqlite3.connect(self.server.store.path)
        try:
            return {
                "docs": conn.execute(
                    "SELECT COUNT(*) FROM documents WHERE project_id=?", (pid,)
                ).fetchone()[0],
                "chunks": conn.execute(
                    "SELECT COUNT(*) FROM document_chunks WHERE project_id=?", (pid,)
                ).fetchone()[0],
                "vectors": conn.execute(
                    "SELECT COUNT(*) FROM knowledge_chunk_vectors WHERE project_id=?", (pid,)
                ).fetchone()[0],
                "indexJobs": conn.execute(
                    "SELECT COUNT(*) FROM knowledge_index_jobs WHERE project_id=?", (pid,)
                ).fetchone()[0],
                "mappings": conn.execute(
                    "SELECT COUNT(*) FROM fulltext_mappings WHERE project_id=?", (pid,)
                ).fetchone()[0],
                "links": conn.execute(
                    "SELECT COUNT(*) FROM document_links WHERE project_id=?", (pid,)
                ).fetchone()[0],
                "writebacks": conn.execute(
                    "SELECT COUNT(*) FROM fulltext_writeback_records WHERE project_id=?",
                    (pid,),
                ).fetchone()[0],
            }
        finally:
            conn.close()

    def test_schedule_default_disabled_no_auth_skips_writeback_and_disable(self):
        pid, row = self.prepare_callback_project()
        self.assertEqual(self.api("GET", f"/api/fulltext/schedules?projectId={pid}"),
                         {"schedules": []})

        default = self.api("POST", "/api/fulltext/schedules", {"projectId": pid})
        self.assertFalse(default["enabled"])
        self.assertIsNone(default["nextRunAt"])
        self.assertFalse(default["allowOaDownload"])
        self.assertFalse(default["allowWriteback"])
        schedule_id = default["scheduleId"]
        self.assertEqual(self.server.fulltext_store.due_schedules(), [])
        self.assertEqual(
            self.server.fulltext_jobs.run_due_schedules(run_async=False), [],
        )

        enabled = self.api("POST", "/api/fulltext/schedules", {
            "projectId": pid,
            "scheduleId": schedule_id,
            "enabled": True,
            "collectionKey": "COLAAAAA",
            "intervalMinutes": 60,
            "checkLocal": True,
            "allowOaDownload": False,
            "allowWriteback": True,
            "autoIndex": True,
        })
        self.assertTrue(enabled["enabled"])
        self.assertTrue(enabled["allowWriteback"])
        self.assertFalse(enabled["running"])
        self.assertIsNotNone(enabled["nextRunAt"])
        # No Zotero write authorization exists in memory.
        self.assertFalse(
            self.server.zotero_client.get_write_key_state(SERVER_ID)["authorized"],
        )
        self.mock.requests.clear()

        results = self.server.fulltext_jobs.run_due_schedules(run_async=False)
        self.assertEqual(len(results), 1, results)
        result = results[0]
        self.assertEqual(result["projectId"], pid)
        self.assertEqual(result["scheduleId"], schedule_id)
        self.assertIn("writeback", result["skippedSteps"])
        self.assertTrue(any("ZOTERO_WRITE_REQUIRED" in reason
                            for reason in result["reasons"]))
        self.assertTrue(result.get("jobId"))
        self.assertEqual(result["status"], "completed")

        job = self.api("GET", f"/api/fulltext/jobs/{result['jobId']}?projectId={pid}")
        self.assertFalse(job["options"]["writebackEnabled"])
        self.assertEqual(job["items"][0]["overallStatus"], "completed")
        self.assertEqual(job["items"][0]["source"], "zotero_local")
        self.assertNotEqual(job["items"][0]["writebackStatus"], "completed")
        counts = self._counts(pid)
        self.assertEqual(counts["docs"], 1)
        self.assertEqual(counts["writebacks"], 0)
        # Without authorization, the schedule performed only read-only Zotero calls.
        self.assertTrue(self.mock.requests)
        self.assertTrue(all(request["method"] == "GET"
                            for request in self.mock.requests))

        schedule = self.api("GET", f"/api/fulltext/schedules?projectId={pid}")["schedules"][0]
        self.assertEqual(schedule["lastJobId"], result["jobId"])
        self.assertIsNotNone(schedule["lastRunAt"])
        self.assertFalse(schedule["running"])
        self.assertIn("ZOTERO_WRITE_REQUIRED", schedule["lastError"] or "")

        disabled = self.api("POST", "/api/fulltext/schedules", {
            "projectId": pid, "scheduleId": schedule_id, "enabled": False,
        })
        self.assertFalse(disabled["enabled"])
        self.assertIsNone(disabled["nextRunAt"])
        self.assertEqual(
            self.server.fulltext_jobs.run_due_schedules(run_async=False), [],
        )

    def test_schedule_lock_prevents_concurrent_runs(self):
        pid, row = self.prepare_callback_project()
        schedule = self.api("POST", "/api/fulltext/schedules", {
            "projectId": pid,
            "enabled": True,
            "collectionKey": "COLAAAAA",
            "intervalMinutes": 60,
            "checkLocal": True,
            "allowOaDownload": False,
            "allowWriteback": False,
            "autoIndex": False,
            "nextRunAt": "2000-01-01T00:00:00+00:00",
        })
        schedule_id = schedule["scheduleId"]
        store = self.server.fulltext_store
        due_ids = [entry["scheduleId"] for entry in store.due_schedules()]
        self.assertIn(schedule_id, due_ids)

        self.assertTrue(store.try_acquire_schedule_lock(schedule_id, pid))
        self.assertFalse(store.try_acquire_schedule_lock(schedule_id, pid))
        self.assertTrue(store.get_schedule(schedule_id, pid)["running"])
        due_while_locked = [entry["scheduleId"] for entry in store.due_schedules()]
        self.assertNotIn(schedule_id, due_while_locked)
        # A concurrent scheduler tick must not start another run.
        self.assertEqual(
            self.server.fulltext_jobs.run_due_schedules(run_async=False), [],
        )
        self.assertEqual(self.api("GET", f"/api/fulltext/jobs?projectId={pid}")["jobs"], [])

        self.assertTrue(store.release_schedule_lock(schedule_id, pid))
        self.assertFalse(store.get_schedule(schedule_id, pid)["running"])
        self.assertIn(schedule_id, [entry["scheduleId"] for entry in store.due_schedules()])

        results = self.server.fulltext_jobs.run_due_schedules(run_async=False)
        self.assertEqual(len(results), 1, results)
        self.assertTrue(results[0]["jobId"])
        self.assertFalse(store.get_schedule(schedule_id, pid)["running"])
        self.assertEqual(
            store.get_schedule(schedule_id, pid)["lastJobId"], results[0]["jobId"],
        )


if __name__ == "__main__":
    unittest.main()
