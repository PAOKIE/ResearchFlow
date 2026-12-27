"""Zotero 10 local API v3 client (loopback-only, in-memory write keys).

Security model
--------------
* Only ``http://127.0.0.1`` / ``http://localhost`` targets under ``/api/`` are
  allowed. Userinfo, arbitrary hosts, system proxies and automatic redirects
  are disabled. Non-default ports are accepted only for local test injection;
  the production default is ``http://127.0.0.1:23119/api/``.
* Write authorization keys live only in memory (``_auth_keys``). They are never
  written to disk, never logged, and never included in any public return dict
  or error message. Single-use keys (``remember=False``) are marked ``consumed``
  and their raw key cleared immediately after the first successful write.
* Attachment paths are resolved against controlled storage roots / explicitly
  authorized linked dirs; symlink and ``..`` escapes are rejected. Original
  files are never moved or deleted.
"""

from __future__ import annotations

import hashlib
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from workbench.services.tasks import ApiError

DEFAULT_LOCAL_API_URL = "http://127.0.0.1:23119/api/"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}
_PDF_CONTENT_TYPE = "application/pdf"
_OFFLINE_ERROR = "无法连接 Zotero 本地服务，请先启动 Zotero。"
_DISABLED_ERROR = "Zotero 本地通信未开启，请在 Zotero 设置的高级选项中开启“允许本机其他应用与 Zotero 通信”。"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so a local response can never bounce us external."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_loopback(url, *, upload=False):
    """Return a normalized loopback URL or raise ``ApiError``.

    ``upload=True`` additionally requires the ``/api/local/uploads/`` prefix used
    by Phase 2 of the official attachment upload flow.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise ApiError(400, "无效的 Zotero 目标地址。", "ZOTERO_BAD_URL") from None
    if parts.scheme != "http" or parts.hostname not in _LOOPBACK_HOSTS:
        raise ApiError(400, "Zotero 目标地址仅允许本机回环地址。", "ZOTERO_BAD_URL")
    if parts.username or parts.password:
        raise ApiError(400, "Zotero 目标地址不允许携带凭证。", "ZOTERO_BAD_URL")
    if parts.query or parts.fragment:
        raise ApiError(400, "Zotero 目标地址不允许查询串或片段。", "ZOTERO_BAD_URL")
    prefix = "/api/local/uploads/" if upload else "/api/"
    if not parts.path.startswith(prefix):
        raise ApiError(400, "Zotero 目标地址路径不受允许。", "ZOTERO_BAD_URL")
    netloc = parts.hostname if parts.port is None else f"{parts.hostname}:{parts.port}"
    return urllib.parse.urlunsplit(("http", netloc, parts.path, "", ""))


def _file_uri_to_path(uri):
    parts = urllib.parse.urlsplit(uri)
    if parts.scheme != "file":
        return None
    return Path(urllib.request.url2pathname(parts.path))


def _within(path, roots):
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    for root in roots:
        try:
            root_resolved = Path(root).resolve()
        except (OSError, RuntimeError):
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return True
    return False


class ZoteroLocalClient:
    def __init__(self, base_url=DEFAULT_LOCAL_API_URL, timeout=15.0,
                 max_bytes=20 * 1024 * 1024, allowed_linked_dirs=None,
                 key_store=None, *, allowed_storage_roots=None):
        self.base_url = _validate_loopback(base_url)
        if not self.base_url.endswith("/"):
            self.base_url += "/"
        self.timeout = float(timeout)
        self.max_bytes = int(max_bytes)
        self.allowed_linked_dirs = [Path(p) for p in (allowed_linked_dirs or [])]
        self.allowed_storage_roots = [Path(p) for p in (
            allowed_storage_roots if allowed_storage_roots is not None
            else [Path.home() / "Zotero" / "storage"])]
        # In-memory only. Never persisted, never logged, never returned raw.
        if key_store is not None and not isinstance(key_store, dict):
            raise ApiError(400, "key_store 必须是内存字典。", "ZOTERO_BAD_KEY_STORE")
        self._auth_keys = key_store if key_store is not None else {}
        self._server_id = None
        # ProxyHandler({}) ignores system/env proxy settings entirely.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())

    # ------------------------------------------------------------------ HTTP
    def _url(self, path):
        return urllib.parse.urljoin(self.base_url, path)

    def _request(self, method, path, *, body=None, headers=None, raw_url=None):
        url = _validate_loopback(raw_url, upload=True) if raw_url else self._url(path)
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else body.encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            payload = exc.read(self.max_bytes + 1)
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, payload
        except (socket.timeout, TimeoutError):
            raise ApiError(504, "等待 Zotero 响应超时，请确认 Zotero 弹窗后重试。", "ZOTERO_TIMEOUT") from None
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
                raise ApiError(504, "等待 Zotero 响应超时，请确认 Zotero 弹窗后重试。", "ZOTERO_TIMEOUT") from None
            raise ApiError(503, _OFFLINE_ERROR, "ZOTERO_OFFLINE") from None
        with resp:
            payload = resp.read(self.max_bytes + 1)
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, payload

    def _json(self, payload):
        if not payload:
            return None
        try:
            return json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def _lib(self, library_type, library_id):
        if library_type == "user":
            return f"users/{library_id}"
        if library_type == "group":
            return f"groups/{library_id}"
        raise ApiError(400, "library_type 须为 user 或 group。", "ZOTERO_BAD_LIBRARY")

    def _check_read(self, status):
        if status == 403:
            raise ApiError(403, _DISABLED_ERROR, "ZOTERO_API_DISABLED")
        if status >= 400:
            raise ApiError(502, "Zotero 本地 API 请求失败。", "ZOTERO_HTTP_ERROR")

    def _write_failure(self, status, server_id, message, **extra):
        if status == 403:
            self.clear_write_key(server_id)
            return {"ok": False, "errorCode": "ZOTERO_WRITE_DENIED",
                    "error": "写入授权被拒绝或已失效，请重新授权。", **extra}
        if status == 412:
            return {"ok": False, "errorCode": "ZOTERO_VERSION_CONFLICT",
                    "error": "Zotero 条目版本冲突，请刷新后重试。", **extra}
        return {"ok": False, "errorCode": "ZOTERO_HTTP_ERROR", "error": message, **extra}

    # --------------------------------------------------------------- status
    def check_status(self, project_server_id=None):
        try:
            status, headers, _ = self._request("GET", "")
        except ApiError as exc:
            if exc.code == "ZOTERO_OFFLINE":
                return {"ok": False, "online": False, "apiEnabled": False,
                        "serverChanged": False, "errorCode": "ZOTERO_OFFLINE", "error": str(exc)}
            raise
        if status == 403:
            return {"ok": False, "online": True, "apiEnabled": False, "serverChanged": False,
                    "errorCode": "ZOTERO_API_DISABLED",
                    "error": "请在 Zotero 设置的高级选项中开启本地通信。"}
        if status != 200:
            return {"ok": False, "online": True, "apiEnabled": False, "serverChanged": False,
                    "errorCode": "ZOTERO_HTTP_ERROR", "error": "Zotero 本地 API 返回了异常响应。"}
        server_id = headers.get("zotero-server-id")
        api_version = headers.get("zotero-api-version")
        result = {
            "ok": True, "online": True, "apiEnabled": True, "errorCode": None, "error": None,
            "apiVersion": api_version, "zoteroVersion": headers.get("x-zotero-version"),
            "schemaVersion": headers.get("zotero-schema-version"),
            "serverId": server_id, "serverChanged": False,
        }
        if api_version != "3" or not server_id:
            result.update(ok=False, errorCode="ZOTERO_PROTOCOL_ERROR",
                          error="Zotero 本地 API 协议版本不受支持或缺少服务标识。")
            return result
        changed = ((project_server_id is not None and server_id != project_server_id)
                   or (self._server_id is not None and server_id != self._server_id))
        self._server_id = server_id
        if changed:
            self.clear_write_key()
            result.update(ok=False, serverChanged=True, errorCode="ZOTERO_SERVER_CHANGED",
                          error="Zotero 实例已变化，请重新绑定并重新授权。")
        return result

    # ----------------------------------------------------------- collections
    def list_collections(self, library_type="user", library_id=0):
        lib = self._lib(library_type, library_id)
        out, start = [], 0
        while True:
            status, headers, body = self._request(
                "GET", f"{lib}/collections?format=json&start={start}&limit=100")
            self._check_read(status)
            rows = self._json(body) or []
            for row in rows:
                data = row.get("data", {})
                out.append({"key": row.get("key"), "name": data.get("name"),
                            "parentCollection": data.get("parentCollection") or None,
                            "version": row.get("version")})
            total = int(headers.get("total-results", len(out)) or 0)
            start += len(rows)
            if not rows or start >= total:
                break
        return out

    def _attachments(self, lib, item_key):
        status, _, body = self._request("GET", f"{lib}/items/{item_key}/children?format=json")
        if status >= 400:
            return []
        return [c for c in (self._json(body) or [])
                if c.get("data", {}).get("itemType") == "attachment"]

    def _pdf_status(self, attachments, library_type, library_id):
        best, rank = "none", {"none": 0, "missing_local": 1, "linked_external": 2, "available": 3}
        for att in attachments:
            data = att.get("data", {})
            is_pdf = (data.get("contentType") == _PDF_CONTENT_TYPE
                      or str(data.get("filename", "")).lower().endswith(".pdf"))
            if not is_pdf:
                continue
            mode = data.get("linkMode")
            if mode in ("linked_file", "linked_url"):
                status = "linked_external"
            else:
                resolved = self.resolve_attachment_path(
                    att, library_type=library_type, library_id=library_id)
                status = "available" if resolved.get("ok") else "missing_local"
            if rank[status] > rank[best]:
                best = status
        return best

    def list_collection_items(self, collection_key, *, library_type="user", library_id=0,
                              start=0, limit=50, fetch_attachments=True):
        lib = self._lib(library_type, library_id)
        status, headers, body = self._request(
            "GET", f"{lib}/collections/{collection_key}/items/top?format=json&start={start}&limit={limit}")
        self._check_read(status)
        rows = self._json(body) or []
        items = []
        for row in rows:
            data = row.get("data", {})
            attachments = self._attachments(lib, row.get("key")) if fetch_attachments else []
            items.append({
                "key": row.get("key"), "itemType": data.get("itemType"),
                "title": data.get("title"), "date": data.get("date"),
                "DOI": data.get("DOI"), "version": row.get("version"),
                "attachments": [{"key": a.get("key"), "linkMode": a.get("data", {}).get("linkMode"),
                                 "contentType": a.get("data", {}).get("contentType"),
                                 "filename": a.get("data", {}).get("filename")} for a in attachments],
                "localPdfStatus": (self._pdf_status(attachments, library_type, library_id)
                                   if fetch_attachments else "none"),
            })
        total = int(headers.get("total-results", len(items)) or 0)
        return {"items": items, "totalResults": total, "start": start, "limit": limit,
                "hasMore": start + len(items) < total}

    def get_item(self, item_key, *, library_type="user", library_id=0):
        lib = self._lib(library_type, library_id)
        status, _, body = self._request("GET", f"{lib}/items/{item_key}?format=json")
        if status == 404:
            raise ApiError(404, "找不到该 Zotero 条目。", "ZOTERO_NOT_FOUND")
        self._check_read(status)
        return self._json(body) or {}

    def get_collection_item_keys(self, collection_key, *, library_type="user", library_id=0):
        lib = self._lib(library_type, library_id)
        keys, start = set(), 0
        while True:
            status, headers, body = self._request(
                "GET", f"{lib}/collections/{collection_key}/items?format=keys&start={start}&limit=100")
            self._check_read(status)
            lines = [ln.strip() for ln in body.decode("utf-8").splitlines() if ln.strip()]
            keys.update(lines)
            total = int(headers.get("total-results", len(keys)) or 0)
            start += len(lines)
            if not lines or start >= total:
                break
        return keys

    # ---------------------------------------------------------- attachments
    def resolve_attachment_path(self, attachment_item, *, library_type="user", library_id=0,
                                allowed_linked_dirs=None):
        lib = self._lib(library_type, library_id)
        att_key = attachment_item.get("key")
        data = attachment_item.get("data", {})
        mode = data.get("linkMode")
        if mode == "linked_url":
            return {"ok": False, "errorCode": "ZOTERO_ATTACHMENT_MISSING",
                    "error": "外部链接附件没有本地文件。", "attachmentKey": att_key}
        status, _, body = self._request("GET", f"{lib}/items/{att_key}/file/view/url")
        if status == 404:
            return {"ok": False, "errorCode": "ZOTERO_ATTACHMENT_MISSING",
                    "error": "附件文件尚未落地。", "attachmentKey": att_key}
        if status >= 400:
            return {"ok": False, "errorCode": "ZOTERO_ATTACHMENT_MISSING",
                    "error": "无法取得附件文件位置。", "attachmentKey": att_key}
        path = _file_uri_to_path(body.decode("utf-8").strip())
        if path is None:
            return {"ok": False, "errorCode": "ZOTERO_PATH_FORBIDDEN",
                    "error": "附件位置不是本地文件 URI。", "attachmentKey": att_key}
        roots = list(self.allowed_storage_roots)
        if mode == "linked_file":
            extra = allowed_linked_dirs if allowed_linked_dirs is not None else self.allowed_linked_dirs
            roots += [Path(p) for p in (extra or [])]
        if path.is_symlink() or not _within(path, roots):
            return {"ok": False, "errorCode": "ZOTERO_PATH_FORBIDDEN",
                    "error": "附件路径越出受控存储范围。", "attachmentKey": att_key}
        resolved = path.resolve()
        if not resolved.is_file():
            return {"ok": False, "errorCode": "ZOTERO_ATTACHMENT_MISSING",
                    "error": "附件文件不存在。", "attachmentKey": att_key}
        size = resolved.stat().st_size
        if size > self.max_bytes:
            return {"ok": False, "errorCode": "ZOTERO_ATTACHMENT_TOO_LARGE",
                    "error": "附件超过大小上限。", "attachmentKey": att_key, "size": size}
        return {"ok": True, "errorCode": None, "path": str(resolved),
                "size": size, "linkMode": mode, "attachmentKey": att_key}

    # ------------------------------------------------------- write auth keys
    def _usable_key(self, server_id):
        entry = self._auth_keys.get(server_id)
        if not entry or entry.get("consumed") or not entry.get("key"):
            return None
        return entry["key"]

    def _consume(self, server_id):
        entry = self._auth_keys.get(server_id)
        if entry and not entry.get("remember"):
            entry["consumed"] = True
            entry["key"] = None

    def _require_key(self):
        if self._server_id is None:
            status = self.check_status()
            if not status.get("ok"):
                raise ApiError(503, status.get("error") or _OFFLINE_ERROR, status["errorCode"])
        key = self._usable_key(self._server_id)
        if key is None:
            raise ApiError(403, "尚未获得有效的 Zotero 写入授权，请先请求授权。",
                           "ZOTERO_WRITE_UNAUTHORIZED")
        return key

    def request_write_authorization(self, app_name="ResearchFlow"):
        if self._server_id is None:
            status = self.check_status()
            if not status.get("ok"):
                return {"authorized": False, "remember": False, "serverId": None,
                        "errorCode": status.get("errorCode"), "error": status.get("error")}
        server_id = self._server_id
        status, _, payload = self._request(
            "POST", "local/authorize", body=json.dumps({"appName": app_name}),
            headers={"Content-Type": "application/json", "Zotero-Server-ID": server_id})
        data = self._json(payload) or {}
        if status == 403 or data.get("denied"):
            return {"authorized": False, "remember": False, "serverId": server_id,
                    "errorCode": "ZOTERO_WRITE_DENIED", "error": "用户拒绝了写入授权。"}
        if status != 200 or not isinstance(data.get("key"), str) or not data["key"]:
            return {"authorized": False, "remember": False, "serverId": server_id,
                    "errorCode": "ZOTERO_HTTP_ERROR", "error": "写入授权请求失败。"}
        remember = bool(data.get("remember", False))
        self._auth_keys[server_id] = {
            "key": data["key"], "remember": remember, "app_name": app_name,
            "authorized_at": time.time(), "consumed": False,
        }
        return {"authorized": True, "remember": remember, "serverId": server_id, "errorCode": None}

    def get_write_key_state(self, server_id):
        entry = self._auth_keys.get(server_id)
        if not entry:
            return {"serverId": server_id, "authorized": False, "remember": False,
                    "consumed": False, "appName": None, "authorizedAt": None}
        return {"serverId": server_id,
                "authorized": bool(entry.get("key")) and not entry.get("consumed"),
                "remember": bool(entry.get("remember")), "consumed": bool(entry.get("consumed")),
                "appName": entry.get("app_name"), "authorizedAt": entry.get("authorized_at")}

    def clear_write_key(self, server_id=None):
        if server_id is None:
            self._auth_keys.clear()
        else:
            self._auth_keys.pop(server_id, None)

    def _write_headers(self, server_id, key, extra=None):
        headers = {"Zotero-API-Key": key, "Zotero-Server-ID": server_id}
        if extra:
            headers.update(extra)
        return headers

    # ------------------------------------------------------------- write ops
    def ensure_collection_path(self, path_parts, *, parent_key=None, library_type="user", library_id=0):
        parts = [str(p).strip() for p in path_parts]
        if not parts or any(not p for p in parts):
            raise ApiError(400, "收藏夹路径不能为空。", "ZOTERO_BAD_PATH")
        lib = self._lib(library_type, library_id)
        existing = self.list_collections(library_type, library_id)
        by_parent = {}
        for col in existing:
            by_parent.setdefault(col["parentCollection"], {})[col["name"]] = col["key"]
        parent, created, leaf, key = parent_key, [], parent_key, None
        for name in parts:
            found = by_parent.get(parent, {}).get(name)
            if found:
                leaf = parent = found
                continue
            if key is None:
                key = self._require_key()
            server_id = self._server_id
            status, _, body = self._request(
                "POST", f"{lib}/collections",
                body=json.dumps([{"name": name, "parentCollection": parent or False}]),
                headers=self._write_headers(server_id, key, {"Content-Type": "application/json"}))
            if status >= 400:
                return self._write_failure(status, server_id, "创建收藏夹失败。",
                                           collectionKey=leaf, created=created)
            new_key = ((self._json(body) or {}).get("success") or {}).get("0")
            created.append(new_key)
            by_parent.setdefault(parent, {})[name] = new_key
            leaf = parent = new_key
        if created:
            self._consume(self._server_id)
        return {"ok": True, "errorCode": None, "collectionKey": leaf, "created": created}

    def create_or_update_item(self, payload, *, item_key=None, version=None,
                              library_type="user", library_id=0):
        if not isinstance(payload, dict):
            raise ApiError(400, "条目内容须为字典。", "ZOTERO_BAD_PAYLOAD")
        lib = self._lib(library_type, library_id)
        key = self._require_key()
        server_id = self._server_id
        extra = {"Content-Type": "application/json"}
        if item_key is None:
            status, headers, body = self._request(
                "POST", f"{lib}/items", body=json.dumps([payload]),
                headers=self._write_headers(server_id, key, extra))
        else:
            if version is None:
                version = self.get_item(item_key, library_type=library_type,
                                        library_id=library_id).get("version")
            extra["If-Unmodified-Since-Version"] = str(version)
            status, headers, body = self._request(
                "PATCH", f"{lib}/items/{item_key}", body=json.dumps(payload),
                headers=self._write_headers(server_id, key, extra))
        if status >= 400:
            return self._write_failure(status, server_id, "写入条目失败。", itemKey=item_key)
        result = self._json(body) or {}
        if item_key is None:
            failed = result.get("failed") or {}
            if failed:
                return {"ok": False, "errorCode": "ZOTERO_WRITE_REJECTED",
                        "error": "Zotero 拒绝了条目写入。"}
            new_key = (result.get("success") or {}).get("0")
            self._consume(server_id)
            item = (result.get("successful") or {}).get("0") or {}
            return {"ok": True, "errorCode": None, "itemKey": new_key, "created": True,
                    "version": item.get("version", headers.get("last-modified-version"))}
        self._consume(server_id)
        return {"ok": True, "errorCode": None, "itemKey": item_key, "created": False,
                "version": headers.get("last-modified-version", version)}

    def _register_upload(self, lib, attachment_key, upload_key, server_id, key,
                         conditional, extra=None):
        status, _, _ = self._request(
            "POST", f"{lib}/items/{attachment_key}/file",
            body=urllib.parse.urlencode({"upload": upload_key}),
            headers=self._write_headers(server_id, key, {
                "Content-Type": "application/x-www-form-urlencoded", **conditional}))
        if status != 204:
            failure = self._write_failure(status, server_id, "附件上传 Phase 3 未完成，可续传。",
                                          attachmentKey=attachment_key, uploadKey=upload_key)
            if failure["errorCode"] == "ZOTERO_HTTP_ERROR":
                failure["errorCode"] = "ZOTERO_UPLOAD_INTERRUPTED"
            return failure
        self._consume(server_id)
        return {"ok": True, "errorCode": None, "attachmentKey": attachment_key,
                "exists": False, "uploadKey": upload_key, **(extra or {})}

    def upload_attachment_pdf(self, parent_item_key, filename, content_bytes, *,
                              attachment_key=None, collection_keys=None, library_type="user",
                              library_id=0, resume_upload_key=None):
        if not isinstance(content_bytes, (bytes, bytearray)):
            raise ApiError(400, "附件内容须为字节串。", "ZOTERO_BAD_PAYLOAD")
        if not isinstance(filename, str) or not filename.strip():
            raise ApiError(400, "附件文件名不能为空。", "ZOTERO_BAD_PAYLOAD")
        content_bytes = bytes(content_bytes)
        if len(content_bytes) > self.max_bytes:
            return {"ok": False, "errorCode": "ZOTERO_ATTACHMENT_TOO_LARGE",
                    "error": "附件超过大小上限。"}
        lib = self._lib(library_type, library_id)
        key = self._require_key()
        server_id = self._server_id
        md5 = hashlib.md5(content_bytes).hexdigest()
        if resume_upload_key is not None:
            if attachment_key is None:
                raise ApiError(400, "断点续传必须提供 attachment_key。", "ZOTERO_BAD_PAYLOAD")
            return self._register_upload(lib, attachment_key, resume_upload_key, server_id, key,
                                         {"If-None-Match": "*"})
        created_attachment = False
        if attachment_key is None:
            att_payload = [{
                "itemType": "attachment", "linkMode": "imported_file",
                "parentItem": parent_item_key, "title": filename, "filename": filename,
                "contentType": _PDF_CONTENT_TYPE, "collections": collection_keys or [],
            }]
            status, _, body = self._request(
                "POST", f"{lib}/items", body=json.dumps(att_payload),
                headers=self._write_headers(server_id, key, {"Content-Type": "application/json"}))
            if status >= 400:
                return self._write_failure(status, server_id, "创建附件条目失败。")
            result = self._json(body) or {}
            if result.get("failed"):
                return {"ok": False, "errorCode": "ZOTERO_WRITE_REJECTED",
                        "error": "Zotero 拒绝了附件条目创建。"}
            attachment_key = (result.get("success") or {}).get("0")
            created_attachment = True
        # Phase 1: register intent (md5/filename/filesize/mtime).
        conditional = {"If-None-Match": "*"} if created_attachment else {"If-Match": md5}
        form = urllib.parse.urlencode({
            "md5": md5, "filename": filename, "filesize": len(content_bytes),
            "mtime": int(time.time() * 1000)})
        status, _, body = self._request(
            "POST", f"{lib}/items/{attachment_key}/file", body=form,
            headers=self._write_headers(server_id, key, {
                "Content-Type": "application/x-www-form-urlencoded", **conditional}))
        if status >= 400:
            return self._write_failure(status, server_id, "附件上传 Phase 1 失败。",
                                       attachmentKey=attachment_key)
        info = self._json(body) or {}
        if info.get("exists"):
            self._consume(server_id)
            return {"ok": True, "errorCode": None, "attachmentKey": attachment_key,
                    "exists": True, "uploadKey": None}
        upload_url, upload_key = info.get("url"), info.get("uploadKey")
        if not upload_url or not upload_key:
            return {"ok": False, "errorCode": "ZOTERO_PROTOCOL_ERROR",
                    "error": "附件上传响应缺少上传地址或续传键。", "attachmentKey": attachment_key}
        try:
            _validate_loopback(upload_url, upload=True)
        except ApiError:
            return {"ok": False, "errorCode": "ZOTERO_INVALID_TARGET",
                    "error": "上传地址不是本机受控地址，已中止。",
                    "attachmentKey": attachment_key, "uploadKey": upload_key}
        # Phase 2: raw bytes to the validated local upload URL only.
        prefix = (info.get("prefix") or "").encode("utf-8")
        suffix = (info.get("suffix") or "").encode("utf-8")
        status, _, _ = self._request(
            "POST", "", raw_url=upload_url, body=prefix + content_bytes + suffix,
            headers={"Content-Type": info.get("contentType", "application/octet-stream")})
        if status != 201:
            if status == 403:
                return self._write_failure(status, server_id, "", attachmentKey=attachment_key,
                                           uploadKey=upload_key)
            return {"ok": False, "errorCode": "ZOTERO_UPLOAD_INTERRUPTED",
                    "error": "附件上传 Phase 2 中断，可使用 uploadKey 续传。",
                    "attachmentKey": attachment_key, "uploadKey": upload_key}
        # Phase 3: register the completed upload.
        return self._register_upload(lib, attachment_key, upload_key, server_id, key,
                                     conditional, {"md5": md5, "filesize": len(content_bytes)})


def zotero_select_uri(item_key, library_type="user", library_id=0):
    if library_type == "group":
        return f"zotero://select/groups/{library_id}/items/{item_key}"
    return f"zotero://select/library/items/{item_key}"