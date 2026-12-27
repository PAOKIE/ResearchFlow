"""Offline P1 literature-search tests (synthetic data, local stubs, zero external calls).

The tests exercise the public search API and its supporting components:
pure normalization/merge helpers, OpenAlex/Crossref/RIS adapters, the
``/api/search/*`` HTTP endpoints, incremental import protection, search
strategy generation, and the dedicated SQLite tables.  Every outbound HTTP
call is either blocked by ``socket.create_connection`` or routed to a local
``ThreadingHTTPServer`` stub.
"""

from __future__ import annotations

import copy
import http.client
import inspect
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from urllib.parse import parse_qs, unquote, urlsplit

from tests.test_tasks import request as raw_request, serve as serve_workbench
from workbench.server import Handler
from workbench.services import paper_search, search_strategy, search_store


CLEAN_ENV = {
    "no_proxy": "*",
    "NO_PROXY": "*",
}
QUERY = "MEMS differential pressure sensor temperature compensation machine learning"
BATCH_ID = "S20261223-001"
BATCH_ID_2 = "S20261223-002"
TOKEN = "sk-local-p1-secret-do-not-leak"
ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")
REPORT_ID_PATTERN = re.compile(r"^R\d{4}$")

STRATEGY_FIELDS = {
    "objects", "methods", "scenarios", "metrics", "include", "exclude",
    "keywordsZh", "keywordsEn", "synonyms", "queryEn", "queryZh",
}
CANDIDATE_FIELDS = {
    "candidateId", "title", "authors", "year", "doi", "abstractText", "journal",
    "sourceDatabase", "sources", "sourceUrl", "retrievedAt", "batchId", "rawQuery",
    "sourceMap", "fulltextStatus", "hasAbstract", "abstractEnriched", "abstractStatus",
    "dedupeStatus", "dedupeKey", "matchedRecordId", "matchedReportId", "selected",
    "imported",
}
SOURCE_FIELDS = {
    "source", "query", "limit", "totalHits", "fetchedCount", "status",
    "errorCode", "error", "nextCursor", "rateLimitRemaining",
}
STATS_FIELDS = {
    "totalHits", "fetchedCount", "dedupedCount", "uniqueCount", "newCount",
    "existingMatchCount", "doiConflictCount", "missingAbstractCount",
    "enrichedAbstractCount", "screenableCount",
}
ABSTRACT_STATUSES = {"available", "enriched", "needs_abstract"}
DEDUPE_STATUSES = {"new", "merged_in_batch", "existing_project_match", "doi_conflict_kept"}
MANUAL_PROTECTED_FIELDS = (
    "abstract1", "abstract2", "abstractDecision", "full1", "full2", "fullDecision",
    "reason", "notes", "studyId", "retrieval",
)


# ---------------------------------------------------------------------------
# Pure-helper resolution and call helpers
# ---------------------------------------------------------------------------

def resolve(module, *names):
    """Return the first public callable matching one of the contract aliases."""
    for name in names:
        candidate = getattr(module, name, None)
        if callable(candidate):
            return candidate
    raise AssertionError(
        f"{module.__name__} 缺少契约公开函数，尝试过：{', '.join(names)}"
    )


_BASE_CONTEXT = {
    "batch_id": BATCH_ID,
    "batchId": BATCH_ID,
    "query": QUERY,
    "raw_query": QUERY,
    "rawQuery": QUERY,
    "retrieved_at": "2026-12-23T12:00:00+00:00",
    "retrievedAt": "2026-12-23T12:00:00+00:00",
}


def call_parser(fn, raw, **extra_context):
    """Call a parser/normalizer with the context keyword names it accepts."""
    context = {**_BASE_CONTEXT, **extra_context}
    params = inspect.signature(fn).parameters
    kwargs = {}
    for name, value in context.items():
        if name in params:
            kwargs[name] = value
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw:
        for name, value in context.items():
            kwargs.setdefault(name, value)
    required = [
        p for p in list(params.values())[1:]
        if p.default is p.empty
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    ]
    if required:
        first = required[0].name
        if first in ("context", "meta", "metadata", "options") and first not in kwargs:
            kwargs[first] = context
    return fn(raw, **kwargs)


def _unwrap_single(result):
    if isinstance(result, list):
        if len(result) != 1:
            return None
        return result[0]
    if isinstance(result, dict):
        if "title" in result or "candidateId" in result or "candidate_id" in result:
            return result
        for key in ("candidate", "results", "candidates", "items"):
            value = result.get(key)
            if isinstance(value, list) and len(value) == 1:
                return value[0]
    return None


def _parse_single(fn, payloads, context):
    last_error = None
    for raw in payloads:
        try:
            result = call_parser(fn, raw, **context)
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            last_error = exc
            continue
        candidate = _unwrap_single(result)
        if candidate is not None:
            return candidate
    if last_error is not None:
        raise last_error
    raise AssertionError(f"无法从 {fn.__name__} 得到单条标准化候选")


def normalize_openalex(work):
    fn = resolve(
        paper_search,
        "normalize_openalex_work", "normalize_openalex", "parse_openalex_work",
        "parse_openalex", "normalize_openalex_record", "openalex_to_candidate",
        "parse_openalex_response", "normalize_openalex_response",
        "_normalize_openalex_work",
    )
    wrapped = {"meta": {"count": 1, "page": 1, "per_page": 1}, "results": [work]}
    return _parse_single(
        fn,
        [work, wrapped],
        {"source": "openalex", "source_database": "openalex", "database": "openalex"},
    )


def parse_crossref(item):
    fn = resolve(
        paper_search,
        "parse_crossref_work", "parse_crossref_item", "normalize_crossref_work",
        "normalize_crossref", "normalize_crossref_record", "crossref_to_candidate",
        "parse_crossref", "parse_crossref_response", "normalize_crossref_response",
        "_normalize_crossref_item",
    )
    wrapped = {"status": "ok", "message": {"total-results": 1, "items": [item]}}
    return _parse_single(
        fn,
        [item, wrapped],
        {"source": "crossref", "source_database": "crossref", "database": "crossref"},
    )


def parse_ris(text, **context):
    fn = resolve(paper_search, "parse_ris", "parse_ris_text", "parse_ris_records")
    return call_parser(fn, text, source="ris", source_database="ris", database="ris", **context)


def doi_key(value):
    fn = resolve(paper_search, "doi_key", "normalize_doi", "extract_doi", "doi_key_of")
    return fn(value)


def reference_key(title, year):
    fn = resolve(paper_search, "reference_key")
    return fn(title, year)


def candidate_doi(record):
    return record.get("doi") or record.get("identifier") or ""


def candidate_abstract(record):
    value = record.get("abstractText")
    if value is None:
        value = record.get("abstract") or ""
    return value


def candidate_authors(record):
    value = record.get("authors", "")
    if isinstance(value, (list, tuple)):
        return "; ".join(str(part) for part in value)
    return value or ""


def candidate_source_url(record):
    for key in ("sourceUrl", "url", "source_url"):
        value = record.get(key)
        if value:
            return value
    return ""


def candidate_source_database(record):
    value = record.get("sourceDatabase") or record.get("source_database") or ""
    return str(value).lower()


def has_content(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(isinstance(item, str) and item.strip() for item in value)
    if isinstance(value, dict):
        return bool(value)
    return bool(value)


# ---------------------------------------------------------------------------
# Offline network guard and local HTTP stubs
# ---------------------------------------------------------------------------

_REAL_CREATE_CONNECTION = socket.create_connection


def guarded_create_connection(address, *args, **kwargs):
    host = address[0] if isinstance(address, (tuple, list)) else str(address)
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise AssertionError(f"测试禁止访问外部网络：{address}")
    return _REAL_CREATE_CONNECTION(address, *args, **kwargs)


class SimulatedTimeout(TimeoutError, urllib.error.URLError):
    """Mimics both socket timeout and urllib URLError without real waiting."""


class OutboundRouter:
    """Route known external hosts to local stub URLs and block everything else."""

    def __init__(self, hosts, faults=None):
        self.hosts = {str(host).lower(): base for host, base in hosts.items()}
        self.faults = dict(faults or {})
        self.attempts = {}
        self._real_open = None
        self._patcher = None

    def __enter__(self):
        self._real_open = urllib.request.OpenerDirector.open
        router = self

        def routed_open(opener_self, fullurl, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT):
            if isinstance(fullurl, urllib.request.Request):
                url = fullurl.full_url
            else:
                url = str(fullurl)
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            if host not in ("127.0.0.1", "localhost", "::1"):
                router.attempts[host] = router.attempts.get(host, 0) + 1
                count = router.attempts[host]
                if host in router.faults:
                    fault = router.faults[host]
                    if callable(fault):
                        fault = fault(count, url)
                    if isinstance(fault, BaseException):
                        raise fault
                if host not in router.hosts:
                    raise AssertionError(f"测试拦截到未注册的外部 HTTP 请求：{host}")
                base = urlsplit(router.hosts[host])
                new_url = f"{base.scheme}://{base.netloc}{parts.path}"
                if parts.query:
                    new_url += "?" + parts.query
                if isinstance(fullurl, urllib.request.Request):
                    fullurl.full_url = new_url
                    return router._real_open(opener_self, fullurl, data, timeout)
                return router._real_open(opener_self, new_url, data, timeout)
            return router._real_open(opener_self, fullurl, data, timeout)

        self._patcher = patch.object(urllib.request.OpenerDirector, "open", new=routed_open)
        self._patcher.start()
        return self

    def __exit__(self, *exc_info):
        if self._patcher is not None:
            self._patcher.stop()
        return False


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        body = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                body = raw
        headers = {key.lower(): value for key, value in self.headers.items()}
        self.server.requests.append({
            "method": self.command,
            "path": self.path,
            "headers": headers,
            "body": body,
            "raw": raw,
        })
        try:
            reply = self.server.responder(self.command, self.path, headers, body)
        except Exception as exc:  # Keep the stub alive and make test failures readable.
            reply = (500, {"stubError": f"{type(exc).__name__}: {exc}"})
        if reply is None:
            reply = (404, {"error": "not found"})
        extra_headers = {}
        if len(reply) == 3:
            status, payload, extra_headers = reply
        else:
            status, payload = reply
        extra_headers = dict(extra_headers or {})
        if isinstance(payload, (dict, list)):
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif isinstance(payload, str):
            data = payload.encode("utf-8")
            content_type = "text/plain; charset=utf-8"
        elif payload is None:
            data = b""
            content_type = "application/json"
        else:
            data = payload
            content_type = "application/json"
        delay = float(extra_headers.pop("X-Test-Delay", 0) or 0)
        if delay:
            time.sleep(delay)
        try:
            self.send_response(status)
            self.send_header("Content-Type", extra_headers.pop("Content-Type", content_type))
            self.send_header("Content-Length", str(len(data)))
            for key, value in extra_headers.items():
                self.send_header(key, value)
            self.end_headers()
            if data:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()


_STUB_REGISTRY = {}
_STUB_TRANSPORT_INSTALLED = False
_VIRTUAL_PORT = [18080]


def _install_stub_transport():
    global _STUB_TRANSPORT_INSTALLED
    if _STUB_TRANSPORT_INSTALLED:
        return
    original_connect = http.client.HTTPConnection.connect

    def connect(self):
        server = _STUB_REGISTRY.get((self.host, self.port))
        if server is not None:
            self.sock, peer = socket.socketpair()
            self.sock.settimeout(self.timeout)
            server.process_request(peer, (self.host, self.port))
            return
        original_connect(self)

    http.client.HTTPConnection.connect = connect
    _STUB_TRANSPORT_INSTALLED = True


def start_stub(testcase, responder):
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler, bind_and_activate=False)
    server.requests = []
    server.responder = responder
    try:
        server.server_bind()
        server.server_activate()
    except PermissionError:
        _install_stub_transport()
        _VIRTUAL_PORT[0] += 1
        port = _VIRTUAL_PORT[0]
        server.server_address = ("127.0.0.1", port)
        server.server_name = "127.0.0.1"
        server.server_port = port
        _STUB_REGISTRY[("127.0.0.1", port)] = server

        def stop_virtual():
            _STUB_REGISTRY.pop(("127.0.0.1", port), None)
            server.server_close()

        testcase.addCleanup(stop_virtual)
        return server, f"http://127.0.0.1:{port}"
    except OSError:
        server.server_close()
        raise

    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()

    def stop():
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()

    testcase.addCleanup(stop)
    return server, f"http://127.0.0.1:{server.server_port}"


