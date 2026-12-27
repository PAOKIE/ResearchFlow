"""Zotero 10 local API v3 client contracts.

All traffic goes to a local ThreadingHTTPServer mock on 127.0.0.1 with an
ephemeral port. No real Zotero, no real library data, no disk persistence of
write keys, no access to Zotero SQLite/storage directories.
"""

import hashlib
import itertools
import json
import os
import re
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from workbench.services.tasks import ApiError
from workbench.services.zotero_client import (
    DEFAULT_LOCAL_API_URL, ZoteroLocalClient, zotero_select_uri)

RAW_KEY = "synthetic-write-key-77"
SERVER_ID = "srv-0001"
PDF_BYTES = b"%PDF-1.4 synthetic-only content\n" * 8
PDF_MD5 = hashlib.md5(PDF_BYTES).hexdigest()


def make_state():
    return {
        "server_id": SERVER_ID, "api_enabled": True, "api_version": "3",
        "zotero_version": "10.0.0", "schema_version": "120", "redirect": False,
        "collections": [], "items": {}, "children": {}, "members": {},
        "file_urls": {}, "authorize": "grant", "remember": False,
        "valid_keys": set(), "uploads": {}, "exists_md5": set(),
        "upload_fail": False, "register_fail": False, "upload_url_override": None,
        "item_seq": itertools.count(1), "col_seq": itertools.count(1),
        "upload_seq": itertools.count(1),
    }


def seed_item(state, key, *, item_type="journalArticle", title="合成条目", doi="",
              date="2024-01-01", parent=None, link_mode=None, content_type=None,
              filename=None, version=1):
    data = {"key": key, "version": version, "itemType": item_type, "title": title,
            "DOI": doi, "date": date}
    if parent:
        data["parentItem"] = parent
    if link_mode:
        data.update(linkMode=link_mode, contentType=content_type or "", filename=filename or "")
    item = {"key": key, "version": version, "data": data}
    state["items"][key] = item
    if parent:
        state["children"].setdefault(parent, []).append(item)
    return item


class MockZoteroHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def state(self):
        return self.server.state

    def _send(self, status, body=b"", headers=None, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, obj, status=200, headers=None):
        self._send(status, json.dumps(obj), headers)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length)

    def _write_authorized(self):
        return self.headers.get("Zotero-API-Key") in self.state["valid_keys"]

    def _route(self, method):
        parts = urlsplit(self.path)
        path = parts.path
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        body = self._read_body() if method in ("POST", "PATCH") else b""
        self.server.requests.append({
            "method": method, "path": path, "query": query, "body": body,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        state = self.state
        start, limit = int(query.get("start", 0)), int(query.get("limit", 100))

        if path.startswith("/api/users/") and not state["api_enabled"]:
            return self._json({"error": "local API disabled"}, 403)
        if method == "GET" and path == "/api/":
            if state["redirect"]:
                return self._send(302, b"", {"Location": "http://example.invalid/api/"})
            if not state["api_enabled"]:
                return self._json({"error": "local API disabled"}, 403)
            return self._send(200, b"", {
                "Zotero-API-Version": state["api_version"],
                "X-Zotero-Version": state["zotero_version"],
                "Zotero-Schema-Version": state["schema_version"],
                "Zotero-Server-ID": state["server_id"],
            }, ctype="text/plain")

        if method == "GET" and path == "/api/users/0/collections":
            rows = state["collections"]
            return self._json(rows[start:start + limit],
                              headers={"Total-Results": len(rows)})

        match = re.fullmatch(r"/api/users/0/collections/([A-Z0-9]{8})/items/top", path)
        if method == "GET" and match:
            keys = state["members"].get(match.group(1), [])
            rows = [state["items"][k] for k in keys]
            return self._json(rows[start:start + limit],
                              headers={"Total-Results": len(rows)})

        match = re.fullmatch(r"/api/users/0/collections/([A-Z0-9]{8})/items", path)
        if method == "GET" and match and query.get("format") == "keys":
            keys = list(state["members"].get(match.group(1), []))
            for key in list(keys):
                keys += [c["key"] for c in state["children"].get(key, [])]
            page = keys[start:start + limit]
            return self._send(200, "\n".join(page),
                              {"Total-Results": len(keys)}, ctype="text/plain")

        match = re.fullmatch(r"/api/users/0/items/([A-Z0-9]{8})/children", path)
        if method == "GET" and match:
            return self._json(state["children"].get(match.group(1), []))

        match = re.fullmatch(r"/api/users/0/items/([A-Z0-9]{8})/file/view/url", path)
        if method == "GET" and match:
            uri = state["file_urls"].get(match.group(1))
            if uri is None:
                return self._json({"error": "file not found"}, 404)
            return self._send(200, uri, ctype="text/plain")

        match = re.fullmatch(r"/api/users/0/items/([A-Z0-9]{8})", path)
        if match and method == "GET":
            item = state["items"].get(match.group(1))
            return self._json(item) if item else self._json({"error": "not found"}, 404)
        if match and method == "PATCH":
            if not self._write_authorized():
                return self._json({"error": "invalid write key"}, 403)
            item = state["items"].get(match.group(1))
            if item is None:
                return self._json({"error": "not found"}, 404)
            if self.headers.get("If-Unmodified-Since-Version") != str(item["version"]):
                return self._send(412, b"version conflict", ctype="text/plain")
            item["data"].update(json.loads(body))
            item["version"] += 1
            item["data"]["version"] = item["version"]
            return self._send(204, b"", {"Last-Modified-Version": item["version"]})

        if method == "POST" and path == "/api/local/authorize":
            if self.headers.get("Zotero-Server-ID") != state["server_id"]:
                return self._json({"error": "server id mismatch"}, 400)
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._json({"error": "bad content type"}, 400)
            if not (json.loads(body) or {}).get("appName"):
                return self._json({"error": "appName required"}, 400)
            if state["authorize"] == "deny":
                return self._json({"denied": True}, 403)
            state["valid_keys"].add(RAW_KEY)
            return self._json({"key": RAW_KEY, "remember": state["remember"]})

        if method == "POST" and path == "/api/users/0/items":
            if not self._write_authorized():
                return self._json({"error": "invalid write key"}, 403)
            payload = json.loads(body)[0]
            key = f"NEW{next(state['item_seq']):05d}"
            item = seed_item(state, key, item_type=payload.get("itemType", "journalArticle"),
                             title=payload.get("title", ""), parent=payload.get("parentItem"),
                             link_mode=payload.get("linkMode"),
                             content_type=payload.get("contentType"),
                             filename=payload.get("filename"))
            item["data"].update({k: v for k, v in payload.items() if k not in item["data"]})
            if not payload.get("parentItem"):
                for col in payload.get("collections", []):
                    state["members"].setdefault(col, []).append(key)
            return self._json({"success": {"0": key}, "successful": {"0": item}, "failed": {}},
                              headers={"Last-Modified-Version": 1})

        if method == "POST" and path == "/api/users/0/collections":
            if not self._write_authorized():
                return self._json({"error": "invalid write key"}, 403)
            payload = json.loads(body)[0]
            key = f"COL{next(state['col_seq']):05d}"
            state["collections"].append({
                "key": key, "version": 1,
                "data": {"key": key, "version": 1, "name": payload["name"],
                         "parentCollection": payload.get("parentCollection") or False},
            })
            return self._json({"success": {"0": key}, "successful": {}, "failed": {}})

        match = re.fullmatch(r"/api/users/0/items/([A-Z0-9]{8})/file", path)
        if method == "POST" and match:
            if not self._write_authorized():
                return self._json({"error": "invalid write key"}, 403)
            form = {k: v[0] for k, v in parse_qs(body.decode("utf-8")).items()}
            att_key = match.group(1)
            if "upload" in form:  # Phase 3
                if state["register_fail"]:
                    return self._json({"error": "interrupted"}, 500)
                session = state["uploads"].get(form["upload"])
                if session and session["content"] is not None and not session["registered"]:
                    session["registered"] = True
                    return self._send(204)
                return self._send(412, b"upload not ready", ctype="text/plain")
            # Phase 1
            if not all(k in form for k in ("md5", "filename", "filesize", "mtime")):
                return self._json({"error": "missing form fields"}, 400)
            if form["md5"] in state["exists_md5"]:
                return self._json({"exists": 1})
            upload_key = f"UP{next(state['upload_seq']):06d}"
            state["uploads"][upload_key] = {
                "md5": form["md5"], "filesize": int(form["filesize"]),
                "content": None, "registered": False, "attachmentKey": att_key,
            }
            url = state["upload_url_override"] or (
                f"http://127.0.0.1:{self.server.server_address[1]}"
                f"/api/local/uploads/{upload_key}")
            return self._json({"url": url, "contentType": "application/octet-stream",
                               "prefix": "PREFIX-", "suffix": "-SUFFIX",
                               "uploadKey": upload_key})

        match = re.fullmatch(r"/api/local/uploads/([A-Z0-9]+)", path)
        if method == "POST" and match:
            if state["upload_fail"]:
                return self._json({"error": "interrupted"}, 500)
            session = state["uploads"].get(match.group(1))
            if session is None:
                return self._json({"error": "unknown upload"}, 404)
            if not (body.startswith(b"PREFIX-") and body.endswith(b"-SUFFIX")):
                return self._json({"error": "bad prefix/suffix"}, 400)
            content = body[len(b"PREFIX-"):-len(b"-SUFFIX")]
            if (hashlib.md5(content).hexdigest() != session["md5"]
                    or len(content) != session["filesize"]):
                return self._json({"error": "checksum mismatch"}, 400)
            session["content"] = content
            return self._send(201)

        self._json({"error": "unhandled route"}, 404)

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PATCH(self):
        self._route("PATCH")


def free_closed_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class ZoteroClientTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.storage = self.root / "storage"
        self.storage.mkdir()
        self.linked = self.root / "linked"
        self.linked.mkdir()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockZoteroHandler)
        self.server.state = make_state()
        self.server.requests = []
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/api/"
        self.client = self.make_client()

    def make_client(self, **kwargs):
        params = {"timeout": 5.0, "allowed_storage_roots": [self.storage],
                  "allowed_linked_dirs": [self.linked]}
        params.update(kwargs)
        return ZoteroLocalClient(self.base_url, **params)

    def authorize(self, remember=False):
        self.server.state["remember"] = remember
        self.client.check_status()
        result = self.client.request_write_authorization()
        self.assertTrue(result["authorized"], result)
        return result

    def seed_pdf(self, name="合成 文档.pdf", data=PDF_BYTES):
        path = self.storage / name
        path.write_bytes(data)
        return path

    def requests_to(self, suffix, method=None):
        return [r for r in self.server.requests
                if r["path"].endswith(suffix) and (method is None or r["method"] == method)]

    # ------------------------------------------------------------- status
    def test_default_url_and_status_ok(self):
        self.assertEqual(DEFAULT_LOCAL_API_URL, "http://127.0.0.1:23119/api/")
        self.assertEqual(ZoteroLocalClient().base_url, DEFAULT_LOCAL_API_URL)
        result = self.client.check_status()
        self.assertTrue(result["ok"])
        self.assertEqual(result["apiVersion"], "3")
        self.assertEqual(result["zoteroVersion"], "10.0.0")
        self.assertEqual(result["schemaVersion"], "120")
        self.assertEqual(result["serverId"], SERVER_ID)
        self.assertFalse(result["serverChanged"])
        self.assertIsNone(result["errorCode"])

    def test_status_offline(self):
        client = ZoteroLocalClient(f"http://127.0.0.1:{free_closed_port()}/api/", timeout=1.0)
        result = client.check_status()
        self.assertFalse(result["ok"])
        self.assertFalse(result["online"])
        self.assertEqual(result["errorCode"], "ZOTERO_OFFLINE")
        with self.assertRaises(ApiError) as ctx:
            client.list_collections()
        self.assertEqual(ctx.exception.code, "ZOTERO_OFFLINE")
        auth = client.request_write_authorization()
        self.assertFalse(auth["authorized"])
        self.assertEqual(auth["errorCode"], "ZOTERO_OFFLINE")

    def test_status_api_disabled_403(self):
        self.server.state["api_enabled"] = False
        result = self.client.check_status()
        self.assertFalse(result["ok"])
        self.assertTrue(result["online"])
        self.assertEqual(result["errorCode"], "ZOTERO_API_DISABLED")
        self.assertIn("高级", result["error"])
        with self.assertRaises(ApiError) as ctx:
            self.client.list_collections()
        self.assertEqual(ctx.exception.code, "ZOTERO_API_DISABLED")

    def test_status_rejects_redirect_without_following(self):
        self.server.state["redirect"] = True
        result = self.client.check_status()
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_HTTP_ERROR")
        self.assertEqual(len(self.server.requests), 1)

    def test_server_change_invalidates_keys(self):
        self.authorize(remember=True)
        self.server.state["server_id"] = "srv-0002"
        result = self.client.check_status(project_server_id=SERVER_ID)
        self.assertTrue(result["serverChanged"])
        self.assertEqual(result["errorCode"], "ZOTERO_SERVER_CHANGED")
        self.assertFalse(self.client.get_write_key_state(SERVER_ID)["authorized"])
        self.assertNotIn("srv-0002", result["error"])
        with self.assertRaises(ApiError) as ctx:
            self.client.create_or_update_item({"title": "x"})
        self.assertEqual(ctx.exception.code, "ZOTERO_WRITE_UNAUTHORIZED")

    # -------------------------------------------------------- collections
    def test_list_collections_empty_and_multiple(self):
        self.assertEqual(self.client.list_collections(), [])
        self.server.state["collections"] = [
            {"key": "COLAAAAA", "version": 1,
             "data": {"name": "ResearchFlow", "parentCollection": False}},
            {"key": "COLBBBBB", "version": 2,
             "data": {"name": "项目A", "parentCollection": "COLAAAAA"}},
        ]
        rows = self.client.list_collections()
        self.assertEqual([r["name"] for r in rows], ["ResearchFlow", "项目A"])
        self.assertIsNone(rows[0]["parentCollection"])
        self.assertEqual(rows[1]["parentCollection"], "COLAAAAA")

    def test_collection_items_pagination_and_pdf_status(self):
        state = self.server.state
        state["members"]["COLAAAAA"] = ["ITEM0001", "ITEM0002", "ITEM0003", "ITEM0004"]
        for key in state["members"]["COLAAAAA"]:
            seed_item(state, key, title=f"标题{key}", doi=f"10.1/{key}")
        pdf = self.seed_pdf()
        seed_item(state, "ATT00001", item_type="attachment", parent="ITEM0001",
                  link_mode="imported_file", content_type="application/pdf", filename=pdf.name)
        state["file_urls"]["ATT00001"] = pdf.as_uri()
        seed_item(state, "ATT00002", item_type="attachment", parent="ITEM0002",
                  link_mode="imported_file", content_type="application/pdf", filename="缺失.pdf")
        seed_item(state, "ATT00003", item_type="attachment", parent="ITEM0003",
                  link_mode="linked_file", content_type="application/pdf", filename="外链.pdf")

        page1 = self.client.list_collection_items("COLAAAAA", limit=2)
        self.assertEqual(page1["totalResults"], 4)
        self.assertEqual(page1["start"], 0)
        self.assertEqual(page1["limit"], 2)
        self.assertTrue(page1["hasMore"])
        self.assertEqual([i["localPdfStatus"] for i in page1["items"]],
                         ["available", "missing_local"])
        self.assertEqual(page1["items"][0]["DOI"], "10.1/ITEM0001")
        self.assertEqual(page1["items"][0]["attachments"][0]["key"], "ATT00001")

        page2 = self.client.list_collection_items("COLAAAAA", start=2, limit=2)
        self.assertFalse(page2["hasMore"])
        self.assertEqual([i["localPdfStatus"] for i in page2["items"]],
                         ["linked_external", "none"])

        no_att = self.client.list_collection_items("COLAAAAA", limit=2, fetch_attachments=False)
        self.assertEqual(no_att["items"][0]["attachments"], [])
        self.assertEqual(no_att["items"][0]["localPdfStatus"], "none")

    def test_get_item_and_missing(self):
        seed_item(self.server.state, "ITEM0001", title="合成条目", doi="10.1/x")
        item = self.client.get_item("ITEM0001")
        self.assertEqual(item["data"]["title"], "合成条目")
        with self.assertRaises(ApiError) as ctx:
            self.client.get_item("MISS0001")
        self.assertEqual(ctx.exception.code, "ZOTERO_NOT_FOUND")

    def test_get_collection_item_keys_includes_children(self):
        state = self.server.state
        state["members"]["COLAAAAA"] = ["ITEM0001", "ITEM0002"]
        seed_item(state, "ITEM0001")
        seed_item(state, "ITEM0002")
        seed_item(state, "ATT00001", item_type="attachment", parent="ITEM0001",
                  link_mode="imported_file", content_type="application/pdf")
        self.assertEqual(self.client.get_collection_item_keys("COLAAAAA"),
                         {"ITEM0001", "ITEM0002", "ATT00001"})

    # ------------------------------------------------- attachment resolve
    def attachment(self, key="ATT00001", link_mode="imported_file"):
        return {"key": key, "data": {"linkMode": link_mode,
                                     "contentType": "application/pdf", "filename": "x.pdf"}}

    def test_resolve_available_with_unicode_name(self):
        pdf = self.seed_pdf("合成 文档.pdf")
        self.server.state["file_urls"]["ATT00001"] = pdf.as_uri()
        result = self.client.resolve_attachment_path(self.attachment())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["path"], str(pdf.resolve()))
        self.assertEqual(result["size"], len(PDF_BYTES))
        self.assertTrue(pdf.exists())  # never moved or deleted

    def test_resolve_missing_endpoint_and_missing_file(self):
        result = self.client.resolve_attachment_path(self.attachment())
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_ATTACHMENT_MISSING")
        ghost = self.storage / "不存在.pdf"
        self.server.state["file_urls"]["ATT00001"] = ghost.as_uri()
        result = self.client.resolve_attachment_path(self.attachment())
        self.assertEqual(result["errorCode"], "ZOTERO_ATTACHMENT_MISSING")

    def test_resolve_forbidden_outside_roots(self):
        outside = self.root / "outside.pdf"
        outside.write_bytes(PDF_BYTES)
        self.server.state["file_urls"]["ATT00001"] = outside.as_uri()
        result = self.client.resolve_attachment_path(self.attachment())
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_PATH_FORBIDDEN")
        self.assertTrue(outside.exists())

    def test_resolve_symlink_escape_forbidden(self):
        outside = self.root / "outside.pdf"
        outside.write_bytes(PDF_BYTES)
        link = self.storage / "link.pdf"
        os.symlink(outside, link)
        self.server.state["file_urls"]["ATT00001"] = link.as_uri()
        result = self.client.resolve_attachment_path(self.attachment())
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_PATH_FORBIDDEN")

    def test_resolve_too_large(self):
        pdf = self.seed_pdf(data=b"x" * 1024)
        self.server.state["file_urls"]["ATT00001"] = pdf.as_uri()
        client = self.make_client(max_bytes=512)
        result = client.resolve_attachment_path(self.attachment())
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_ATTACHMENT_TOO_LARGE")

    def test_resolve_linked_file_requires_authorized_dir(self):
        linked_pdf = self.linked / "外链.pdf"
        linked_pdf.write_bytes(PDF_BYTES)
        self.server.state["file_urls"]["ATT00001"] = linked_pdf.as_uri()
        att = self.attachment(link_mode="linked_file")
        result = self.client.resolve_attachment_path(att)
        self.assertTrue(result["ok"], result)
        strict = self.make_client(allowed_linked_dirs=[])
        result = strict.resolve_attachment_path(att)
        self.assertEqual(result["errorCode"], "ZOTERO_PATH_FORBIDDEN")
        result = strict.resolve_attachment_path(att, allowed_linked_dirs=[self.linked])
        self.assertTrue(result["ok"], result)

    def test_resolve_linked_url_has_no_local_file(self):
        result = self.client.resolve_attachment_path(self.attachment(link_mode="linked_url"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_ATTACHMENT_MISSING")

    # ---------------------------------------------------- write auth keys
    def test_authorize_denied(self):
        self.server.state["authorize"] = "deny"
        self.client.check_status()
        result = self.client.request_write_authorization()
        self.assertFalse(result["authorized"])
        self.assertEqual(result["errorCode"], "ZOTERO_WRITE_DENIED")
        self.assertNotIn(RAW_KEY, json.dumps(result, ensure_ascii=False))

    def test_write_requires_authorization(self):
        self.client.check_status()
        with self.assertRaises(ApiError) as ctx:
            self.client.create_or_update_item({"title": "x"})
        self.assertEqual(ctx.exception.code, "ZOTERO_WRITE_UNAUTHORIZED")
        self.assertNotIn(RAW_KEY, str(ctx.exception))

    def test_single_use_key_consumed_after_first_write(self):
        self.authorize(remember=False)
        state = self.client.get_write_key_state(SERVER_ID)
        self.assertTrue(state["authorized"])
        self.assertNotIn("key", state)
        first = self.client.create_or_update_item({"itemType": "journalArticle", "title": "一"})
        self.assertTrue(first["ok"], first)
        state = self.client.get_write_key_state(SERVER_ID)
        self.assertTrue(state["consumed"])
        self.assertFalse(state["authorized"])
        with self.assertRaises(ApiError) as ctx:
            self.client.create_or_update_item({"title": "二"})
        self.assertEqual(ctx.exception.code, "ZOTERO_WRITE_UNAUTHORIZED")
        self.authorize(remember=False)
        second = self.client.create_or_update_item({"itemType": "journalArticle", "title": "二"})
        self.assertTrue(second["ok"], second)
        self.assertNotEqual(first["itemKey"], second["itemKey"])

    def test_persistent_key_reused(self):
        self.authorize(remember=True)
        for title in ("一", "二"):
            result = self.client.create_or_update_item({"itemType": "journalArticle", "title": title})
            self.assertTrue(result["ok"], result)
        state = self.client.get_write_key_state(SERVER_ID)
        self.assertTrue(state["authorized"])
        self.assertFalse(state["consumed"])

    def test_write_403_clears_key(self):
        self.authorize(remember=True)
        self.server.state["valid_keys"].clear()
        result = self.client.create_or_update_item({"title": "x"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_WRITE_DENIED")
        self.assertFalse(self.client.get_write_key_state(SERVER_ID)["authorized"])

    def test_key_store_injection_and_clear(self):
        store = {}
        client = self.make_client(key_store=store)
        client.check_status()
        self.server.state["remember"] = True
        self.assertTrue(client.request_write_authorization()["authorized"])
        self.assertIn(SERVER_ID, store)
        self.assertNotIn("key", client.get_write_key_state(SERVER_ID))
        client.clear_write_key(SERVER_ID)
        self.assertEqual(store, {})
        self.assertFalse(client.get_write_key_state(SERVER_ID)["authorized"])

    def test_version_conflict_does_not_consume_key(self):
        seed_item(self.server.state, "ITEM0001", version=3)
        self.authorize(remember=False)
        conflict = self.client.create_or_update_item({"title": "新"}, item_key="ITEM0001", version=1)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["errorCode"], "ZOTERO_VERSION_CONFLICT")
        self.assertTrue(self.client.get_write_key_state(SERVER_ID)["authorized"])
        ok = self.client.create_or_update_item({"title": "新"}, item_key="ITEM0001", version=3)
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(str(ok["version"]), "4")
        self.assertTrue(self.client.get_write_key_state(SERVER_ID)["consumed"])

    # ---------------------------------------------------------- write ops
    def test_ensure_collection_path_creates_then_reuses(self):
        self.authorize(remember=True)
        first = self.client.ensure_collection_path(["ResearchFlow", "项目A"])
        self.assertTrue(first["ok"], first)
        self.assertEqual(len(first["created"]), 2)
        second = self.client.ensure_collection_path(["ResearchFlow", "项目A"])
        self.assertTrue(second["ok"])
        self.assertEqual(second["created"], [])
        self.assertEqual(second["collectionKey"], first["collectionKey"])
        self.assertEqual(len(self.server.state["collections"]), 2)

    def test_ensure_collection_path_single_use_consumed(self):
        self.authorize(remember=False)
        result = self.client.ensure_collection_path(["ResearchFlow", "项目B"])
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.client.get_write_key_state(SERVER_ID)["consumed"])

    def upload(self, client=None, **kwargs):
        return (client or self.client).upload_attachment_pdf(
            "ITEM0001", "合成.pdf", PDF_BYTES, **kwargs)

    def test_upload_three_phase_success(self):
        seed_item(self.server.state, "ITEM0001")
        self.authorize(remember=False)
        result = self.upload(collection_keys=["COLAAAAA"])
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["exists"])
        att_key = result["attachmentKey"]
        creates = [r for r in self.requests_to("/items", "POST")
                   if json.loads(r["body"])[0].get("itemType") == "attachment"]
        self.assertEqual(len(creates), 1)
        self.assertEqual(json.loads(creates[0]["body"])[0]["parentItem"], "ITEM0001")
        phase1 = [r for r in self.requests_to(f"/items/{att_key}/file", "POST")
                  if b"md5=" in r["body"]]
        self.assertEqual(len(phase1), 1)
        form = {k: v[0] for k, v in parse_qs(phase1[0]["body"].decode()).items()}
        self.assertEqual(form["md5"], PDF_MD5)
        self.assertEqual(form["filename"], "合成.pdf")
        self.assertEqual(form["filesize"], str(len(PDF_BYTES)))
        self.assertIn("mtime", form)
        self.assertEqual(phase1[0]["headers"]["if-none-match"], "*")
        phase2 = self.requests_to(f"/api/local/uploads/{result['uploadKey']}", "POST")
        self.assertEqual(len(phase2), 1)
        self.assertEqual(phase2[0]["body"], b"PREFIX-" + PDF_BYTES + b"-SUFFIX")
        phase3 = [r for r in self.requests_to(f"/items/{att_key}/file", "POST")
                  if b"upload=" in r["body"]]
        self.assertEqual(len(phase3), 1)
        self.assertEqual(parse_qs(phase3[0]["body"].decode())["upload"][0], result["uploadKey"])
        self.assertTrue(self.server.state["uploads"][result["uploadKey"]]["registered"])
        self.assertTrue(self.client.get_write_key_state(SERVER_ID)["consumed"])

    def test_upload_exists_reuses_without_upload(self):
        seed_item(self.server.state, "ITEM0001")
        seed_item(self.server.state, "ATT00001", item_type="attachment", parent="ITEM0001",
                  link_mode="imported_file", content_type="application/pdf", filename="合成.pdf")
        self.server.state["exists_md5"].add(PDF_MD5)
        self.authorize(remember=True)
        result = self.upload(attachment_key="ATT00001")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["exists"])
        self.assertEqual(result["attachmentKey"], "ATT00001")
        self.assertEqual([r for r in self.server.requests
                          if r["path"].startswith("/api/local/uploads/")], [])
        phase1 = self.requests_to("/items/ATT00001/file", "POST")
        self.assertEqual(phase1[0]["headers"]["if-match"], PDF_MD5)

    def test_upload_phase2_interrupt_returns_resume_key(self):
        seed_item(self.server.state, "ITEM0001")
        self.authorize(remember=True)
        self.server.state["upload_fail"] = True
        broken = self.upload()
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["errorCode"], "ZOTERO_UPLOAD_INTERRUPTED")
        self.assertTrue(broken["uploadKey"])
        self.assertTrue(broken["attachmentKey"])

    def test_upload_interrupt_and_resume(self):
        seed_item(self.server.state, "ITEM0001")
        self.authorize(remember=True)
        self.server.state["register_fail"] = True
        broken = self.upload()
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["errorCode"], "ZOTERO_UPLOAD_INTERRUPTED")
        self.assertTrue(broken["uploadKey"])
        self.server.state["register_fail"] = False
        resumed = self.upload(attachment_key=broken["attachmentKey"],
                              resume_upload_key=broken["uploadKey"])
        self.assertTrue(resumed["ok"], resumed)
        phase1 = [r for r in self.server.requests
                  if r["path"].endswith("/file") and b"md5=" in r["body"]]
        self.assertEqual(len(phase1), 1)  # no repeated Phase 1/2 on resume
        uploads = [r for r in self.server.requests if r["path"].startswith("/api/local/uploads/")]
        self.assertEqual(len(uploads), 1)
        self.assertTrue(self.server.state["uploads"][broken["uploadKey"]]["registered"])

    def test_upload_rejects_external_upload_url(self):
        seed_item(self.server.state, "ITEM0001")
        self.authorize(remember=True)
        self.server.state["upload_url_override"] = "http://example.invalid/api/local/uploads/evil"
        result = self.upload()
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_INVALID_TARGET")
        self.assertEqual([r for r in self.server.requests
                          if r["path"].startswith("/api/local/uploads/")], [])

    def test_upload_too_large(self):
        self.authorize(remember=True)
        client = self.make_client(max_bytes=8)
        result = client.upload_attachment_pdf("ITEM0001", "大.pdf", b"x" * 64)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errorCode"], "ZOTERO_ATTACHMENT_TOO_LARGE")

    # ----------------------------------------------------------- security
    def test_no_raw_key_or_server_id_leak(self):
        self.authorize(remember=False)
        outputs = [
            self.client.check_status(),
            self.client.get_write_key_state(SERVER_ID),
            self.client.request_write_authorization(),
            self.client.create_or_update_item({"itemType": "journalArticle", "title": "一"}),
        ]
        seed_item(self.server.state, "ITEM0001")
        self.authorize(remember=True)
        outputs.append(self.upload())
        blob = json.dumps(outputs, ensure_ascii=False, default=str)
        self.assertNotIn(RAW_KEY, blob)
        for entry in self.client._auth_keys.values():
            self.assertNotIn(entry.get("key") or RAW_KEY, blob)

    def test_system_proxy_ignored(self):
        env = {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
               "all_proxy": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9"}
        with patch.dict(os.environ, env):
            client = self.make_client()
            self.assertTrue(client.check_status()["ok"])

    def test_rejects_non_loopback_or_bad_base_urls(self):
        bad = [
            "http://example.com/api/",
            "https://127.0.0.1:23119/api/",
            "http://user:pass@127.0.0.1:23119/api/",
            "http://127.0.0.1:23119/connector/",
            "ftp://127.0.0.1/api/",
            "http://127.0.0.1:23119/api/?token=x",
            "http://192.168.1.5:23119/api/",
        ]
        for url in bad:
            with self.assertRaises(ApiError, msg=url) as ctx:
                ZoteroLocalClient(url)
            self.assertEqual(ctx.exception.code, "ZOTERO_BAD_URL")

    def test_select_uri(self):
        self.assertEqual(zotero_select_uri("ABCD1234"),
                         "zotero://select/library/items/ABCD1234")
        self.assertEqual(zotero_select_uri("ABCD1234", library_type="group", library_id=42),
                         "zotero://select/groups/42/items/ABCD1234")

    def test_timeout_distinguished_from_offline(self):
        import urllib.error

        client = self.make_client()
        with patch.object(client._opener, "open", side_effect=TimeoutError("timed out")):
            with self.assertRaises(ApiError) as ctx:
                client._request("POST", "local/authorize", body="{}")
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(ctx.exception.code, "ZOTERO_TIMEOUT")

        with patch.object(client._opener, "open",
                          side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            with self.assertRaises(ApiError) as ctx:
                client._request("POST", "local/authorize", body="{}")
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(ctx.exception.code, "ZOTERO_TIMEOUT")


if __name__ == "__main__":
    unittest.main()