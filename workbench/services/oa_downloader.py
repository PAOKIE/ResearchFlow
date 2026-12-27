"""Open-access full-text downloader with strict SSRF guards.

Independent from the Zotero local client: this module never talks to
127.0.0.1:23119. Every outbound request (including each redirect hop) must be
a public HTTPS URL; connections are pinned to the validated IP (anti
DNS-rebinding) while the original Host header and TLS SNI / certificate
hostname verification are preserved. Only DOI / identifier metadata is sent
to external services -- never ledger rows or full text.
"""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
from urllib.parse import quote, urljoin, urlsplit

import pymupdf

from workbench.services.documents import (
    DEFAULT_MAX_BYTES, SCAN_TEXT_THRESHOLD, safe_filename,
)
from workbench.services.paper_search import USER_AGENT, doi_key


MAX_REDIRECTS = 5
RETRY_AFTER_CAP_SEC = 10.0
API_MAX_BYTES = 2 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_CANDIDATES_PER_SOURCE = 3
SOURCE_ORDER = ("direct_url", "openalex", "unpaywall", "pmc", "arxiv", "repository")
_SENSITIVE_HEADERS = frozenset({
    "authorization", "cookie", "proxy-authorization", "x-api-key", "set-cookie",
})
_DOI_IN_TEXT = re.compile(r"10\.\d{4,9}/[^\s<>\"']+", re.IGNORECASE)
_PMC_ID = re.compile(r"PMC\d+", re.IGNORECASE)
_PAYWALL_MARKERS = (
    b"captcha", b"sign in", b"signin", b"log in", b"login", b"subscribe",
    b"subscription", b"access denied", b"paywall", b"purchase options",
    "登录".encode("utf-8"), "验证码".encode("utf-8"), "订阅".encode("utf-8"),
)
_TITLE_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "on", "for", "to", "with",
    "by", "from", "at", "as", "is", "are", "was", "were", "be", "been",
    "its", "this", "that", "these", "those", "into", "over", "under",
    "between", "among", "via", "using", "based",
})
_IDENTITY_OVERLAP_MIN = 0.2