# ---------------------------------------------------------------------------
# Synthetic OpenAlex / Crossref / RIS payload builders
# ---------------------------------------------------------------------------

def invert_abstract(text):
    index = {}
    for position, word in enumerate(text.split()):
        index.setdefault(word, []).append(position)
    return index


def oa_work(*, title, doi=None, year=2024, authors=("Alice Smith",), journal="Sensors Journal",
            abstract=None, inverted=None, external_id="W1001"):
    work = {
        "id": f"https://openalex.org/{external_id}",
        "title": title,
        "display_name": title,
        "publication_year": int(year),
        "authorships": [
            {"author": {"display_name": name}} for name in authors if name
        ],
    }
    if journal is not None:
        work["primary_location"] = {"source": {"display_name": journal}}
    if doi is not None:
        work["doi"] = doi if str(doi).startswith("http") else f"https://doi.org/{doi}"
    if inverted is not None:
        work["abstract_inverted_index"] = inverted
    elif abstract is not None:
        work["abstract_inverted_index"] = invert_abstract(abstract)
    return work


def openalex_search_payload(works, *, total=None, per_page=None):
    return {
        "meta": {
            "count": len(works) if total is None else total,
            "page": 1,
            "per_page": len(works) if per_page is None else per_page,
        },
        "results": list(works),
    }


def cr_item(*, title, doi=None, year=None, authors=(("Ada", "Lovelace"),),
            journal="Crossref Journal", abstract=None, published_print=None,
            issued=None, created="2019-01-01T00:00:00Z", url=None):
    item = {
        "title": [title] if isinstance(title, str) else list(title),
        "type": "journal-article",
    }
    if doi is not None:
        item["DOI"] = doi
    if journal is not None:
        item["container-title"] = [journal]
    if authors:
        author_objects = []
        for author in authors:
            if isinstance(author, dict):
                author_objects.append(dict(author))
            else:
                given, family = author
                obj = {}
                if given:
                    obj["given"] = given
                if family:
                    obj["family"] = family
                author_objects.append(obj)
        item["author"] = author_objects
    if abstract is not None:
        item["abstract"] = abstract
    if published_print is not None:
        item["published-print"] = {"date-parts": [[int(published_print)]]}
    if issued is not None:
        item["issued"] = {"date-parts": [[int(issued)]]}
    elif year is not None:
        item["issued"] = {"date-parts": [[int(year)]]}
    if created is not None:
        item["created"] = {"date-time": created}
    if url is not None:
        item["URL"] = url
    elif doi is not None:
        item["URL"] = f"https://doi.org/{doi}"
    return item


def crossref_search_payload(items, *, total=None):
    return {
        "status": "ok",
        "message-type": "work-list",
        "message": {
            "total-results": len(items) if total is None else total,
            "items": list(items),
        },
    }


def crossref_responder(items, *, total=None):
    payload = crossref_search_payload(items, total=total)

    def respond(method, path, headers, body):
        if method == "GET" and urlsplit(path).path.rstrip("/") == "/works":
            return 200, payload
        return 404, {"error": "not found"}

    return respond


def openalex_responder(works, *, total=None, details=None, details_status=None):
    search_payload = openalex_search_payload(works, total=total)

    def respond(method, path, headers, body):
        if method != "GET":
            return 405, {"error": "method not allowed"}
        parts = urlsplit(path)
        if parts.path.rstrip("/") == "/works":
            return 200, search_payload
        decoded = unquote(parts.path)
        if decoded.startswith("/works/"):
            tail = decoded[len("/works/"):]
            for key, work in (details or {}).items():
                if key in tail:
                    status = (details_status or {}).get(key, 200)
                    return status, work
            return 404, {"error": "work not found"}
        return 404, {"error": "not found"}

    return respond


def llm_responder(content=None, *, status=200, payload=None):
    def respond(method, path, headers, body):
        if status != 200:
            return status, payload if payload is not None else {"error": "llm failure"}
        return 200, {"choices": [{"message": {"content": content}}]}

    return respond


RIS_TEXT = """TY  - JOUR
TI  - Zotero Sensor Calibration
AU  - Alice Smith
A1  - Bob Jones
PY  - 2020
JO  - Sensors
DO  - 10.1000/ris.1
UR  - https://example.org/ris1
AB  - First RIS abstract.
ER  - 

TY  - JOUR
T1  - Zotero Continuation Study
AU  - Carol White
Y1  - 2019/05/01
T2  - Journal of Measurement
UR  - https://example.org/ris2
N2  - Second RIS abstract
  continued line.
ER  - 

TY  - JOUR
TI  - Zotero No ER Study
AU  - Dan Brown
PY  - 2018
DO  - 10.1000/ris.3
T2  - RIS Journal
AB  - Third abstract line one
  third line two.

TY  - JOUR
TI  - Zotero No Abstract Study
AU  - Eve Adams
PY  - 2017
DO  - 10.1000/ris.4
JO  - No Abstract Journal
"""


# ---------------------------------------------------------------------------
# Pure function tests
# ---------------------------------------------------------------------------

class OfflineTestCase(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, CLEAN_ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        guard = patch("socket.create_connection", side_effect=guarded_create_connection)
        guard.start()
        self.addCleanup(guard.stop)


class PaperSearchPureTests(OfflineTestCase):
    def test_restore_abstract_inverted_index(self):
        restore = resolve(
            paper_search,
            "reconstruct_openalex_abstract", "restore_abstract",
            "restore_abstract_text", "abstract_from_inverted_index",
            "reconstruct_abstract", "inverted_index_to_text",
        )
        self.assertEqual(restore({"world": [2], "Hello": [0], "dear": [1]}), "Hello dear world")
        self.assertEqual(
            restore({"sensor": [0, 3], "is": [1], "fast": [2]}),
            "sensor is fast sensor",
        )
        self.assertEqual(restore({"only": [0]}), "only")
        for invalid in (None, {}, [], "not-an-index", 42, {"word": "not-a-list"},
                        {"a": "bad"}):
            with self.subTest(invalid=invalid):
                self.assertEqual(restore(invalid), "")

    def test_openalex_record_normalization(self):
        work = {
            "id": "https://openalex.org/W1001",
            "doi": "https://doi.org/10.1000/OA.1",
            "title": "OpenAlex Sensor Study",
            "publication_year": 2024,
            "authorships": [
                {"author": {"display_name": "Alice Smith"}},
                {"author": {"display_name": "Bob Jones"}},
            ],
            "primary_location": {"source": {"display_name": "Sensors Journal"}},
            "abstract_inverted_index": {
                "This": [0], "paper": [1], "tests": [2], "sensors": [3],
                "in": [4], "detail": [5],
            },
        }
        candidate = normalize_openalex(work)
        self.assertIsInstance(candidate, dict)
        self.assertRegex(candidate["candidateId"], ID_PATTERN)
        self.assertEqual(candidate["title"], "OpenAlex Sensor Study")
        self.assertEqual(candidate["authors"], "Alice Smith; Bob Jones")
        self.assertEqual(candidate["year"], "2024")
        self.assertEqual(candidate["doi"], "10.1000/oa.1")
        self.assertEqual(candidate["abstractText"], "This paper tests sensors in detail")
        self.assertEqual(candidate["journal"], "Sensors Journal")
        self.assertEqual(candidate["sourceDatabase"], "openalex")
        self.assertEqual(candidate["sources"], ["openalex"])
        self.assertIn("openalex", candidate["sourceMap"])
        source_entry = candidate["sourceMap"]["openalex"]
        self.assertIsInstance(source_entry, dict)
        self.assertIn("W1001", json.dumps(source_entry, ensure_ascii=False))
        self.assertTrue(candidate["hasAbstract"])
        self.assertFalse(candidate["abstractEnriched"])
        self.assertEqual(candidate["abstractStatus"], "available")
        self.assertEqual(candidate["dedupeStatus"], "new")
        self.assertEqual(candidate["fulltextStatus"], "待获取")
        self.assertTrue(candidate["selected"])
        self.assertFalse(candidate["imported"])
        self.assertIsNone(candidate["matchedRecordId"])
        self.assertIsNone(candidate["matchedReportId"])
        self.assertTrue(candidate["sourceUrl"])
        self.assertTrue(candidate["retrievedAt"])
        self.assertIsInstance(candidate["batchId"], str)
        self.assertIsInstance(candidate["rawQuery"], str)

    def test_crossref_xml_abstract_authors_and_year_fallbacks(self):
        full = {
            "DOI": "10.1000/CR.1",
            "title": ["Crossref Study"],
            "author": [
                {"given": "Ada", "family": "Lovelace"},
                {"given": "Grace", "family": "Hopper"},
                {"family": "NoGiven"},
            ],
            "published-print": {"date-parts": [[2020, 3, 1]]},
            "container-title": ["Journal of Sensing"],
            "abstract": (
                "<jats:p>A <jats:italic>fast</jats:italic> sensor.</jats:p> "
                "<jats:p>Second   line.</jats:p>"
            ),
            "URL": "https://doi.org/10.1000/CR.1",
        }
        candidate = parse_crossref(copy.deepcopy(full))
        self.assertRegex(candidate["candidateId"], ID_PATTERN)
        self.assertEqual(candidate["title"], "Crossref Study")
        self.assertEqual(candidate["authors"], "Ada Lovelace; Grace Hopper; NoGiven")
        self.assertEqual(candidate["year"], "2020")
        self.assertEqual(candidate["doi"], "10.1000/cr.1")
        self.assertEqual(candidate["abstractText"], "A fast sensor. Second line.")
        self.assertEqual(candidate["journal"], "Journal of Sensing")
        self.assertEqual(candidate["sourceDatabase"], "crossref")
        self.assertEqual(candidate["sources"], ["crossref"])
        self.assertIn("crossref", candidate["sourceMap"])
        self.assertIn("10.1000/cr.1", candidate_source_url(candidate).lower())
        self.assertTrue(candidate["hasAbstract"])
        self.assertFalse(candidate["abstractEnriched"])
        self.assertEqual(candidate["abstractStatus"], "available")
        self.assertEqual(candidate["dedupeStatus"], "new")
        self.assertEqual(candidate["fulltextStatus"], "待获取")

        # Year fallback chain: published-print -> issued -> created.
        issued_only = copy.deepcopy(full)
        issued_only.pop("published-print")
        issued_only.pop("URL", None)
        issued_only["issued"] = {"date-parts": [[2021, 5, 1]]}
        issued_only["created"] = {"date-time": "2018-02-03T04:05:06Z"}
        self.assertEqual(parse_crossref(issued_only)["year"], "2021")

        created_only = copy.deepcopy(full)
        created_only.pop("published-print")
        created_only["created"] = {"date-time": "2018-02-03T04:05:06Z"}
        self.assertEqual(parse_crossref(created_only)["year"], "2018")

        no_year = copy.deepcopy(full)
        no_year.pop("published-print")
        no_year["created"] = None
        self.assertEqual(parse_crossref(no_year)["year"], "")

        missing = copy.deepcopy(full)
        missing.pop("abstract")
        missing["DOI"] = "10.1000/CR.NOABS"
        missing["title"] = ["Crossref Missing Abstract"]
        parsed = parse_crossref(missing)
        self.assertEqual(parsed["abstractText"], "")
        self.assertFalse(parsed["hasAbstract"])
        self.assertFalse(parsed["abstractEnriched"])
        self.assertEqual(parsed["abstractStatus"], "needs_abstract")
        self.assertEqual(parsed["doi"], "10.1000/cr.noabs")

    def test_ris_parsing_multiple_records_and_missing_er(self):
        records = parse_ris(RIS_TEXT, batch_id=BATCH_ID, query=QUERY)
        self.assertIsInstance(records, list)
        self.assertEqual(len(records), 4, records)
        by_title = {record.get("title"): record for record in records}
        self.assertEqual(set(by_title), {
            "Zotero Sensor Calibration", "Zotero Continuation Study",
            "Zotero No ER Study", "Zotero No Abstract Study",
        })

        first = by_title["Zotero Sensor Calibration"]
        self.assertEqual(candidate_authors(first), "Alice Smith; Bob Jones")
        self.assertEqual(first.get("year"), "2020")
        self.assertEqual(doi_key(candidate_doi(first)), "10.1000/ris.1")
        self.assertEqual(candidate_source_url(first), "https://example.org/ris1")
        self.assertEqual(first.get("journal"), "Sensors")
        self.assertEqual(candidate_abstract(first), "First RIS abstract.")
        self.assertEqual(candidate_source_database(first), "ris")
        self.assertTrue(first["hasAbstract"])
        self.assertEqual(first["abstractStatus"], "available")

        second = by_title["Zotero Continuation Study"]
        self.assertEqual(candidate_authors(second), "Carol White")
        self.assertEqual(second.get("year"), "2019")
        self.assertEqual(doi_key(candidate_doi(second)), "")
        self.assertEqual(candidate_source_url(second), "https://example.org/ris2")
        self.assertEqual(second.get("journal"), "Journal of Measurement")
        self.assertEqual(
            candidate_abstract(second), "Second RIS abstract continued line.",
        )

        third = by_title["Zotero No ER Study"]
        self.assertEqual(candidate_authors(third), "Dan Brown")
        self.assertEqual(third.get("year"), "2018")
        self.assertEqual(doi_key(candidate_doi(third)), "10.1000/ris.3")
        self.assertEqual(third.get("journal"), "RIS Journal")
        self.assertEqual(
            candidate_abstract(third), "Third abstract line one third line two.",
        )

        fourth = by_title["Zotero No Abstract Study"]
        self.assertFalse(fourth["hasAbstract"])
        self.assertEqual(fourth["abstractStatus"], "needs_abstract")
        self.assertEqual(candidate_abstract(fourth), "")

    def test_doi_key_normalization(self):
        cases = [
            ("https://doi.org/10.1000/XYZ.123", "10.1000/xyz.123"),
            ("http://dx.doi.org/10.1000/AbC", "10.1000/abc"),
            ("HTTPS://DOI.ORG/10.1000/UPPER", "10.1000/upper"),
            ("doi:10.1234/ABC.", "10.1234/abc"),
            ("DOI: 10.1234/abc,", "10.1234/abc"),
            (" 10.5555/UPPER  ", "10.5555/upper"),
            ("10.1000/trailing.", "10.1000/trailing"),
            ("10.1000/trailing,", "10.1000/trailing"),
            ("10.1000/trailing;", "10.1000/trailing"),
            ("10.1000/trail).", "10.1000/trail"),
            ("10.1000/with?query=1", "10.1000/with"),
            ("10.1000/with#frag", "10.1000/with"),
            ("See 10.9999/MixedCase.", "10.9999/mixedcase"),
            ("", ""),
            (None, ""),
            ("no doi here", ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(doi_key(raw), expected)

    def test_run_paper_search_returns_partial_and_retries_directly(self):
        run_paper_search = resolve(paper_search, "run_paper_search")
        oa = start_stub(self, lambda method, path, headers, body: (
            500, {"error": "synthetic outage"},
        ))
        cr = start_stub(self, crossref_responder([
            cr_item(title="Direct Crossref Result", doi="10.1000/direct.1", year=2024,
                    abstract="Direct abstract."),
        ]))
        waits = []
        result = run_paper_search(
            QUERY, sources=["openalex", "crossref"], limit_per_source=5,
            openalex_base=oa[1], crossref_base=cr[1], sleeper=waits.append,
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(oa[0].requests), 3)  # max_retries=2 means 3 bounded attempts
        self.assertEqual(len(waits), 2)
        self.assertTrue(all(waits))  # exponential backoff actually scheduled
        self.assertLess(waits[0], waits[1])
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(result["candidates"][0]["title"], "Direct Crossref Result")
        sources = {item["source"]: item for item in result["sources"]}
        self.assertEqual(sources["crossref"]["status"], "completed")
        self.assertEqual(sources["openalex"]["status"], "failed")
        self.assertTrue(sources["openalex"]["errorCode"])
        self.assertTrue(sources["openalex"]["error"])

        replies = [
            (429, {"error": "rate limited"}, {"Retry-After": "0"}),
            (200, openalex_search_payload([
                oa_work(external_id="W9001", title="Direct Retry Result",
                        doi="10.1000/direct.retry", year=2024, abstract="Retry abstract."),
            ]), {}),
        ]

        def retry_responder(method, path, headers, body):
            index = len(oa2[0].requests) - 1
            return replies[min(index, len(replies) - 1)]

        oa2 = start_stub(self, retry_responder)
        retry_waits = []
        retried = run_paper_search(
            QUERY, sources=["openalex"], limit_per_source=5,
            openalex_base=oa2[1], sleeper=retry_waits.append,
        )
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(len(oa2[0].requests), 2)
        self.assertEqual(len(retry_waits), 1)
        self.assertGreater(retry_waits[0], 0)
        self.assertEqual(retried["candidates"][0]["title"], "Direct Retry Result")

    def test_reference_key_normalization(self):
        self.assertEqual(
            reference_key("  ＭＥＭＳ   Pressure\nSensor  ", "2024"),
            "mems pressure sensor|2024",
        )
        self.assertEqual(reference_key("Sensor\u3000Study", "2023"), "sensor study|2023")
        self.assertEqual(reference_key("ＡＢＣ（１２３）", "2020"), "abc(123)|2020")
        self.assertEqual(reference_key("", ""), "|")
        self.assertEqual(reference_key("Title", ""), "title|")


# ---------------------------------------------------------------------------
# HTTP end-to-end test helpers
# ---------------------------------------------------------------------------

class SearchApiTestCase(OfflineTestCase):
    def setUp(self):
        super().setUp()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        logs = patch.object(Handler, "log_message", lambda *args, **kwargs: None)
        logs.start()
        self.addCleanup(logs.stop)
        manager = serve_workbench(self.directory)
        self.server = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)

    def api(self, method, path, data=None, expected=200, headers=None):
        status, body = raw_request(self.server, method, path, data, headers=headers)
        self.assertEqual(status, expected, body)
        return body

    def any_status(self, method, path, data=None):
        return raw_request(self.server, method, path, data)

    def create_project(self, *, screening=None, plan=None, searches=None):
        payload = {
            "title": "P1 合成检索项目",
            "plan": plan if plan is not None else {
                "question": QUERY, "include": "实验研究", "exclude": "综述",
            },
            "screening": screening if screening is not None else [],
            "searches": searches if searches is not None else [],
        }
        return self.api("POST", "/api/projects", payload, expected=201)

    def get_project(self, project_id):
        return self.api("GET", f"/api/projects/{project_id}")

    def run_payload(self, project_id, **overrides):
        payload = {
            "projectId": project_id,
            "query": QUERY,
            "sources": ["openalex", "crossref"],
            "limitPerSource": 5,
            "yearFrom": 2015,
            "yearTo": 2026,
            "enrichMissingAbstracts": False,
        }
        payload.update(overrides)
        return payload

    def run_search(self, project_id, **overrides):
        return self.api("POST", "/api/search/run", self.run_payload(project_id, **overrides))

    def assert_candidate_contract(self, candidate):
        missing = CANDIDATE_FIELDS - set(candidate)
        self.assertFalse(missing, f"候选缺少字段：{sorted(missing)}；实际字段：{sorted(candidate)}")
        self.assertRegex(candidate["candidateId"], ID_PATTERN)
        for field in ("title", "authors", "year", "doi", "abstractText", "journal",
                      "sourceDatabase", "sourceUrl", "retrievedAt", "batchId",
                      "rawQuery", "fulltextStatus", "dedupeKey"):
            self.assertIsInstance(candidate[field], str, field)
        self.assertIsInstance(candidate["sources"], list)
        self.assertTrue(all(isinstance(item, str) for item in candidate["sources"]))
        self.assertIsInstance(candidate["sourceMap"], dict)
        self.assertIsInstance(candidate["hasAbstract"], bool)
        self.assertIsInstance(candidate["abstractEnriched"], bool)
        self.assertIsInstance(candidate["selected"], bool)
        self.assertIsInstance(candidate["imported"], bool)
        self.assertIn(candidate["abstractStatus"], ABSTRACT_STATUSES)
        self.assertIn(candidate["dedupeStatus"], DEDUPE_STATUSES)
        self.assertTrue(candidate["matchedRecordId"] is None or isinstance(candidate["matchedRecordId"], str))
        self.assertTrue(candidate["matchedReportId"] is None or isinstance(candidate["matchedReportId"], str))

    def assert_stats_contract(self, stats):
        missing = STATS_FIELDS - set(stats)
        self.assertFalse(missing, f"stats 缺少字段：{sorted(missing)}")
        for field in STATS_FIELDS:
            value = stats[field]
            self.assertIsInstance(value, int, field)
            self.assertNotIsInstance(value, bool, field)
            self.assertGreaterEqual(value, 0, field)

    def assert_source_contract(self, source, *, require_rate_limit=True):
        required = SOURCE_FIELDS if require_rate_limit else SOURCE_FIELDS - {"rateLimitRemaining"}
        missing = required - set(source)
        self.assertFalse(missing, f"source 缺少字段：{sorted(missing)}")
        self.assertIn(source["status"], {"completed", "failed"})
        self.assertIsInstance(source["query"], str)
        self.assertIsInstance(source["limit"], int)
        self.assertIsInstance(source["fetchedCount"], int)
        self.assertTrue(source["totalHits"] is None or isinstance(source["totalHits"], int))


# ---------------------------------------------------------------------------
# Run / dedupe / retry / enrichment / limit tests
# ---------------------------------------------------------------------------

class SearchRunTests(SearchApiTestCase):
    def test_doi_conflict_is_never_merged_and_equal_doi_is_merged(self):
        project = self.create_project()
        oa = start_stub(self, openalex_responder([
            oa_work(
                external_id="W2001", title="Strict Conflict Study", doi="10.1000/conflict.a",
                year=2024, abstract="OA conflict abstract", authors=("OA Author",),
                journal="OA Journal",
            ),
            oa_work(
                external_id="W2002", title="Equal DOI Study", doi="10.1000/equal.1",
                year=2023, abstract="OpenAlex primary abstract",
                authors=("OA Primary Author",), journal="OA Primary Journal",
            ),
        ]))
        cr = start_stub(self, crossref_responder([
            cr_item(
                title="Strict Conflict Study", doi="10.1000/conflict.b", year=2024,
                abstract="CR conflict abstract", authors=(("CR", "Author"),),
                journal="CR Journal",
            ),
            cr_item(
                title="Equal DOI Study", doi="10.1000/EQUAL.1", year=2023,
                abstract="Crossref different abstract", authors=(("CR", "Author"),),
                journal="CR Journal",
            ),
        ]))
        with OutboundRouter({"api.openalex.org": oa[1], "api.crossref.org": cr[1]}):
            body = self.run_search(
                project["id"], batchId=BATCH_ID, limitPerSource=5,
                sources=["openalex", "crossref"],
            )

        self.assertEqual(body["projectId"], project["id"])
        self.assertEqual(body["batchId"], BATCH_ID)
        self.assertEqual(body["status"], "completed")
        self.assert_stats_contract(body["stats"])
        self.assertEqual({item["source"] for item in body["sources"]}, {"openalex", "crossref"})
        for source in body["sources"]:
            self.assert_source_contract(source)
            self.assertEqual(source["status"], "completed")
            self.assertEqual(source["fetchedCount"], 2)
        self.assertEqual(body["stats"]["fetchedCount"], 4)
        self.assertEqual(body["stats"]["uniqueCount"], 3)
        self.assertEqual(body["stats"]["dedupedCount"], 1)
        self.assertEqual(body["stats"]["doiConflictCount"], 1)

        candidates = body["candidates"]
        self.assertEqual(len(candidates), 3)
        for candidate in candidates:
            self.assert_candidate_contract(candidate)
            self.assertFalse(candidate["imported"])
            self.assertEqual(candidate["batchId"], BATCH_ID)
            self.assertEqual(candidate["rawQuery"], QUERY)

        by_doi = {doi_key(candidate["doi"]): candidate for candidate in candidates}
        self.assertEqual(set(by_doi), {
            "10.1000/conflict.a", "10.1000/conflict.b", "10.1000/equal.1",
        })

        conflict_a = by_doi["10.1000/conflict.a"]
        conflict_b = by_doi["10.1000/conflict.b"]
        self.assertEqual(conflict_a["title"], "Strict Conflict Study")
        self.assertEqual(conflict_b["title"], "Strict Conflict Study")
        self.assertEqual(conflict_a["sources"], ["openalex"])
        self.assertEqual(conflict_b["sources"], ["crossref"])
        self.assertIn("doi_conflict_kept", {conflict_a["dedupeStatus"], conflict_b["dedupeStatus"]})

        equal = by_doi["10.1000/equal.1"]
        self.assertEqual(equal["sources"], ["openalex", "crossref"])
        self.assertEqual(set(equal["sourceMap"]), {"openalex", "crossref"})
        self.assertEqual(equal["dedupeStatus"], "merged_in_batch")
        # First non-empty values must be preserved, never overwritten by later sources.
        self.assertEqual(equal["abstractText"], "OpenAlex primary abstract")
        self.assertEqual(equal["journal"], "OA Primary Journal")
        self.assertEqual(equal["authors"], "OA Primary Author")
        self.assertTrue(equal["hasAbstract"])
        self.assertEqual(equal["abstractStatus"], "available")
        self.assertEqual(equal["sourceDatabase"], "openalex")

    def test_missing_doi_merges_by_title_year_and_fills_doi(self):
        project = self.create_project()
        oa = start_stub(self, openalex_responder([
            oa_work(
                external_id="W3001", title="  Fill  DOI Study ", doi="10.1000/fill.1",
                year=2023, abstract="OA fill abstract", authors=("OA Fill Author",),
                journal="OA Fill Journal",
            ),
            oa_work(
                external_id="W3002", title="Both Missing DOI Study", doi=None,
                year=2022, abstract="OA both missing abstract", authors=("OA Both Author",),
                journal="OA Both Journal",
            ),
            oa_work(
                external_id="W3003", title="Reverse Fill Study", doi=None,
                year=2021, abstract="OA reverse abstract", authors=("OA Reverse Author",),
                journal="OA Reverse Journal",
            ),
        ]))
        cr = start_stub(self, crossref_responder([
            cr_item(
                title="fill doi study", doi=None, year=2023,
                abstract="CR fill abstract", authors=(("CR", "Fill"),),
                journal="CR Fill Journal",
            ),
            cr_item(
                title="Both Missing DOI Study", doi=None, year=2022,
                abstract="CR both missing abstract", authors=(("CR", "Both"),),
                journal="CR Both Journal",
            ),
            cr_item(
                title="reverse fill study", doi="10.1000/fill.rev", year=2021,
                abstract="CR reverse abstract", authors=(("CR", "Reverse"),),
                journal="CR Reverse Journal",
            ),
        ]))
        with OutboundRouter({"api.openalex.org": oa[1], "api.crossref.org": cr[1]}):
            body = self.run_search(
                project["id"], batchId=BATCH_ID, limitPerSource=5,
                sources=["openalex", "crossref"],
            )

        self.assertEqual(body["status"], "completed")
        self.assert_stats_contract(body["stats"])
        self.assertEqual(body["stats"]["fetchedCount"], 6)
        self.assertEqual(body["stats"]["uniqueCount"], 3)
        self.assertEqual(body["stats"]["dedupedCount"], 3)
        self.assertEqual(body["stats"]["doiConflictCount"], 0)
        self.assertEqual(len(body["candidates"]), 3)
        for candidate in body["candidates"]:
            self.assert_candidate_contract(candidate)
            self.assertEqual(candidate["sources"], ["openalex", "crossref"])
            self.assertEqual(set(candidate["sourceMap"]), {"openalex", "crossref"})
            self.assertEqual(candidate["dedupeStatus"], "merged_in_batch")

        by_doi = {doi_key(candidate["doi"]): candidate for candidate in body["candidates"]}
        self.assertIn("10.1000/fill.1", by_doi)
        self.assertIn("10.1000/fill.rev", by_doi)
        self.assertIn("", by_doi)
        fill = by_doi["10.1000/fill.1"]
        self.assertEqual(fill["abstractText"], "OA fill abstract")
        self.assertEqual(fill["journal"], "OA Fill Journal")
        self.assertEqual(fill["authors"], "OA Fill Author")
        reverse = by_doi["10.1000/fill.rev"]
        self.assertEqual(reverse["abstractText"], "OA reverse abstract")
        both_missing = by_doi[""]
        self.assertEqual(both_missing["title"], "Both Missing DOI Study")
        self.assertEqual(both_missing["abstractText"], "OA both missing abstract")

    def test_multi_source_batch_merge_fills_only_empty_fields(self):
        project = self.create_project()
        oa = start_stub(self, openalex_responder([
            oa_work(
                external_id="W4001", title="Multi Source Study", doi="10.1000/multi.1",
                year=2024, abstract=None, authors=(), journal=None,
            ),
        ]))
        cr = start_stub(self, crossref_responder([
            cr_item(
                title="Multi Source Study", doi="10.1000/MULTI.1", year=2024,
                abstract="Crossref abstract text.", authors=(("Ada", "Lovelace"),),
                journal="Crossref Journal",
            ),
        ]))
        ris_text = """TY  - JOUR
TI  - Multi Source Study
AU  - Ris Author
PY  - 2024
DO  - 10.1000/MULTI.1
JO  - RIS Journal
AB  - RIS abstract should not override.
ER  -
"""
        with OutboundRouter({"api.openalex.org": oa[1], "api.crossref.org": cr[1]}):
            body = self.run_search(
                project["id"], batchId=BATCH_ID, limitPerSource=5,
                sources=["openalex", "crossref", "ris"], risText=ris_text,
                risBatchLabel="Zotero-RIS",
            )

        self.assertEqual(body["status"], "completed")
        self.assert_stats_contract(body["stats"])
        self.assertEqual(body["stats"]["fetchedCount"], 3)
        self.assertEqual(body["stats"]["uniqueCount"], 1)
        self.assertEqual(body["stats"]["dedupedCount"], 2)
        self.assertEqual(body["stats"]["doiConflictCount"], 0)
        self.assertEqual(len(body["candidates"]), 1)
        self.assertEqual({item["source"] for item in body["sources"]}, {"openalex", "crossref", "ris"})
        for source in body["sources"]:
            self.assert_source_contract(source)
            self.assertEqual(source["status"], "completed")

        candidate = body["candidates"][0]
        self.assert_candidate_contract(candidate)
        self.assertEqual(candidate["title"], "Multi Source Study")
        self.assertEqual(candidate["doi"], "10.1000/multi.1")
        self.assertEqual(candidate["sources"], ["openalex", "crossref", "ris"])
        self.assertEqual(set(candidate["sourceMap"]), {"openalex", "crossref", "ris"})
        for source_name, entry in candidate["sourceMap"].items():
            self.assertIsInstance(entry, dict, source_name)
            missing = {"externalId", "url", "batchId", "query", "retrievedAt"} - set(entry)
            self.assertFalse(missing, f"{source_name} sourceMap 缺少字段：{sorted(missing)}")
        self.assertEqual(candidate["abstractText"], "Crossref abstract text.")
        self.assertEqual(candidate["journal"], "Crossref Journal")
        self.assertEqual(candidate["authors"], "Ada Lovelace")
        self.assertEqual(candidate["year"], "2024")
        self.assertEqual(candidate["dedupeStatus"], "merged_in_batch")
        self.assertTrue(candidate["hasAbstract"])
        self.assertFalse(candidate["abstractEnriched"])
        self.assertEqual(candidate["abstractStatus"], "available")
        self.assertEqual(candidate["fulltextStatus"], "待获取")
        self.assertTrue(candidate["selected"])
        self.assertFalse(candidate["imported"])
        self.assertEqual(candidate["batchId"], BATCH_ID)
        self.assertEqual(candidate["rawQuery"], QUERY)

    def test_partial_failure_keeps_crossref_and_reports_openalex_error(self):
        project = self.create_project()
        oa = start_stub(self, lambda method, path, headers, body: (
            500, {"error": "synthetic openalex outage"},
        ))
        cr = start_stub(self, crossref_responder([
            cr_item(
                title="Crossref Survives", doi="10.1000/cr.ok", year=2024,
                abstract="Crossref healthy abstract.",
            ),
        ]))

        with patch("time.sleep", lambda seconds: None):
            with OutboundRouter({"api.openalex.org": oa[1], "api.crossref.org": cr[1]}):
                body = self.run_search(
                    project["id"], batchId=BATCH_ID, limitPerSource=5,
                    sources=["openalex", "crossref"],
                )

        self.assertEqual(body["status"], "partial")
        self.assert_stats_contract(body["stats"])
        self.assertEqual(len(oa[0].requests), 3)  # initial request + max_retries=2
        self.assertEqual(len(body["candidates"]), 1)
        self.assert_candidate_contract(body["candidates"][0])
        self.assertEqual(doi_key(body["candidates"][0]["doi"]), "10.1000/cr.ok")
        self.assertEqual(body["candidates"][0]["title"], "Crossref Survives")

        sources = {item["source"]: item for item in body["sources"]}
        for source in body["sources"]:
            self.assert_source_contract(source)
        self.assertEqual(sources["crossref"]["status"], "completed")
        self.assertIsNone(sources["crossref"]["errorCode"])
        self.assertIsNone(sources["crossref"]["error"])
        self.assertEqual(sources["openalex"]["status"], "failed")
        self.assertTrue(sources["openalex"]["errorCode"])
        self.assertTrue(sources["openalex"]["error"])
        self.assertEqual(sources["openalex"]["fetchedCount"], 0)

        # Timeout path: openalex raises a temporary network timeout through the mock opener.
        router = OutboundRouter(
            {"api.crossref.org": cr[1]},
            faults={"api.openalex.org": lambda count, url: SimulatedTimeout("timed out")},
        )
        with patch("time.sleep", lambda seconds: None), router:
            timeout_body = self.run_search(
                project["id"], batchId=BATCH_ID_2, limitPerSource=5,
                sources=["openalex", "crossref"], query="timeout query",
            )
        self.assertEqual(timeout_body["status"], "partial")
        self.assertEqual(router.attempts.get("api.openalex.org"), 3)
        timeout_sources = {item["source"]: item for item in timeout_body["sources"]}
        self.assertEqual(timeout_sources["openalex"]["status"], "failed")
        self.assertTrue(timeout_sources["openalex"]["errorCode"])
        self.assertTrue(timeout_sources["openalex"]["error"])
        self.assertEqual(timeout_sources["crossref"]["status"], "completed")
        self.assertEqual(len(timeout_body["candidates"]), 1)

    def test_retry_on_429_then_200_succeeds_with_limited_backoff(self):
        project = self.create_project()
        work = oa_work(
            external_id="W5001", title="Retry Success Study", doi="10.1000/retry.1",
            year=2024, abstract="Retry abstract.",
        )
        replies = [
            (429, {"error": "rate limited"}, {
                "X-RateLimit-Limit": "10",
                "X-RateLimit-Remaining": "0",
                "Retry-After": "0",
            }),
            (200, openalex_search_payload([work]), {}),
        ]

        def responder(method, path, headers, body):
            index = len(oa[0].requests) - 1
            return replies[min(index, len(replies) - 1)]

        oa = start_stub(self, responder)
        waits = []
        with patch("time.sleep", side_effect=lambda seconds: waits.append(seconds)):
            with OutboundRouter({"api.openalex.org": oa[1]}):
                body = self.run_search(
                    project["id"], batchId=BATCH_ID, limitPerSource=5,
                    sources=["openalex"],
                )

        self.assertEqual(body["status"], "completed")
        self.assertEqual(len(oa[0].requests), 2)
        self.assertEqual(len(body["candidates"]), 1)
        self.assert_candidate_contract(body["candidates"][0])
        self.assertEqual(body["candidates"][0]["title"], "Retry Success Study")
        source = body["sources"][0]
        self.assert_source_contract(source)
        self.assertEqual(source["status"], "completed")
        self.assertEqual(source["fetchedCount"], 1)
        if waits:
            self.assertLess(max(waits), 30)

    def test_limit_per_source_is_clamped_to_1_through_50(self):
        project = self.create_project()
        cr = start_stub(self, crossref_responder([
            cr_item(title="Limit Study", doi="10.1000/limit.1", year=2024, abstract="Limit abstract."),
        ], total=42))
        oa = start_stub(self, openalex_responder([
            oa_work(external_id="W6001", title="Limit OA Study", doi="10.1000/limit.oa", year=2024,
                    abstract="Limit OA abstract."),
        ], total=77))

        with OutboundRouter({"api.openalex.org": oa[1], "api.crossref.org": cr[1]}):
            for requested, expected in ((0, 1), (-7, 1), (200, 50)):
                with self.subTest(requested=requested):
                    cr[0].requests.clear()
                    body = self.run_search(
                        project["id"], batchId=BATCH_ID, sources=["crossref"],
                        limitPerSource=requested, query=f"limit query {requested}",
                    )
                    self.assertEqual(body["status"], "completed")
                    self.assertEqual(body["sources"][0]["limit"], expected)
                    request_path = cr[0].requests[-1]["path"]
                    params = parse_qs(urlsplit(request_path).query)
                    self.assertEqual(params.get("rows"), [str(expected)])
                    self.assertEqual(params.get("query.bibliographic"), [f"limit query {requested}"])
                    self.assertIn(
                        "ResearchFlow/1.0",
                        cr[0].requests[-1]["headers"].get("user-agent", ""),
                    )

            # Default limitPerSource is 10.
            cr[0].requests.clear()
            payload = self.run_payload(project["id"], sources=["crossref"], query="default limit")
            payload.pop("limitPerSource")
            default_body = self.api("POST", "/api/search/run", payload)
            self.assertEqual(default_body["status"], "completed")
            self.assertEqual(default_body["sources"][0]["limit"], 10)
            default_params = parse_qs(urlsplit(cr[0].requests[-1]["path"]).query)
            self.assertEqual(default_params.get("rows"), ["10"])

            # OpenAlex uses per_page and also clamps small/negative values.
            oa[0].requests.clear()
            oa_body = self.run_search(
                project["id"], batchId=BATCH_ID_2, sources=["openalex"],
                limitPerSource=-3, query="openalex limit query",
            )
            self.assertEqual(oa_body["status"], "completed")
            self.assertEqual(oa_body["sources"][0]["limit"], 1)
            oa_params = parse_qs(urlsplit(oa[0].requests[-1]["path"]).query)
            self.assertEqual(oa_params.get("per_page"), ["1"])
            self.assertEqual(oa_params.get("search"), ["openalex limit query"])

    def test_enrich_missing_abstracts(self):
        project = self.create_project()
        cr = start_stub(self, crossref_responder([
            cr_item(title="Enrichable Study", doi="10.1000/enrich.1", year=2024, abstract=None),
            cr_item(title="Unavailable Abstract Study", doi="10.1000/unavailable.2", year=2023, abstract=None),
            cr_item(title="Available Abstract Study", doi="10.1000/hasabs.3", year=2022,
                    abstract="Original Crossref abstract."),
        ]))
        enriched_work = oa_work(
            external_id="W7001", title="Enrichable Study", doi="10.1000/enrich.1",
            year=2024, abstract="Restored abstract from OpenAlex.",
        )
        unavailable_work = oa_work(
            external_id="W7002", title="Unavailable Abstract Study", doi="10.1000/unavailable.2",
            year=2023, abstract=None,
        )
        oa = start_stub(self, openalex_responder(
            [], details={"10.1000/enrich.1": enriched_work, "10.1000/unavailable.2": unavailable_work},
        ))

        with OutboundRouter({"api.openalex.org": oa[1], "api.crossref.org": cr[1]}):
            # Enrichment off: no OpenAlex detail lookup should occur.
            no_enrich = self.run_search(
                project["id"], batchId=BATCH_ID, sources=["crossref"],
                limitPerSource=5, enrichMissingAbstracts=False,
            )
            self.assertEqual(no_enrich["status"], "completed")
            self.assertEqual(oa[0].requests, [])

            oa[0].requests.clear()
            body = self.run_search(
                project["id"], batchId=BATCH_ID_2, sources=["crossref"],
                limitPerSource=5, enrichMissingAbstracts=True,
            )

        self.assertEqual(body["status"], "completed")
        self.assert_stats_contract(body["stats"])
        self.assertEqual(body["stats"]["enrichedAbstractCount"], 1)
        self.assertEqual(len(body["candidates"]), 3)
        by_doi = {doi_key(candidate["doi"]): candidate for candidate in body["candidates"]}
        for candidate in body["candidates"]:
            self.assert_candidate_contract(candidate)

        enriched = by_doi["10.1000/enrich.1"]
        self.assertEqual(enriched["abstractText"], "Restored abstract from OpenAlex.")
        self.assertEqual(enriched["abstractStatus"], "enriched")
        self.assertTrue(enriched["abstractEnriched"])
        self.assertTrue(enriched["hasAbstract"])

        unavailable = by_doi["10.1000/unavailable.2"]
        self.assertEqual(unavailable["abstractText"], "")
        self.assertEqual(unavailable["abstractStatus"], "needs_abstract")
        self.assertFalse(unavailable["abstractEnriched"])
        self.assertFalse(unavailable["hasAbstract"])

        available = by_doi["10.1000/hasabs.3"]
        self.assertEqual(available["abstractText"], "Original Crossref abstract.")
        self.assertEqual(available["abstractStatus"], "available")
        self.assertFalse(available["abstractEnriched"])

        detail_paths = [unquote(item["path"]) for item in oa[0].requests]
        self.assertEqual(len(detail_paths), 2, detail_paths)
        self.assertTrue(any("10.1000/enrich.1" in path for path in detail_paths), detail_paths)
        self.assertTrue(any("10.1000/unavailable.2" in path for path in detail_paths), detail_paths)
        self.assertFalse(any("10.1000/hasabs.3" in path for path in detail_paths), detail_paths)

    def test_runs_list_detail_and_project_isolation(self):
        project_a = self.create_project()
        project_b = self.create_project()

        def responder_factory(label):
            def respond(method, path, headers, body):
                if method == "GET" and urlsplit(path).path.rstrip("/") == "/works":
                    return 200, crossref_search_payload([
                        cr_item(
                            title=f"{label} Study", doi=f"10.1000/{label.lower()}.1",
                            year=2024, abstract=f"{label} abstract.",
                        ),
                    ])
                return 404, {"error": "not found"}
            return respond

        stub_a = start_stub(self, responder_factory("ProjectA"))
        stub_b = start_stub(self, responder_factory("ProjectB"))
        with OutboundRouter({"api.crossref.org": stub_a[1]}):
            run_a1 = self.run_search(
                project_a["id"], batchId="S20261223-011", sources=["crossref"],
                limitPerSource=3, query="project A first query",
            )
            time.sleep(1.05)
            run_a2 = self.run_search(
                project_a["id"], batchId="S20261223-012", sources=["crossref"],
                limitPerSource=3, query="project A second query",
            )
        with OutboundRouter({"api.crossref.org": stub_b[1]}):
            run_b = self.run_search(
                project_b["id"], batchId="S20261223-021", sources=["crossref"],
                limitPerSource=3, query="project B query",
            )

        def extract_runs(payload):
            if isinstance(payload, list):
                return payload
            self.assertIsInstance(payload, dict, payload)
            for key in ("runs", "items", "searchRuns"):
                if isinstance(payload.get(key), list):
                    return payload[key]
            self.fail(f"无法从响应中找到 runs 列表：{payload}")

        list_a = extract_runs(self.api("GET", f"/api/search/runs?projectId={project_a['id']}"))
        list_b = extract_runs(self.api("GET", f"/api/search/runs?projectId={project_b['id']}"))
        self.assertEqual([item["runId"] for item in list_a], [run_a2["runId"], run_a1["runId"]])
        self.assertEqual([item["runId"] for item in list_b], [run_b["runId"]])
        self.assertTrue(all(item["projectId"] == project_a["id"] for item in list_a))
        self.assertTrue(all(item["projectId"] == project_b["id"] for item in list_b))
        self.assertNotIn(run_b["runId"], {item["runId"] for item in list_a})
        self.assertNotIn(run_a1["runId"], {item["runId"] for item in list_b})
        for item in list_a:
            self.assertIn("status", item)
            self.assertEqual(item["status"], "completed")
            self.assertTrue(item.get("batchId"))
            self.assertTrue(item.get("createdAt") or item.get("created_at"))

        detail_a = self.api("GET", f"/api/search/runs/{run_a2['runId']}")
        self.assertEqual(detail_a["runId"], run_a2["runId"])
        self.assertEqual(detail_a["projectId"], project_a["id"])
        self.assertEqual(detail_a["batchId"], "S20261223-012")
        self.assertEqual(detail_a["status"], "completed")
        self.assert_stats_contract(detail_a["stats"])
        self.assertTrue(detail_a["sources"])
        for source in detail_a["sources"]:
            self.assert_source_contract(source, require_rate_limit=False)
        self.assertEqual(len(detail_a["candidates"]), 1)
        self.assert_candidate_contract(detail_a["candidates"][0])
        self.assertEqual(detail_a["candidates"][0]["title"], "ProjectA Study")
        self.assertNotIn("ProjectB", json.dumps(detail_a, ensure_ascii=False))

        detail_b = self.api("GET", f"/api/search/runs/{run_b['runId']}")
        self.assertEqual(detail_b["runId"], run_b["runId"])
        self.assertEqual(detail_b["projectId"], project_b["id"])
        self.assertEqual(detail_b["candidates"][0]["title"], "ProjectB Study")
        self.assertNotIn("ProjectA", json.dumps(detail_b, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Incremental import and SearchStore tests
# ---------------------------------------------------------------------------

class SearchImportTests(SearchApiTestCase):
    def _manual_records(self):
        full = {
            "id": "manual-1",
            "reportId": "R0001",
            "title": "Existing Matching Study",
            "abstractText": "Original abstract must remain.",
            "identifier": "10.1000/existing.1",
            "year": "2022",
            "authors": "Original Author",
            "batch": "B001",
            "retrieval": "已获取",
            "abstract1": "纳入",
            "abstract2": "排除",
            "abstractDecision": "待定",
            "full1": "纳入",
            "full2": "排除",
            "fullDecision": "待定",
            "reason": "人工理由不可覆盖",
            "notes": "人工备注不可覆盖",
            "studyId": "STUDY-42",
        }
        empty = {
            "id": "manual-2",
            "reportId": "R0002",
            "title": "Existing Empty Abstract Study",
            "abstractText": "",
            "identifier": "",
            "year": "2021",
            "authors": "",
            "batch": "B001",
            "retrieval": "待获取",
            "abstract1": "纳入",
            "abstract2": "纳入",
            "abstractDecision": "纳入",
            "full1": "待定",
            "full2": "待定",
            "fullDecision": "待定",
            "reason": "保留理由",
            "notes": "保留备注",
            "studyId": "STUDY-7",
        }
        return full, empty

    def _run_import_fixture(self):
        full, empty = self._manual_records()
        existing_search = {
            "id": "search1",
            "batchId": "B001",
            "database": "PubMed",
            "platform": "旧平台",
            "date": "2026-01-01",
            "query": "旧检索式",
            "limits": "",
            "hits": "1",
            "export": "",
            "operator": "",
            "alert": "",
        }
        project = self.create_project(
            screening=[full, empty], searches=[existing_search],
        )

        oa = start_stub(self, openalex_responder([
            oa_work(
                external_id="W8001", title="Existing Matching Study",
                doi="https://doi.org/10.1000/EXISTING.1", year=2022,
                abstract="AI OpenAlex abstract must not overwrite.",
                authors=("AI OA Author",), journal="AI Journal",
            ),
        ]))
        cr = start_stub(self, crossref_responder([
            cr_item(
                title="Existing Empty Abstract Study", doi="10.1000/fill.empty",
                year=2021, abstract="Filled abstract from Crossref.",
                authors=(("Fill", "Author"),), journal="Fill Journal",
            ),
            cr_item(
                title="Existing Matching Study", doi="10.1000/conflict.9",
                year=2022, abstract="Conflicting DOI abstract.",
                authors=(("Conflict", "Author"),), journal="Conflict Journal",
            ),
            cr_item(
                title="Brand New Study", doi="10.1000/new.1",
                year=2024, abstract="New study abstract.",
                authors=(("New", "Author"),), journal="New Journal",
            ),
        ]))
        ris_text = """TY  - JOUR
TI  - RIS New Study
AU  - Ris Author
PY  - 2023
DO  - 10.1000/ris.new
JO  - RIS Journal
AB  - RIS new abstract.
ER  -
"""
        batch_id = "S20261223-010"
        with OutboundRouter({"api.openalex.org": oa[1], "api.crossref.org": cr[1]}):
            run = self.run_search(
                project["id"], batchId=batch_id, limitPerSource=5,
                sources=["openalex", "crossref", "ris"], risText=ris_text,
                risBatchLabel="Zotero-RIS",
            )
        self.assertEqual(run["status"], "completed")
        self.assertEqual(len(run["candidates"]), 5)
        for candidate in run["candidates"]:
            self.assert_candidate_contract(candidate)
        return project, full, empty, batch_id, run

    def test_incremental_import_protects_manual_fields_and_is_idempotent(self):
        project, original_full, original_empty, batch_id, run = self._run_import_fixture()
        candidate_ids = [candidate["candidateId"] for candidate in run["candidates"]]
        initial_revision = project["revision"]

        # Stale revision must return 409 REVISION_CONFLICT and change nothing.
        conflict = self.api(
            "POST", f"/api/search/runs/{run['runId']}/import",
            {"projectId": project["id"], "revision": 999, "candidateIds": candidate_ids},
            expected=409,
        )
        self.assertEqual(conflict["code"], "REVISION_CONFLICT")
        self.assertTrue(conflict["error"])
        untouched = self.get_project(project["id"])
        self.assertEqual(untouched["revision"], initial_revision)
        self.assertEqual(len(untouched["screening"]), 2)
        self.assertEqual(len(untouched["searches"]), 1)

        imported = self.api(
            "POST", f"/api/search/runs/{run['runId']}/import",
            {"projectId": project["id"], "revision": initial_revision, "candidateIds": candidate_ids},
        )
        self.assertEqual(imported["added"], 3)
        self.assertEqual(imported["merged"], 2)
        self.assertEqual(imported["doiConflicts"], 1)
        self.assertEqual(imported["skipped"], 0)
        self.assertEqual(imported["searchRecordsAdded"], 3)
        self.assertEqual(imported["revision"], initial_revision + 1)

        saved = self.get_project(project["id"])
        self.assertEqual(saved["revision"], initial_revision + 1)
        self.assertEqual(len(saved["screening"]), 5)
        self.assertEqual(len(saved["searches"]), 4)

        # All screening records remain string-only and have unique R#### report IDs.
        report_ids = []
        for row in saved["screening"]:
            for key, value in row.items():
                self.assertIsInstance(value, str, f"{row.get('reportId')}.{key} = {value!r}")
            report_ids.append(row["reportId"])
        self.assertEqual(len(report_ids), len(set(report_ids)))
        for report_id in report_ids:
            self.assertRegex(report_id, REPORT_ID_PATTERN)

        rows_by_id = {row["id"]: row for row in saved["screening"]}
        self.assertIn("manual-1", rows_by_id)
        self.assertIn("manual-2", rows_by_id)
        manual_1 = rows_by_id["manual-1"]
        for field in MANUAL_PROTECTED_FIELDS:
            self.assertEqual(manual_1[field], original_full[field], field)
        self.assertEqual(manual_1["abstractText"], original_full["abstractText"])
        self.assertEqual(manual_1["identifier"], original_full["identifier"])
        self.assertEqual(manual_1["title"], original_full["title"])
        self.assertEqual(manual_1["year"], original_full["year"])
        self.assertEqual(manual_1["authors"], original_full["authors"])

        manual_2 = rows_by_id["manual-2"]
        for field in MANUAL_PROTECTED_FIELDS:
            self.assertEqual(manual_2[field], original_empty[field], field)
        self.assertEqual(manual_2["abstractText"], "Filled abstract from Crossref.")
        self.assertEqual(doi_key(manual_2["identifier"]), "10.1000/fill.empty")
        self.assertEqual(manual_2["title"], original_empty["title"])

        by_identifier = {}
        for row in saved["screening"]:
            key = doi_key(row.get("identifier", ""))
            if key:
                by_identifier.setdefault(key, []).append(row)
        # The conflicting DOI is kept as its own independent record.
        self.assertIn("10.1000/existing.1", by_identifier)
        self.assertIn("10.1000/conflict.9", by_identifier)
        self.assertEqual(len(by_identifier["10.1000/existing.1"]), 1)
        self.assertEqual(len(by_identifier["10.1000/conflict.9"]), 1)
        conflict_row = by_identifier["10.1000/conflict.9"][0]
        self.assertNotEqual(conflict_row["id"], "manual-1")
        self.assertEqual(conflict_row["title"], "Existing Matching Study")
        self.assertEqual(conflict_row["abstractText"], "Conflicting DOI abstract.")
        self.assertIn("10.1000/new.1", by_identifier)
        self.assertIn("10.1000/ris.new", by_identifier)
        for key in ("10.1000/conflict.9", "10.1000/new.1", "10.1000/ris.new"):
            new_row = by_identifier[key][0]
            self.assertRegex(new_row["reportId"], REPORT_ID_PATTERN)
            self.assertNotIn(new_row["reportId"], {"R0001", "R0002"})
            self.assertEqual(new_row["batch"], batch_id)
            self.assertEqual(new_row["retrieval"], "待获取")

        # Every searches row is string-only and contains the three new batch records.
        for row in saved["searches"]:
            for key, value in row.items():
                self.assertIsInstance(value, str, f"searches.{key} = {value!r}")
            self.assertTrue(row.get("id"))
        new_searches = [row for row in saved["searches"] if row.get("batchId") == batch_id]
        self.assertEqual(len(new_searches), 3)
        self.assertEqual(len({row["id"] for row in saved["searches"]}), len(saved["searches"]))
        self.assertEqual(len({row.get("database", "").lower() for row in new_searches}), 3)
        database_text = " ".join(row.get("database", "").lower() for row in new_searches)
        for source_name in ("openalex", "crossref", "ris"):
            self.assertIn(source_name, database_text)
        self.assertTrue(all(row.get("query") for row in new_searches))
        # Old searches row remains compatible and unchanged.
        self.assertIn(
            {"id": "search1", "batchId": "B001", "database": "PubMed", "platform": "旧平台",
             "date": "2026-01-01", "query": "旧检索式", "limits": "", "hits": "1",
             "export": "", "operator": "", "alert": ""},
            saved["searches"],
        )

        # Importing the exact same candidates again is idempotent.
        revision_after = saved["revision"]
        repeated = self.api(
            "POST", f"/api/search/runs/{run['runId']}/import",
            {"projectId": project["id"], "revision": revision_after, "candidateIds": candidate_ids},
        )
        self.assertEqual(repeated["added"], 0)
        self.assertEqual(repeated["searchRecordsAdded"], 0)
        self.assertGreater(repeated["skipped"], 0)
        after_repeat = self.get_project(project["id"])
        self.assertEqual(len(after_repeat["screening"]), 5)
        self.assertEqual(len(after_repeat["searches"]), 4)
        self.assertEqual(
            [row["reportId"] for row in after_repeat["screening"]],
            [row["reportId"] for row in saved["screening"]],
        )
        self.assertEqual(
            [row["id"] for row in after_repeat["searches"]],
            [row["id"] for row in saved["searches"]],
        )

    def _candidate_ids_by_doi(self, run):
        mapping = {}
        for candidate in run["candidates"]:
            mapping[doi_key(candidate["doi"])] = candidate["candidateId"]
        return mapping

    def test_import_revision_conflict_isolated(self):
        project = self.create_project()
        cr = start_stub(self, crossref_responder([
            cr_item(title="Revision Study", doi="10.1000/revision.1", year=2024,
                    abstract="Revision abstract."),
        ]))
        with OutboundRouter({"api.crossref.org": cr[1]}):
            run = self.run_search(
                project["id"], batchId=BATCH_ID, sources=["crossref"], limitPerSource=2,
            )
        candidate_ids = self._candidate_ids_by_doi(run)
        self.assertIn("10.1000/revision.1", candidate_ids)
        stale = self.api(
            "POST", f"/api/search/runs/{run['runId']}/import",
            {
                "projectId": project["id"],
                "revision": project["revision"] - 1,
                "candidateIds": list(candidate_ids.values()),
            },
            expected=409,
        )
        self.assertEqual(stale["code"], "REVISION_CONFLICT")
        unchanged = self.get_project(project["id"])
        self.assertEqual(unchanged["revision"], project["revision"])
        self.assertEqual(unchanged["screening"], [])
        self.assertEqual(unchanged["searches"], [])

    def test_search_store_schema_and_persistence(self):
        project = self.create_project()
        cr = start_stub(self, crossref_responder([
            cr_item(title="Store Study", doi="10.1000/store.1", year=2024,
                    abstract="Store abstract."),
        ]))
        with OutboundRouter({"api.crossref.org": cr[1]}):
            run = self.run_search(
                project["id"], batchId=BATCH_ID, sources=["crossref"], limitPerSource=2,
            )
        candidate_ids = list(self._candidate_ids_by_doi(run).values())
        self.api(
            "POST", f"/api/search/runs/{run['runId']}/import",
            {"projectId": project["id"], "revision": project["revision"],
             "candidateIds": candidate_ids},
        )

        connection = sqlite3.connect(self.directory / "projects.sqlite3")
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        tables = {
            row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for table in ("projects", "search_strategies", "search_runs",
                      "search_run_sources", "search_candidates"):
            self.assertIn(table, tables)
        expected_columns = {
            "search_strategies": {
                "strategy_id", "project_id", "question", "mode", "model",
                "prompt_version", "strategy_json", "confirmed", "created_at", "updated_at",
            },
            "search_runs": {
                "run_id", "project_id", "strategy_id", "batch_id", "query_en",
                "query_zh", "status", "stats_json", "created_at",
            },
            "search_run_sources": {
                "id", "run_id", "source", "query", "limit_count", "offset_count",
                "next_cursor", "total_hits", "fetched_count", "status", "error_code",
                "error_message", "retrieved_at",
            },
            "search_candidates": {
                "candidate_id", "run_id", "project_id", "title", "authors", "year",
                "doi", "abstract_text", "journal", "source_database", "sources_json",
                "source_url", "retrieved_at", "batch_id", "raw_query", "source_map_json",
                "fulltext_status", "abstract_status", "dedupe_status",
                "matched_record_id", "matched_report_id", "imported", "created_at",
            },
        }
        for table, expected in expected_columns.items():
            actual = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            self.assertTrue(
                expected <= actual,
                f"{table} 缺少列：{sorted(expected - actual)}；实际：{sorted(actual)}",
            )

        run_row = connection.execute(
            "SELECT * FROM search_runs WHERE run_id = ?", (run["runId"],),
        ).fetchone()
        self.assertIsNotNone(run_row)
        self.assertEqual(run_row["project_id"], project["id"])
        self.assertEqual(run_row["batch_id"], BATCH_ID)
        self.assertEqual(run_row["status"], "completed")
        stats_json = json.loads(run_row["stats_json"])
        self.assertTrue(STATS_FIELDS <= set(stats_json))

        source_rows = connection.execute(
            "SELECT * FROM search_run_sources WHERE run_id = ?", (run["runId"],),
        ).fetchall()
        self.assertTrue(any(row["source"] == "crossref" and row["status"] == "completed"
                            for row in source_rows))

        candidate_rows = connection.execute(
            "SELECT * FROM search_candidates WHERE run_id = ?", (run["runId"],),
        ).fetchall()
        self.assertEqual(len(candidate_rows), 1)
        self.assertEqual(candidate_rows[0]["imported"], 1)
        self.assertEqual(candidate_rows[0]["project_id"], project["id"])
        self.assertIn(candidate_rows[0]["candidate_id"], candidate_ids)


# ---------------------------------------------------------------------------
# Search strategy tests
# ---------------------------------------------------------------------------

class SearchStrategyTests(SearchApiTestCase):
    RICH_QUESTION = (
        "MEMS differential pressure sensor temperature compensation using machine learning: "
        "accuracy metrics, wide temperature range, industrial field, calibration scenarios, "
        "inclusion and exclusion criteria "
        "温度补偿 精度指标 宽温区 工业现场 灵敏度 非线性 校准 漂移 误差 纳入标准 排除标准"
    )

    def mock_strategy(self, project_id, question=None, **extra):
        payload = {"projectId": project_id}
        if question is not None:
            payload["question"] = question
        payload.update(extra)
        return self.api("POST", "/api/search/strategy", payload)

    def assert_strategy_payload(self, response, *, mode):
        for key in ("strategyId", "projectId", "mode", "model", "promptVersion",
                    "strategy", "confirmed", "createdAt"):
            self.assertIn(key, response)
        self.assertEqual(response["mode"], mode)
        self.assertFalse(response["confirmed"])
        self.assertTrue(response["strategyId"])
        self.assertTrue(response["promptVersion"])
        self.assertTrue(response["createdAt"])
        strategy = response["strategy"]
        self.assertIsInstance(strategy, dict)
        self.assertTrue(STRATEGY_FIELDS <= set(strategy),
                        f"策略缺少字段：{sorted(STRATEGY_FIELDS - set(strategy))}")
        for field in STRATEGY_FIELDS:
            self.assertTrue(has_content(strategy[field]), f"{field} 为空：{strategy[field]!r}")
        self.assertIsInstance(strategy["queryEn"], str)
        self.assertIsInstance(strategy["queryZh"], str)
        return strategy

    def test_mock_strategy_is_offline_deterministic_and_structured(self):
        project = self.create_project(plan={
            "question": self.RICH_QUESTION, "include": "实验研究", "exclude": "综述",
        })
        with patch.object(urllib.request.OpenerDirector, "open",
                          side_effect=AssertionError("mock 策略不得发起 HTTP")):
            first = self.mock_strategy(project["id"], self.RICH_QUESTION)
            second = self.mock_strategy(project["id"], self.RICH_QUESTION, mode="mock")
            default_from_plan = self.mock_strategy(project["id"])

        first_strategy = self.assert_strategy_payload(first, mode="mock")
        second_strategy = self.assert_strategy_payload(second, mode="mock")
        default_strategy = self.assert_strategy_payload(default_from_plan, mode="mock")
        self.assertEqual(first_strategy, second_strategy)
        self.assertEqual(first_strategy, default_strategy)
        self.assertEqual(first["projectId"], project["id"])
        self.assertNotEqual(first["strategyId"], second["strategyId"])
        self.assertTrue(first["strategyId"])

    def test_live_strategy_requires_explicit_confirmed_live(self):
        project = self.create_project()
        llm_stub = start_stub(self, llm_responder(json.dumps({
            "objects": ["sensor"], "methods": ["ml"], "scenarios": ["calibration"],
            "metrics": ["accuracy"], "include": ["studies"], "exclude": ["reviews"],
            "keywordsZh": ["传感器"], "keywordsEn": ["sensor"], "synonyms": ["transducer"],
            "queryEn": "sensor ml", "queryZh": "传感器 机器学习",
        }, ensure_ascii=False)))
        live_env = {
            **CLEAN_ENV,
            "RESEARCH_LLM_BASE_URL": llm_stub[1] + "/v1",
            "RESEARCH_LLM_MODEL": "local-test",
            "RESEARCH_LLM_API_KEY": TOKEN,
            "RESEARCH_LLM_MAX_RETRIES": "0",
            "RESEARCH_LLM_TIMEOUT": "5",
        }
        with patch.dict(os.environ, live_env, clear=True):
            for extra in ({}, {"confirmedLive": False}, {"confirmedLive": "true"},
                          {"confirmedLive": 1}):
                with self.subTest(extra=extra):
                    payload = {
                        "projectId": project["id"],
                        "question": self.RICH_QUESTION,
                        "mode": "live",
                        **extra,
                    }
                    body = self.api("POST", "/api/search/strategy", payload, expected=400)
                    self.assertTrue(body.get("code"), body)
                    self.assertTrue(body.get("error"), body)
                    self.assertNotIn(TOKEN, json.dumps(body, ensure_ascii=False))
        self.assertEqual(llm_stub[0].requests, [])

    def test_live_strategy_uses_openai_compatible_stub_and_fails_loudly(self):
        project = self.create_project()
        mock_response = self.mock_strategy(project["id"], self.RICH_QUESTION)
        mock_model_strategy = copy.deepcopy(mock_response["strategy"])
        mock_model_strategy["queryEn"] = "LIVE QUERY FROM STUB"

        llm_stub = start_stub(self, llm_responder(
            json.dumps(mock_model_strategy, ensure_ascii=False),
        ))
        live_env = {
            **CLEAN_ENV,
            "RESEARCH_LLM_BASE_URL": llm_stub[1] + "/v1",
            "RESEARCH_LLM_MODEL": "local-test",
            "RESEARCH_LLM_API_KEY": TOKEN,
            "RESEARCH_LLM_MAX_RETRIES": "0",
            "RESEARCH_LLM_TIMEOUT": "5",
        }
        with patch.dict(os.environ, live_env, clear=True):
            body = self.api("POST", "/api/search/strategy", {
                "projectId": project["id"],
                "question": self.RICH_QUESTION,
                "mode": "live",
                "confirmedLive": True,
            })
            live_strategy = self.assert_strategy_payload(body, mode="live")
            self.assertEqual(live_strategy["queryEn"], "LIVE QUERY FROM STUB")
            self.assertEqual(body["model"], "local-test")
            self.assertNotIn(TOKEN, json.dumps(body, ensure_ascii=False))
            self.assertEqual(len(llm_stub[0].requests), 1)
            call = llm_stub[0].requests[0]
            self.assertEqual(call["method"], "POST")
            self.assertEqual(call["path"], "/v1/chat/completions")
            self.assertEqual(call["headers"].get("authorization"), f"Bearer {TOKEN}")
            self.assertEqual(call["body"]["model"], "local-test")
            self.assertTrue(call["body"]["messages"])

            # Invalid model output: explicit error, no silent mock fallback, no key leak.
            llm_stub[0].responder = llm_responder("这不是 JSON")
            status, invalid = self.any_status("POST", "/api/search/strategy", {
                "projectId": project["id"],
                "question": self.RICH_QUESTION,
                "mode": "live",
                "confirmedLive": True,
            })
            self.assertIn(status, (400, 422, 500, 502, 503), invalid)
            self.assertTrue(invalid.get("code"), invalid)
            self.assertTrue(invalid.get("error"), invalid)
            self.assertNotIn("strategy", invalid)
            self.assertNotEqual(invalid.get("mode"), "mock")
            self.assertNotIn(TOKEN, json.dumps(invalid, ensure_ascii=False))

            # HTTP failure from the endpoint: explicit error, no fallback, no key leak.
            llm_stub[0].responder = llm_responder(
                status=500, payload={"error": f"boom {TOKEN}"},
            )
            status, failure = self.any_status("POST", "/api/search/strategy", {
                "projectId": project["id"],
                "question": self.RICH_QUESTION,
                "mode": "live",
                "confirmedLive": True,
            })
            self.assertIn(status, (500, 502, 503), failure)
            self.assertTrue(failure.get("code"), failure)
            self.assertTrue(failure.get("error"), failure)
            self.assertNotIn("strategy", failure)
            self.assertNotEqual(failure.get("mode"), "mock")
            self.assertNotIn(TOKEN, json.dumps(failure, ensure_ascii=False))

        # Live without configuration must also error loudly and never fall back to mock.
        with patch.dict(os.environ, CLEAN_ENV, clear=True):
            status, unconfigured = self.any_status("POST", "/api/search/strategy", {
                "projectId": project["id"],
                "question": self.RICH_QUESTION,
                "mode": "live",
                "confirmedLive": True,
            })
            self.assertIn(status, (500, 503), unconfigured)
            self.assertTrue(unconfigured.get("code"), unconfigured)
            self.assertTrue(unconfigured.get("error"), unconfigured)
            self.assertNotIn("strategy", unconfigured)
            self.assertNotEqual(unconfigured.get("mode"), "mock")

    def test_strategy_put_edit_and_confirmed_persist(self):
        project = self.create_project()
        created = self.mock_strategy(project["id"], self.RICH_QUESTION)
        strategy_id = created["strategyId"]
        created_strategy = created["strategy"]
        edited = copy.deepcopy(created_strategy)
        edited["queryEn"] = "edited English query"
        if isinstance(edited["keywordsEn"], list):
            edited["keywordsEn"] = [*edited["keywordsEn"], "edited keyword"]
        else:
            edited["keywordsEn"] = str(edited["keywordsEn"]) + " edited keyword"
        edited["include"] = (
            [*edited["include"], "edited inclusion"] if isinstance(edited["include"], list)
            else "edited inclusion"
        )

        updated = self.api(
            "PUT", f"/api/search/strategies/{strategy_id}",
            {"projectId": project["id"], "strategy": edited, "confirmed": True},
        )
        self.assertEqual(updated.get("strategyId"), strategy_id)
        self.assertEqual(updated.get("projectId"), project["id"])
        self.assertEqual(updated.get("mode"), "mock")
        self.assertTrue(updated.get("confirmed"))
        self.assertEqual(updated.get("strategy"), edited)
        self.assertIn("createdAt", updated)

        connection = sqlite3.connect(self.directory / "projects.sqlite3")
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        row = connection.execute(
            "SELECT * FROM search_strategies WHERE strategy_id = ?", (strategy_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["project_id"], project["id"])
        self.assertEqual(row["mode"], "mock")
        self.assertEqual(row["confirmed"], 1)
        stored_json = json.loads(row["strategy_json"])
        stored_strategy = stored_json.get("strategy", stored_json) if isinstance(stored_json, dict) else stored_json
        self.assertEqual(stored_strategy, edited)
        self.assertEqual(row["question"], self.RICH_QUESTION)
        self.assertTrue(row["created_at"])
        self.assertTrue(row["updated_at"])

        # A project without search runs has an empty runs list (strategy rows stay separate).
        runs_payload = self.api("GET", f"/api/search/runs?projectId={project['id']}")
        runs = runs_payload if isinstance(runs_payload, list) else runs_payload.get("runs", [])
        self.assertEqual(runs, [])


if __name__ == "__main__":
    unittest.main()