class _FetchFailure(Exception):
    def __init__(self, code, message, *, retryable=False, retry_after=None, manual=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after
        self.manual = manual


class _Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# SSRF validation
# ---------------------------------------------------------------------------

def _default_resolver(host, port):
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def _ip_blocked(ip, allow_loopback_for_test):
    # Normalize IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1) to its IPv4 core first:
    # reachable-address semantics are those of the mapped IPv4 address.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return not allow_loopback_for_test
    if ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return True
    return ip.is_private or ip.is_link_local


def validate_public_https_url(url, *, resolver=None, allow_loopback_for_test=False):
    """Validate that *url* is a public HTTPS target; resolve and check every IP.

    Returns {ok, url, scheme, host, port, resolvedIps, errorCode, error}.
    ``allow_loopback_for_test`` only relaxes loopback for injected-transport
    tests; private / link-local / multicast / reserved targets stay blocked.
    """
    result = {
        "ok": False, "url": url, "scheme": None, "host": None, "port": None,
        "resolvedIps": [], "errorCode": "OA_SSRF_BLOCKED", "error": None,
    }

    def block(message, code="OA_SSRF_BLOCKED"):
        result["errorCode"] = code
        result["error"] = message
        return result

    if not isinstance(url, str) or not url:
        return block("URL 为空或类型不合法。")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return block("URL 含空白或控制字符。")
    try:
        parts = urlsplit(url)
    except ValueError:
        return block("URL 无法解析。")
    result["scheme"] = parts.scheme
    if parts.scheme != "https":
        return block("仅允许 https 协议。")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return block("URL 不允许携带 userinfo 凭证。")
    try:
        port = parts.port
    except ValueError:
        return block("URL 端口不合法。")
    if port is None:
        port = 443
    if not 1 <= port <= 65535:
        return block("URL 端口不合法。")
    host = parts.hostname
    if not host or "%" in host or "\\" in host:
        return block("URL 主机名不合法。")
    result["host"] = host
    result["port"] = port
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        ips = [literal]
    else:
        resolve = resolver or _default_resolver
        try:
            records = resolve(host, port)
        except Exception:
            return block("域名解析失败。", "OA_RESOLVE_FAILED")
        ips = []
        for record in records or []:
            raw = record if isinstance(record, str) else record[4][0]
            raw = str(raw).split("%", 1)[0]
            try:
                ips.append(ipaddress.ip_address(raw))
            except ValueError:
                return block("解析结果包含非法 IP。", "OA_RESOLVE_FAILED")
        if not ips:
            return block("域名未解析到任何 IP。", "OA_RESOLVE_FAILED")
    result["resolvedIps"] = [str(ip) for ip in ips]
    for ip in ips:
        if _ip_blocked(ip, allow_loopback_for_test):
            return block("目标解析到回环/私网/链路本地/组播/保留地址，已阻止。")
    result["ok"] = True
    result["errorCode"] = None
    result["error"] = None
    return result


# ---------------------------------------------------------------------------
# Default production transport: pinned-IP HTTPS with original Host / SNI
# ---------------------------------------------------------------------------

class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a pre-validated IP while keeping Host header and TLS SNI."""

    def __init__(self, host, pinned_ip, port, timeout):
        super().__init__(host, port=port, timeout=timeout,
                         context=ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _default_transport(url, *, headers=None, timeout=20.0, pinned_ip=None,
                       stream=False, cancel_event=None):
    parts = urlsplit(url)
    if parts.scheme != "https" or not pinned_ip:
        raise OSError("生产传输仅接受已验证的 https URL 与固定 IP。")
    conn = _PinnedHTTPSConnection(parts.hostname, pinned_ip, parts.port or 443, timeout)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    try:
        conn.request("GET", target, headers=headers or {})
        response = conn.getresponse()
    except Exception:
        conn.close()
        raise
    out_headers = {key.lower(): value for key, value in response.getheaders()}
    status = response.status
    if not stream:
        try:
            body = response.read(API_MAX_BYTES + 1)
        finally:
            conn.close()
        return {"status": status, "headers": out_headers, "body": body,
                "close": conn.close}

    def iter_chunks():
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise _Cancelled()
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        finally:
            conn.close()

    return {"status": status, "headers": out_headers, "chunks": iter_chunks(),
            "close": conn.close}


def _close_response(resp):
    if not isinstance(resp, dict):
        return
    chunks = resp.get("chunks")
    if hasattr(chunks, "close"):
        try:
            chunks.close()
        except Exception:
            pass
    close = resp.get("close")
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _retry_after_seconds(resp):
    value = (resp.get("headers") or {}).get("retry-after")
    if not value:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# PDF verification (mirrors documents.py parsing rules, OA error codes)
# ---------------------------------------------------------------------------

def _title_tokens(title):
    tokens = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", (title or "").lower())
    out = []
    for token in tokens:
        if len(token) < 3 and not "\u4e00" <= token <= "\u9fff":
            continue
        if token in _TITLE_STOPWORDS or token in out:
            continue
        out.append(token)
    return out


def _identity_mismatch(texts, row):
    """Return a mismatch reason, or None when identity is confirmed / unverifiable."""
    target_doi = doi_key(row.get("doi") or row.get("DOI") or "")
    full_text = "\n".join(texts)
    compact = re.sub(r"\s+", "", full_text.lower())
    if target_doi:
        if target_doi in compact:
            return None
        first_page = texts[0] if texts else ""
        first_dois = {doi_key(match) for match in _DOI_IN_TEXT.findall(first_page)}
        first_dois.discard("")
        if any(found != target_doi for found in first_dois):
            return "PDF 首页出现与目标不同的 DOI，疑似另一篇论文。"
    title_tokens = _title_tokens(row.get("title") or "")
    if len(title_tokens) >= 3:
        text_tokens = set(re.findall(
            r"[a-z0-9]+|[\u4e00-\u9fff]", " ".join(texts[:2]).lower()))
        overlap = sum(1 for token in title_tokens if token in text_tokens)
        if overlap / len(title_tokens) < _IDENTITY_OVERLAP_MIN:
            return "PDF 标题词汇与目标题名重合度过低且无 DOI 确认。"
    return None


def verify_pdf_bytes(content, target_row):
    """Check PDF magic, parseability, encryption, scan status and identity."""
    result = {
        "ok": False, "errorCode": None, "error": None, "pageCount": 0,
        "needsOcr": False, "sha256": None, "manual": False,
    }
    if not isinstance(content, (bytes, bytearray)) or not content:
        result.update(errorCode="OA_NOT_PDF", error="下载内容为空。")
        return result
    content = bytes(content)
    if not content.startswith(b"%PDF-"):
        head = content[:4096].lower()
        if any(marker in head for marker in _PAYWALL_MARKERS):
            result.update(errorCode="OA_PAYWALL_OR_MANUAL", manual=True,
                          error="返回的是登录/订阅/验证码页面，而非 PDF。")
        else:
            result.update(errorCode="OA_NOT_PDF",
                          error="内容不是 PDF（可能为 HTML/JSON 报错页）。")
        return result
    try:
        doc = pymupdf.open(stream=content, filetype="pdf")
    except Exception:
        result.update(errorCode="OA_NOT_PDF", error="PDF 损坏或无法解析。")
        return result
    with doc:
        if doc.is_encrypted or doc.needs_pass:
            result.update(errorCode="OA_ENCRYPTED_PDF", error="PDF 已加密，需要密码。")
            return result
        if doc.page_count == 0:
            result.update(errorCode="OA_NOT_PDF", error="PDF 不含任何页面。")
            return result
        try:
            texts = []
            any_images = False
            for index in range(doc.page_count):
                page = doc.load_page(index)
                texts.append(page.get_text("text") or "")
                any_images = any_images or bool(page.get_images(full=True))
        except Exception:
            result.update(errorCode="OA_NOT_PDF", error="PDF 页面解析失败。")
            return result
    useful_chars = sum(len(text.strip()) for text in texts)
    has_text = any(text.strip() for text in texts)
    needs_ocr = (not has_text) or (useful_chars < SCAN_TEXT_THRESHOLD and any_images)
    result.update(ok=True, pageCount=len(texts), needsOcr=needs_ocr,
                  sha256=sha256(content).hexdigest())
    if not needs_ocr:
        reason = _identity_mismatch(texts, target_row or {})
        if reason:
            result.update(ok=False, errorCode="OA_IDENTITY_MISMATCH", error=reason)
    return result


# ---------------------------------------------------------------------------
# Row field extraction / source URL helpers
# ---------------------------------------------------------------------------

def _first_field(row, *keys):
    for key in keys:
        value = row.get(key)
        if value:
            return value
    return None


def _normalize_pmcid(value):
    if not isinstance(value, str):
        return ""
    match = _PMC_ID.search(value)
    return match.group(0).upper() if match else ""


def _normalize_arxiv(value):
    if not isinstance(value, str):
        return ""
    text = re.sub(r"^arxiv\s*:\s*", "", value.strip(), flags=re.IGNORECASE)
    text = re.sub(r"\.pdf$", "", text, flags=re.IGNORECASE)
    if (re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", text)
            or re.fullmatch(r"[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?", text)):
        return text
    return ""


def _pdf_link(value):
    """Recognize PDF identifiers without treating arbitrary landing pages as PDFs."""
    if not isinstance(value, str) or not value.strip().lower().startswith("https://"):
        return ""
    value = value.strip()
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    if url.hostname in ("doi.org", "dx.doi.org"):
        return ""
    if url.path.lower().endswith((".pdf", "/pdf")):
        return value
    # MDPI article path: ISSN / volume / issue / article number.
    if url.netloc.lower() in ("www.mdpi.com", "mdpi.com") and re.fullmatch(
            r"/\d{4}-\d{3}[\dXx]/\d+/\d+/\d+/?", url.path):
        return url._replace(path=url.path.rstrip("/") + "/pdf", query="", fragment="").geturl()
    return ""


def oa_row_fields(row):
    doi = doi_key(_first_field(row, "doi", "DOI") or "")
    identifier = _first_field(row, "identifier") or ""
    if not isinstance(identifier, str):
        identifier = ""
    if not doi:
        doi = doi_key(identifier)
    arxiv = _normalize_arxiv(_first_field(row, "arxiv", "arxivId", "arxiv_id") or "")
    if not arxiv:
        match = re.match(r"^\s*arxiv\s*:\s*(\S+)", identifier, re.IGNORECASE)
        if match:
            arxiv = _normalize_arxiv(match.group(1))
    if not arxiv and doi.startswith("10.48550/arxiv."):
        arxiv = _normalize_arxiv(doi[len("10.48550/arxiv."):])
    title = _first_field(row, "title") or ""
    if not isinstance(title, str):
        title = ""
    return {
        "doi": doi,
        "title": title,
        "direct": (_first_field(row, "direct_url", "directUrl", "pdfUrl", "pdf_url")
                   or _pdf_link(identifier) or _pdf_link(row.get("url"))
                   or _pdf_link(row.get("fulltextUrl"))),
        "pmcid": _normalize_pmcid(_first_field(row, "pmcid", "pmcId", "pmc_id") or ""),
        "arxiv": arxiv,
        "repository": _first_field(row, "repository_url", "repositoryUrl",
                                   "repository_pdf_url", "repositoryPdfUrl") or "",
    }


def _pdf_urls_from_locations(data):
    urls = []
    best = data.get("best_oa_location") or {}
    if best.get("pdf_url"):
        urls.append(best["pdf_url"])
    for location in data.get("oa_locations") or []:
        url = (location or {}).get("pdf_url")
        if url and url not in urls:
            urls.append(url)
    return urls


def _pmc_from_locations(data):
    texts = []
    locations = [data.get("best_oa_location") or {}] + list(data.get("oa_locations") or [])
    for location in locations:
        for key in ("pdf_url", "landing_page_url"):
            if (location or {}).get(key):
                texts.append(str(location[key]))
    texts.extend(str(value) for value in (data.get("ids") or {}).values() if value)
    for text in texts:
        match = _PMC_ID.search(text)
        if match:
            return match.group(0).upper()
    return ""


def _filename_for(url, fields):
    base = urlsplit(url).path.rsplit("/", 1)[-1]
    if base.lower().endswith(".pdf") and len(base) > 4:
        return safe_filename(base)
    stem = fields.get("doi") or fields.get("arxiv") or fields.get("pmcid") or "fulltext"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem)
    return safe_filename(stem + ".pdf")


# ---------------------------------------------------------------------------
# Downloader
# ---------------------------------------------------------------------------

class OADownloader:
    def __init__(self, max_bytes=DEFAULT_MAX_BYTES, timeout=20.0, max_concurrency=2,
                 min_interval_sec=0.3, max_retries=2, unpaywall_email=None,
                 transport=None, resolver=None, allow_loopback_for_test=False):
        if int(max_concurrency) < 1:
            raise ValueError("max_concurrency 须为正整数。")
        self.max_bytes = int(max_bytes)
        self.timeout = float(timeout)
        self.max_retries = int(max_retries)
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.unpaywall_email = unpaywall_email
        self.allow_loopback_for_test = bool(allow_loopback_for_test)
        self._transport = transport or _default_transport
        self._resolver = resolver
        self._semaphore = threading.Semaphore(int(max_concurrency))
        self._throttle_lock = threading.Lock()
        self._host_last = {}

    # -- low-level HTTP ----------------------------------------------------

    def _check_cancel(self, cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            raise _Cancelled()

    def _sleep(self, seconds, cancel_event):
        if seconds <= 0:
            return
        if cancel_event is not None:
            cancel_event.wait(seconds)
        else:
            time.sleep(seconds)

    def _validate(self, url):
        return validate_public_https_url(
            url, resolver=self._resolver,
            allow_loopback_for_test=self.allow_loopback_for_test)

    def _throttle(self, host, cancel_event):
        with self._throttle_lock:
            now = time.monotonic()
            scheduled = max(now, self._host_last.get(host, 0.0) + self.min_interval_sec)
            self._host_last[host] = scheduled
        self._sleep(scheduled - time.monotonic(), cancel_event)

    def _single_request(self, url, headers, stream, cancel_event):
        info = self._validate(url)
        if not info["ok"]:
            raise _FetchFailure(info["errorCode"], info["error"])
        self._check_cancel(cancel_event)
        self._throttle(info["host"], cancel_event)
        safe_headers = {key: value for key, value in (headers or {}).items()
                        if key.lower() not in _SENSITIVE_HEADERS}
        try:
            resp = self._transport(
                url, headers=safe_headers, timeout=self.timeout,
                pinned_ip=info["resolvedIps"][0], stream=stream,
                cancel_event=cancel_event)
        except (TimeoutError, socket.timeout):
            raise _FetchFailure("OA_TIMEOUT", "请求超时。", retryable=True) from None
        except (OSError, http.client.HTTPException) as exc:
            raise _FetchFailure("OA_NETWORK_ERROR", f"网络错误：{exc}",
                                retryable=True) from None
        return resp

    def _follow_redirects(self, url, headers, stream, cancel_event):
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            self._check_cancel(cancel_event)
            resp = self._single_request(current, headers, stream, cancel_event)
            status = resp.get("status")
            if status in (301, 302, 303, 307, 308):
                _close_response(resp)
                location = (resp.get("headers") or {}).get("location")
                if not location:
                    raise _FetchFailure("OA_HTTP_ERROR",
                                        f"重定向缺少 Location（HTTP {status}）。")
                if hop == MAX_REDIRECTS:
                    raise _FetchFailure("OA_TOO_MANY_REDIRECTS", "重定向次数超过上限。")
                current = urljoin(current, location)
                continue
            return resp, current
        raise _FetchFailure("OA_TOO_MANY_REDIRECTS", "重定向次数超过上限。")

    def _fetch(self, url, *, headers, stream, cancel_event):
        attempt = 0
        while True:
            self._check_cancel(cancel_event)
            try:
                resp, final_url = self._follow_redirects(url, headers, stream, cancel_event)
                status = resp.get("status")
                if status == 429:
                    _close_response(resp)
                    raise _FetchFailure("OA_RATE_LIMITED", "请求被限流（HTTP 429）。",
                                        retryable=True,
                                        retry_after=_retry_after_seconds(resp))
                if isinstance(status, int) and 500 <= status < 600:
                    _close_response(resp)
                    raise _FetchFailure("OA_HTTP_ERROR", f"服务端错误（HTTP {status}）。",
                                        retryable=True,
                                        retry_after=_retry_after_seconds(resp))
                return resp, final_url
            except _FetchFailure as failure:
                if not failure.retryable or attempt >= self.max_retries:
                    raise
                delay = (failure.retry_after if failure.retry_after is not None
                         else 0.2 * (attempt + 1))
                delay = max(0.0, min(delay, RETRY_AFTER_CAP_SEC))
                attempt += 1
                self._sleep(delay, cancel_event)

    def _get_json(self, url, cancel_event):
        resp, _ = self._fetch(url, headers={"User-Agent": USER_AGENT,
                                            "Accept": "application/json"},
                              stream=False, cancel_event=cancel_event)
        status = resp.get("status")
        if status in (401, 403):
            raise _FetchFailure("OA_PAYWALL_OR_MANUAL", "元数据服务要求登录或拒绝访问。",
                                manual=True)
        if status != 200:
            raise _FetchFailure("OA_HTTP_ERROR", f"元数据查询失败（HTTP {status}）。")
        body = resp.get("body") or b""
        if len(body) > API_MAX_BYTES:
            raise _FetchFailure("OA_TOO_LARGE", "元数据响应超过大小上限。")
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise _FetchFailure("OA_BAD_RESPONSE", "元数据响应不是有效 JSON。") from None
        if not isinstance(data, dict):
            raise _FetchFailure("OA_BAD_RESPONSE", "元数据响应格式不正确。")
        return data

    def _download_bytes(self, url, cancel_event):
        resp, final_url = self._fetch(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/pdf,*/*"},
            stream=True, cancel_event=cancel_event)
        tmp_path = None
        try:
            status = resp.get("status")
            if status in (401, 403):
                raise _FetchFailure("OA_PAYWALL_OR_MANUAL",
                                    "需要登录/订阅或访问被拒绝，转人工获取。", manual=True)
            if status != 200:
                raise _FetchFailure("OA_HTTP_ERROR", f"下载失败（HTTP {status}）。")
            length = (resp.get("headers") or {}).get("content-length")
            if length and str(length).isdigit() and int(length) > self.max_bytes:
                raise _FetchFailure("OA_TOO_LARGE", "文件超过大小上限。")
            with tempfile.NamedTemporaryFile(prefix="rf-oa-", suffix=".pdf",
                                             delete=False) as handle:
                tmp_path = Path(handle.name)
                total = 0
                try:
                    for chunk in resp.get("chunks") or ():
                        self._check_cancel(cancel_event)
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > self.max_bytes:
                            raise _FetchFailure(
                                "OA_TOO_LARGE",
                                f"文件超过 {self.max_bytes} 字节上限，已中断下载。")
                        handle.write(chunk)
                except (_FetchFailure, _Cancelled):
                    raise
                except (TimeoutError, socket.timeout):
                    raise _FetchFailure("OA_TIMEOUT", "下载超时。") from None
                except (OSError, http.client.HTTPException) as exc:
                    raise _FetchFailure("OA_NETWORK_ERROR", f"下载中断：{exc}") from None
            return tmp_path.read_bytes(), final_url
        finally:
            _close_response(resp)
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    # -- public API ----------------------------------------------------------

    def fetch_fulltext(self, row, *, cancel_event=None, allowed_sources=None):
        row = row if isinstance(row, dict) else {}
        attempted, skipped = [], []
        result = {
            "ok": False, "source": None, "pdfBytes": None, "filename": None,
            "sha256": None, "pageCount": 0, "needsOcr": False,
            "attemptedSources": attempted, "skippedSources": skipped,
            "manualUrl": None, "errorCode": None, "error": None, "status": "failed",
        }
        while not self._semaphore.acquire(timeout=0.05):
            if cancel_event is not None and cancel_event.is_set():
                result.update(status="cancelled", errorCode="OA_CANCELLED",
                              error="任务已取消。")
                return result
        try:
            self._check_cancel(cancel_event)
            fields = oa_row_fields(row)
            allowed = set(allowed_sources) if allowed_sources is not None else None
            manual_url = None
            last_failure = None
            discovered_pmc = ""
            for source in SOURCE_ORDER:
                self._check_cancel(cancel_event)
                if allowed is not None and source not in allowed:
                    skipped.append({"source": source, "errorCode": "OA_SOURCE_NOT_ALLOWED",
                                    "reason": "不在允许的来源列表中。"})
                    continue
                candidates = []
                if source == "direct_url":
                    if not fields["direct"]:
                        skipped.append({"source": source, "errorCode": "OA_NO_DIRECT_URL",
                                        "reason": "记录未提供公开 PDF 直链。"})
                        continue
                    candidates = [fields["direct"]]
                elif source == "openalex":
                    if not fields["doi"]:
                        skipped.append({"source": source, "errorCode": "OA_NO_DOI",
                                        "reason": "记录缺少 DOI，无法查询 OpenAlex。"})
                        continue
                    api_url = ("https://api.openalex.org/works/https://doi.org/"
                               + quote(fields["doi"], safe="/"))
                    try:
                        work = self._get_json(api_url, cancel_event)
                    except _FetchFailure as failure:
                        attempted.append({"source": source, "url": api_url, "ok": False,
                                          "errorCode": failure.code, "error": str(failure)})
                        last_failure = failure
                        continue
                    discovered_pmc = discovered_pmc or _pmc_from_locations(work)
                    candidates = _pdf_urls_from_locations(work)
                    if not candidates:
                        attempted.append({"source": source, "url": api_url, "ok": False,
                                          "errorCode": "OA_NO_OA_LOCATION",
                                          "error": "OpenAlex 未返回开放全文 PDF 地址。"})
                        continue
                elif source == "unpaywall":
                    if not fields["doi"]:
                        skipped.append({"source": source, "errorCode": "OA_NO_DOI",
                                        "reason": "记录缺少 DOI，无法查询 Unpaywall。"})
                        continue
                    if not self.unpaywall_email:
                        skipped.append({"source": source, "errorCode": "OA_UNPAYWALL_NO_EMAIL",
                                        "reason": "未配置 Unpaywall 邮箱，显式跳过该来源。"})
                        continue
                    api_url = ("https://api.unpaywall.org/v2/"
                               + quote(fields["doi"], safe="/")
                               + "?email=" + quote(str(self.unpaywall_email), safe=""))
                    try:
                        data = self._get_json(api_url, cancel_event)
                    except _FetchFailure as failure:
                        attempted.append({"source": source, "url": api_url, "ok": False,
                                          "errorCode": failure.code, "error": str(failure)})
                        last_failure = failure
                        continue
                    discovered_pmc = discovered_pmc or _pmc_from_locations(data)
                    candidates = _pdf_urls_from_locations(data)
                    if not candidates:
                        attempted.append({"source": source, "url": api_url, "ok": False,
                                          "errorCode": "OA_NO_OA_LOCATION",
                                          "error": "Unpaywall 未返回开放全文 PDF 地址。"})
                        continue
                elif source == "pmc":
                    pmcid = fields["pmcid"] or discovered_pmc
                    if not pmcid:
                        skipped.append({"source": source, "errorCode": "OA_NO_PMCID",
                                        "reason": "记录无可定位的 PMC ID。"})
                        continue
                    candidates = [f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/"]
                elif source == "arxiv":
                    if not fields["arxiv"]:
                        skipped.append({"source": source, "errorCode": "OA_NO_ARXIV",
                                        "reason": "记录无 arXiv ID。"})
                        continue
                    candidates = [f"https://arxiv.org/pdf/{fields['arxiv']}.pdf"]
                elif source == "repository":
                    if not fields["repository"]:
                        skipped.append({"source": source, "errorCode": "OA_NO_REPOSITORY",
                                        "reason": "记录未提供公开机构库地址。"})
                        continue
                    candidates = [fields["repository"]]
                for url in candidates[:MAX_CANDIDATES_PER_SOURCE]:
                    self._check_cancel(cancel_event)
                    try:
                        content, final_url = self._download_bytes(url, cancel_event)
                    except _FetchFailure as failure:
                        attempted.append({"source": source, "url": url, "ok": False,
                                          "errorCode": failure.code, "error": str(failure)})
                        if failure.manual and manual_url is None:
                            manual_url = url
                        last_failure = failure
                        continue
                    verdict = verify_pdf_bytes(content, {**row, "doi": fields["doi"]})
                    if not verdict["ok"]:
                        attempted.append({"source": source, "url": url, "ok": False,
                                          "errorCode": verdict["errorCode"],
                                          "error": verdict["error"]})
                        if verdict["manual"] and manual_url is None:
                            manual_url = url
                        last_failure = _FetchFailure(verdict["errorCode"], verdict["error"])
                        continue
                    attempted.append({"source": source, "url": url, "ok": True})
                    result.update(
                        ok=True, source=source, pdfBytes=content,
                        filename=_filename_for(final_url, fields),
                        sha256=verdict["sha256"], pageCount=verdict["pageCount"],
                        needsOcr=verdict["needsOcr"], status="downloaded",
                        errorCode=None, error=None)
                    return result
            if manual_url is not None:
                result.update(status="manual_required", errorCode="OA_PAYWALL_OR_MANUAL",
                              error="来源需要登录/订阅或人工获取。", manualUrl=manual_url)
            elif last_failure is not None:
                result.update(status="failed", errorCode=last_failure.code,
                              error=str(last_failure))
            else:
                result.update(status="failed", errorCode="OA_NO_SOURCE",
                              error="没有可用的开放全文来源。")
            return result
        except _Cancelled:
            result.update(status="cancelled", errorCode="OA_CANCELLED", error="任务已取消。")
            return result
        finally:
            self._semaphore.release()
