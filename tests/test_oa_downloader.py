"""OADownloader tests: fully offline via injected transport / resolver mocks.

No real network access, no Zotero client contact. Temp downloads are redirected
into a per-test directory so cleanup can be asserted.
"""

from hashlib import sha256
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlsplit

import pymupdf

from workbench.services import oa_downloader
from workbench.services.oa_downloader import (
    OADownloader, validate_public_https_url, verify_pdf_bytes,
)


PUBLIC_IP = "93.184.216.34"
TITLE = "Neural temperature compensation for pressure sensors"
DOI = "10.1234/target"
DIRECT_URL = "https://oa.example/paper.pdf"
OPENALEX_URL = "https://api.openalex.org/works/https://doi.org/" + DOI
ARXIV_URL = "https://arxiv.org/pdf/2401.00001.pdf"
EMPTY_OA = b'{"best_oa_location": null, "oa_locations": []}'
BODY = (
    "This study evaluates neural compensation methods for pressure sensors. "
    "Experiments show improved accuracy across temperature ranges. "
) * 6


def make_pdf(text):
    doc = pymupdf.open()
    page = doc.new_page()
    if page.insert_textbox(pymupdf.Rect(40, 40, 555, 800), text, fontsize=9) < 0:
        raise AssertionError("synthetic text does not fit the page")
    data = doc.tobytes()
    doc.close()
    return data


def good_pdf():
    return make_pdf(TITLE + "\n" + BODY + "\nDOI: " + DOI)


def wrong_doi_pdf():
    return make_pdf("An entirely different study on unrelated topics.\n" + BODY
                    + "\nDOI: 10.9999/other")


def wrong_title_pdf():
    return make_pdf("Quantum chromodynamics lattice simulations of hadron spectra. " * 10)


def scanned_pdf():
    doc = pymupdf.open()
    page = doc.new_page()
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 16, 16))
    pixmap.clear_with(120)
    page.insert_image(pymupdf.Rect(50, 50, 200, 200), pixmap=pixmap)
    data = doc.tobytes()
    doc.close()
    return data


def encrypted_pdf():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "secret text")
    data = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user")
    doc.close()
    return data


CORRUPT_PDF = b"%PDF-1.7\nthis is not a real pdf body at all"
HTML_LOGIN = (b"<!DOCTYPE html><html><head><title>Sign in</title></head>"
              b"<body>Please login to access this article. captcha required.</body></html>")
HTML_PLAIN = b"<!DOCTYPE html><html><body>Article landing page without any pdf.</body></html>"
JSON_ERROR = b'{"error": "not found"}'


def resp(status=200, body=b"", headers=None, chunks=None):
    out = {"status": status, "headers": {k.lower(): v for k, v in (headers or {}).items()}}
    if chunks is not None:
        out["chunks"] = chunks
        out["body"] = b"".join(chunks) if isinstance(chunks, list) else b""
    else:
        out["body"] = body
        out["chunks"] = [body] if body else []
    return out


def pdf_resp(data, status=200, headers=None):
    return resp(status=status, chunks=[data], headers=headers)


class MockTransport:
    """Injectable transport. Routes: url -> response dict | list | Exception | callable."""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.calls = []

    def __call__(self, url, *, headers=None, timeout=None, pinned_ip=None,
                 stream=False, cancel_event=None):
        lowered = {key.lower(): value for key, value in (headers or {}).items()}
        for sensitive in ("authorization", "cookie", "proxy-authorization", "x-api-key"):
            assert sensitive not in lowered, f"sensitive header {sensitive} sent to {url}"
        assert "23119" not in url, "must never contact the Zotero local client"
        host = urlsplit(url).hostname
        assert host not in ("127.0.0.1", "::1", "localhost"), "must never contact loopback"
        record = {"url": url, "headers": dict(lowered), "pinned_ip": pinned_ip,
                  "stream": stream, "time": time.monotonic()}
        self.calls.append(record)
        assert url in self.routes, f"unexpected request to {url}"
        spec = self.routes[url]
        if isinstance(spec, list):
            item = spec.pop(0) if len(spec) > 1 else spec[0]
        else:
            item = spec
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(url, record)
        return item


def make_resolver(mapping=None):
    mapping = mapping or {}

    def resolver(host, port):
        return list(mapping.get(host, [PUBLIC_IP]))

    return resolver


def make_downloader(routes, *, resolver=None, **kwargs):
    kwargs.setdefault("min_interval_sec", 0)
    kwargs.setdefault("timeout", 1.0)
    transport = MockTransport(routes)
    downloader = OADownloader(transport=transport,
                              resolver=resolver or make_resolver(), **kwargs)
    return downloader, transport


class ValidateUrlTest(unittest.TestCase):
    def test_rejects_non_https_schemes(self):
        for url in ("http://example.com/a.pdf", "file:///etc/passwd",
                    "ftp://example.com/a.pdf", "data:application/pdf;base64,AA==",
                    "javascript:alert(1)", "//example.com/a.pdf"):
            info = validate_public_https_url(url, resolver=make_resolver())
            self.assertFalse(info["ok"], url)
            self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")

    def test_rejects_userinfo(self):
        info = validate_public_https_url("https://user:pass@example.com/a.pdf",
                                         resolver=make_resolver())
        self.assertFalse(info["ok"])
        self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")

    def test_rejects_control_chars_and_whitespace(self):
        for url in ("https://exa\tmple.com/a.pdf", "https://example.com/a\nb.pdf",
                    "https://example.com/\x00", "https://example .com/a.pdf"):
            info = validate_public_https_url(url, resolver=make_resolver())
            self.assertFalse(info["ok"], url)
            self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")

    def test_rejects_invalid_ports(self):
        for url in ("https://example.com:99999/a.pdf", "https://example.com:abc/a.pdf",
                    "https://example.com:0/a.pdf"):
            info = validate_public_https_url(url, resolver=make_resolver())
            self.assertFalse(info["ok"], url)
            self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")

    def test_rejects_private_and_special_ipv4(self):
        for ip in ("10.0.0.1", "192.168.1.1", "172.16.0.1", "127.0.0.1",
                   "169.254.1.1", "224.0.0.1", "240.0.0.1", "0.0.0.0"):
            info = validate_public_https_url(
                "https://oa.example/a.pdf", resolver=make_resolver({"oa.example": [ip]}))
            self.assertFalse(info["ok"], ip)
            self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")

    def test_rejects_private_and_mapped_ipv6(self):
        for ip in ("::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
                   "::ffff:169.254.1.1"):
            info = validate_public_https_url(
                "https://oa.example/a.pdf", resolver=make_resolver({"oa.example": [ip]}))
            self.assertFalse(info["ok"], ip)
            self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")

    def test_rejects_when_any_resolved_ip_is_private(self):
        info = validate_public_https_url(
            "https://oa.example/a.pdf",
            resolver=make_resolver({"oa.example": [PUBLIC_IP, "192.168.1.1"]}))
        self.assertFalse(info["ok"])
        self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")

    def test_public_url_ok(self):
        info = validate_public_https_url("https://oa.example:8443/a.pdf",
                                         resolver=make_resolver())
        self.assertTrue(info["ok"])
        self.assertEqual(info["scheme"], "https")
        self.assertEqual(info["host"], "oa.example")
        self.assertEqual(info["port"], 8443)
        self.assertEqual(info["resolvedIps"], [PUBLIC_IP])
        self.assertIsNone(info["errorCode"])

    def test_ip_literals_bypass_resolver_but_stay_checked(self):
        def resolver(host, port):
            raise AssertionError("resolver must not be called for IP literals")

        for url in ("https://127.0.0.1/a.pdf", "https://[::1]/a.pdf", "https://10.1.2.3/a.pdf"):
            info = validate_public_https_url(url, resolver=resolver)
            self.assertFalse(info["ok"], url)
            self.assertEqual(info["errorCode"], "OA_SSRF_BLOCKED")
        info = validate_public_https_url("https://8.8.8.8/a.pdf", resolver=resolver)
        self.assertTrue(info["ok"])
        self.assertEqual(info["resolvedIps"], ["8.8.8.8"])

    def test_allow_loopback_for_test_only_relaxes_loopback(self):
        for ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            info = validate_public_https_url(
                "https://oa.example/a.pdf", resolver=make_resolver({"oa.example": [ip]}),
                allow_loopback_for_test=True)
            self.assertTrue(info["ok"], ip)
        info = validate_public_https_url(
            "https://oa.example/a.pdf", resolver=make_resolver({"oa.example": ["192.168.1.1"]}),
            allow_loopback_for_test=True)
        self.assertFalse(info["ok"])

    def test_resolver_failure_and_empty_resolution(self):
        def failing(host, port):
            raise socket.gaierror("no such host")

        info = validate_public_https_url("https://oa.example/a.pdf", resolver=failing)
        self.assertFalse(info["ok"])
        self.assertEqual(info["errorCode"], "OA_RESOLVE_FAILED")
        info = validate_public_https_url("https://oa.example/a.pdf",
                                         resolver=lambda host, port: [])
        self.assertEqual(info["errorCode"], "OA_RESOLVE_FAILED")

    def test_getaddrinfo_style_records(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 443))]
        info = validate_public_https_url("https://oa.example/a.pdf",
                                         resolver=lambda host, port: records)
        self.assertTrue(info["ok"])
        self.assertEqual(info["resolvedIps"], [PUBLIC_IP])


class DownloaderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_tempdir = tempfile.tempdir
        tempfile.tempdir = self._tmp.name

        def restore():
            tempfile.tempdir = self._old_tempdir

        self.addCleanup(restore)
        # No DOI by default: failing direct links must not trigger metadata lookups.
        self.row = {"title": TITLE, "direct_url": DIRECT_URL}

    def assert_temp_clean(self):
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])

    # -- happy path ----------------------------------------------------------

    def test_download_success(self):
        data = good_pdf()
        downloader, transport = make_downloader({DIRECT_URL: pdf_resp(data)})
        result = downloader.fetch_fulltext(dict(self.row, doi=DOI))
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "downloaded")
        self.assertEqual(result["source"], "direct_url")
        self.assertEqual(result["pdfBytes"], data)
        self.assertEqual(result["sha256"], sha256(data).hexdigest())
        self.assertEqual(result["pageCount"], 1)
        self.assertFalse(result["needsOcr"])
        self.assertEqual(result["filename"], "paper.pdf")
        self.assertIsNone(result["errorCode"])
        self.assertEqual(transport.calls[0]["pinned_ip"], PUBLIC_IP)
        self.assertEqual(urlsplit(transport.calls[0]["url"]).hostname, "oa.example")
        self.assert_temp_clean()

    def test_repository_source(self):
        data = good_pdf()
        row = {"title": TITLE, "repository_url": "https://repo.example/bitstream.pdf"}
        downloader, _ = make_downloader({"https://repo.example/bitstream.pdf": pdf_resp(data)})
        result = downloader.fetch_fulltext(row)
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "repository")

    # -- content verification --------------------------------------------------

    def test_html_login_page_is_manual(self):
        downloader, _ = make_downloader({DIRECT_URL: resp(body=HTML_LOGIN)})
        result = downloader.fetch_fulltext(self.row)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "manual_required")
        self.assertEqual(result["errorCode"], "OA_PAYWALL_OR_MANUAL")
        self.assertEqual(result["manualUrl"], DIRECT_URL)
        self.assertIsNone(result["pdfBytes"])
        self.assert_temp_clean()

    def test_plain_html_masquerading_as_pdf(self):
        downloader, _ = make_downloader({DIRECT_URL: resp(body=HTML_PLAIN)})
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "OA_NOT_PDF")
        self.assert_temp_clean()

    def test_json_error_body(self):
        downloader, _ = make_downloader({DIRECT_URL: resp(body=JSON_ERROR)})
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_NOT_PDF")

    def test_corrupt_pdf(self):
        downloader, _ = make_downloader({DIRECT_URL: pdf_resp(CORRUPT_PDF)})
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_NOT_PDF")
        self.assertFalse(result["ok"])
        self.assert_temp_clean()

    def test_encrypted_pdf(self):
        downloader, _ = make_downloader({DIRECT_URL: pdf_resp(encrypted_pdf())})
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_ENCRYPTED_PDF")
        self.assertFalse(result["ok"])

    def test_wrong_doi_identity_mismatch(self):
        downloader, _ = make_downloader({
            DIRECT_URL: pdf_resp(wrong_doi_pdf()),
            OPENALEX_URL: resp(body=EMPTY_OA)})
        result = downloader.fetch_fulltext(dict(self.row, doi=DOI))
        self.assertEqual(result["errorCode"], "OA_IDENTITY_MISMATCH")
        self.assertFalse(result["ok"])
        self.assertIsNone(result["pdfBytes"])
        self.assertEqual(result["status"], "failed")

    def test_wrong_title_without_doi_confirmation(self):
        downloader, _ = make_downloader({
            DIRECT_URL: pdf_resp(wrong_title_pdf()),
            OPENALEX_URL: resp(body=EMPTY_OA)})
        result = downloader.fetch_fulltext(dict(self.row, doi=DOI))
        self.assertEqual(result["errorCode"], "OA_IDENTITY_MISMATCH")

    def test_target_doi_confirms_despite_cited_dois(self):
        data = make_pdf(TITLE + "\n" + BODY + "\nDOI: " + DOI
                        + "\nReferences: prior work 10.5555/cited and 10.7777/another")
        downloader, _ = make_downloader({DIRECT_URL: pdf_resp(data)})
        result = downloader.fetch_fulltext(dict(self.row, doi=DOI))
        self.assertTrue(result["ok"])

    def test_scanned_pdf_needs_ocr(self):
        downloader, _ = make_downloader({DIRECT_URL: pdf_resp(scanned_pdf())})
        result = downloader.fetch_fulltext(self.row)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "downloaded")
        self.assertTrue(result["needsOcr"])

    def test_verify_pdf_bytes_empty(self):
        verdict = verify_pdf_bytes(b"", self.row)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["errorCode"], "OA_NOT_PDF")

    # -- size limits / temp cleanup -------------------------------------------

    def test_streaming_size_limit_aborts_and_cleans(self):
        chunks = [b"%PDF-" + b"a" * 600, b"b" * 600]
        downloader, _ = make_downloader({DIRECT_URL: resp(chunks=chunks)}, max_bytes=1000)
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_TOO_LARGE")
        self.assertFalse(result["ok"])
        self.assert_temp_clean()

    def test_content_length_precheck(self):
        def never_chunks():
            raise AssertionError("body must not be consumed when content-length exceeds limit")
            yield b""

        downloader, _ = make_downloader(
            {DIRECT_URL: resp(chunks=never_chunks(),
                              headers={"Content-Length": "99999999"})},
            max_bytes=1000)
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_TOO_LARGE")
        self.assert_temp_clean()

    # -- retries / rate limiting / timeout -------------------------------------

    def test_429_retry_then_success(self):
        data = good_pdf()
        downloader, transport = make_downloader(
            {DIRECT_URL: [resp(status=429, headers={"Retry-After": "0"}), pdf_resp(data)]})
        result = downloader.fetch_fulltext(self.row)
        self.assertTrue(result["ok"])
        self.assertEqual(len(transport.calls), 2)

    def test_429_exhausted(self):
        downloader, transport = make_downloader(
            {DIRECT_URL: resp(status=429)}, max_retries=2)
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_RATE_LIMITED")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(transport.calls), 3)

    def test_retry_after_capped_at_10s(self):
        data = good_pdf()
        downloader, _ = make_downloader(
            {DIRECT_URL: [resp(status=429, headers={"Retry-After": "999"}), pdf_resp(data)]})
        with mock.patch("time.sleep") as sleep:
            result = downloader.fetch_fulltext(self.row)
        self.assertTrue(result["ok"])
        sleep.assert_called_once_with(10.0)

    def test_5xx_retry_then_success(self):
        data = good_pdf()
        downloader, transport = make_downloader(
            {DIRECT_URL: [resp(status=503), pdf_resp(data)]})
        result = downloader.fetch_fulltext(self.row)
        self.assertTrue(result["ok"])
        self.assertEqual(len(transport.calls), 2)

    def test_timeout_exhausted(self):
        downloader, transport = make_downloader(
            {DIRECT_URL: TimeoutError("timed out")}, max_retries=2)
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_TIMEOUT")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(transport.calls), 3)

    def test_403_is_manual_not_retried(self):
        downloader, transport = make_downloader({DIRECT_URL: resp(status=403)})
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["status"], "manual_required")
        self.assertEqual(result["errorCode"], "OA_PAYWALL_OR_MANUAL")
        self.assertEqual(result["manualUrl"], DIRECT_URL)
        self.assertEqual(len(transport.calls), 1)

    # -- SSRF at request / redirect time ---------------------------------------

    def test_non_https_direct_url_blocked_before_any_request(self):
        downloader, transport = make_downloader({})
        result = downloader.fetch_fulltext(dict(self.row, direct_url="http://oa.example/paper.pdf"))
        self.assertEqual(result["errorCode"], "OA_SSRF_BLOCKED")
        self.assertEqual(transport.calls, [])

    def test_userinfo_url_blocked(self):
        downloader, transport = make_downloader({})
        result = downloader.fetch_fulltext(
            dict(self.row, direct_url="https://user:pass@oa.example/paper.pdf"))
        self.assertEqual(result["errorCode"], "OA_SSRF_BLOCKED")
        self.assertEqual(transport.calls, [])

    def test_private_resolution_blocked(self):
        downloader, transport = make_downloader(
            {}, resolver=make_resolver({"oa.example": ["10.0.0.1"]}))
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_SSRF_BLOCKED")
        self.assertEqual(transport.calls, [])

    def test_redirect_to_http_blocked(self):
        downloader, transport = make_downloader(
            {DIRECT_URL: resp(status=302, headers={
                "Location": "http://oa.example/elsewhere.pdf"})})
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_SSRF_BLOCKED")
        self.assertEqual(len(transport.calls), 1)

    def test_redirect_to_private_host_blocked(self):
        downloader, transport = make_downloader(
            {DIRECT_URL: resp(status=302, headers={
                "Location": "https://internal.example/secret.pdf"})},
            resolver=make_resolver({"internal.example": ["192.168.1.1"]}))
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_SSRF_BLOCKED")
        self.assertEqual(len(transport.calls), 1)

    def test_redirect_to_loopback_literal_blocked(self):
        downloader, transport = make_downloader(
            {DIRECT_URL: resp(status=302, headers={
                "Location": "https://127.0.0.1:23119/api/"})})
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_SSRF_BLOCKED")
        self.assertEqual(len(transport.calls), 1)

    def test_redirect_to_ipv4_mapped_loopback_blocked(self):
        downloader, transport = make_downloader(
            {DIRECT_URL: resp(status=302, headers={
                "Location": "https://mapped.example/a.pdf"})},
            resolver=make_resolver({"mapped.example": ["::ffff:127.0.0.1"]}))
        result = downloader.fetch_fulltext(self.row)
        self.assertEqual(result["errorCode"], "OA_SSRF_BLOCKED")
        self.assertEqual(len(transport.calls), 1)

    def test_safe_redirect_followed_and_revalidated(self):
        data = good_pdf()
        resolver_calls = []

        def resolver(host, port):
            resolver_calls.append(host)
            return [PUBLIC_IP]

        downloader, transport = make_downloader(
            {DIRECT_URL: resp(status=302, headers={
                "Location": "https://cdn.example/final.pdf"}),
             "https://cdn.example/final.pdf": pdf_resp(data)},
            resolver=resolver)
        result = downloader.fetch_fulltext(self.row)
        self.assertTrue(result["ok"])
        self.assertEqual(result["filename"], "final.pdf")
        self.assertEqual([call["url"] for call in transport.calls],
                         [DIRECT_URL, "https://cdn.example/final.pdf"])
        self.assertIn("oa.example", resolver_calls)
        self.assertIn("cdn.example", resolver_calls)
        for call in transport.calls:
            self.assertNotIn("authorization", call["headers"])
            self.assertNotIn("cookie", call["headers"])

    def test_redirect_chain_limit(self):
        routes = {}
        for index in range(7):
            routes[f"https://oa.example/r{index}.pdf"] = resp(
                status=302, headers={"Location": f"https://oa.example/r{index + 1}.pdf"})
        downloader, transport = make_downloader(routes)
        result = downloader.fetch_fulltext(
            dict(self.row, direct_url="https://oa.example/r0.pdf"))
        self.assertEqual(result["errorCode"], "OA_TOO_MANY_REDIRECTS")
        self.assertEqual(len(transport.calls), 6)

    def test_pinned_connection_keeps_host_and_sni(self):
        conn = oa_downloader._PinnedHTTPSConnection("oa.example", PUBLIC_IP, 443, 5)
        with mock.patch.object(oa_downloader.socket, "create_connection") as create, \
                mock.patch.object(conn._context, "wrap_socket") as wrap:
            create.return_value = mock.sentinel.sock
            wrap.return_value = mock.sentinel.tls
            conn.connect()
        create.assert_called_once_with((PUBLIC_IP, 443), 5)
        wrap.assert_called_once_with(mock.sentinel.sock, server_hostname="oa.example")
        self.assertEqual(conn.host, "oa.example")

    # -- source strategy ---------------------------------------------------------

    def test_publisher_link_in_identifier(self):
        page = "https://www.mdpi.com/1234-5678/12/3/45"
        direct = "https://oa.example/article/" + DOI + ".pdf"
        for identifier, expected in [(page, page + "/pdf"), (direct, direct)]:
            with self.subTest(identifier=identifier):
                downloader, transport = make_downloader({expected: pdf_resp(good_pdf())})
                result = downloader.fetch_fulltext({"title": TITLE, "identifier": identifier})
                self.assertTrue(result["ok"])
                self.assertEqual([request["url"] for request in transport.calls], [expected])

    def test_pdf_identifier_fallback_uses_doi_without_file_extension(self):
        direct = "https://oa.example/article/" + DOI + ".pdf?download=1"
        downloader, transport = make_downloader({
            direct: resp(404),
            OPENALEX_URL: resp(body=json.dumps({"best_oa_location": {"pdf_url": DIRECT_URL}}).encode()),
            DIRECT_URL: pdf_resp(good_pdf()),
        })
        result = downloader.fetch_fulltext({"title": TITLE, "identifier": direct})
        self.assertTrue(result["ok"])
        self.assertEqual([c["url"] for c in transport.calls], [direct, OPENALEX_URL, DIRECT_URL])

    def test_openalex_pdf_url_used(self):
        data = good_pdf()
        work = {"best_oa_location": {"pdf_url": DIRECT_URL}, "oa_locations": []}
        downloader, transport = make_downloader({
            OPENALEX_URL: resp(body=json.dumps(work).encode()),
            DIRECT_URL: pdf_resp(data)})
        result = downloader.fetch_fulltext({"doi": DOI, "title": TITLE})
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "openalex")
        self.assertEqual(transport.calls[0]["url"], OPENALEX_URL)

    def test_unpaywall_no_email_skipped_explicitly_and_arxiv_used(self):
        data = make_pdf(TITLE + "\n" + BODY)
        downloader, transport = make_downloader({
            OPENALEX_URL: resp(body=EMPTY_OA),
            ARXIV_URL: pdf_resp(data)})
        row = {"doi": DOI, "title": TITLE, "arxiv": "arXiv:2401.00001"}
        result = downloader.fetch_fulltext(row)
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "arxiv")
        skipped = {item["source"]: item for item in result["skippedSources"]}
        self.assertEqual(skipped["unpaywall"]["errorCode"], "OA_UNPAYWALL_NO_EMAIL")
        self.assertFalse(any("unpaywall" in call["url"] for call in transport.calls))
        attempted = [item["source"] for item in result["attemptedSources"]]
        self.assertEqual(attempted, ["openalex", "arxiv"])

    def test_unpaywall_with_email(self):
        data = good_pdf()
        api = "https://api.unpaywall.org/v2/" + DOI + "?email=oa%40example.org"
        payload = {"best_oa_location": {"pdf_url": DIRECT_URL}}
        downloader, transport = make_downloader({
            OPENALEX_URL: resp(body=EMPTY_OA),
            api: resp(body=json.dumps(payload).encode()),
            DIRECT_URL: pdf_resp(data)},
            unpaywall_email="oa@example.org")
        result = downloader.fetch_fulltext({"doi": DOI, "title": TITLE})
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "unpaywall")
        self.assertIn(api, [call["url"] for call in transport.calls])

    def test_pmc_source_from_row(self):
        data = good_pdf()
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123456/pdf/"
        downloader, _ = make_downloader({
            OPENALEX_URL: resp(body=EMPTY_OA),
            url: pdf_resp(data)})
        result = downloader.fetch_fulltext({"doi": DOI, "title": TITLE, "pmcid": "PMC123456"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "pmc")
        self.assertEqual(result["filename"], "10.1234_target.pdf")

    def test_pmc_discovered_from_openalex_landing(self):
        data = good_pdf()
        work = {"best_oa_location": None, "oa_locations": [
            {"pdf_url": None,
             "landing_page_url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC999/"}]}
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC999/pdf/"
        downloader, _ = make_downloader({
            OPENALEX_URL: resp(body=json.dumps(work).encode()),
            url: pdf_resp(data)})
        result = downloader.fetch_fulltext({"doi": DOI, "title": TITLE})
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "pmc")

    def test_fallback_across_sources(self):
        data = make_pdf(TITLE + "\n" + BODY)
        downloader, transport = make_downloader({
            DIRECT_URL: resp(body=HTML_LOGIN),
            OPENALEX_URL: resp(body=EMPTY_OA),
            ARXIV_URL: pdf_resp(data)})
        row = dict(self.row, doi=DOI, arxiv="2401.00001")
        result = downloader.fetch_fulltext(row)
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "arxiv")
        failures = [item for item in result["attemptedSources"] if not item["ok"]]
        self.assertEqual(failures[0]["source"], "direct_url")
        self.assertEqual(failures[0]["errorCode"], "OA_PAYWALL_OR_MANUAL")
        self.assertEqual(len(transport.calls), 3)

    def test_no_source_available(self):
        downloader, transport = make_downloader({})
        result = downloader.fetch_fulltext({})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errorCode"], "OA_NO_SOURCE")
        self.assertEqual(transport.calls, [])

    def test_allowed_sources_restriction(self):
        data = make_pdf(TITLE + "\n" + BODY)
        downloader, transport = make_downloader({ARXIV_URL: pdf_resp(data)})
        row = dict(self.row, arxiv="2401.00001")
        result = downloader.fetch_fulltext(row, allowed_sources=["arxiv"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["source"], "arxiv")
        skipped = {item["source"]: item["errorCode"] for item in result["skippedSources"]}
        self.assertEqual(skipped["direct_url"], "OA_SOURCE_NOT_ALLOWED")
        self.assertEqual(len(transport.calls), 1)

    # -- cancellation ----------------------------------------------------------

    def test_cancel_before_start(self):
        event = threading.Event()
        event.set()
        downloader, transport = make_downloader({DIRECT_URL: pdf_resp(good_pdf())})
        result = downloader.fetch_fulltext(self.row, cancel_event=event)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["errorCode"], "OA_CANCELLED")
        self.assertEqual(transport.calls, [])

    def test_cancel_mid_stream_cleans_temp(self):
        event = threading.Event()

        def chunks():
            yield b"%PDF-" + b"a" * 100
            event.set()
            yield b"b" * 100

        downloader, _ = make_downloader({DIRECT_URL: resp(chunks=chunks())})
        result = downloader.fetch_fulltext(self.row, cancel_event=event)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["errorCode"], "OA_CANCELLED")
        self.assert_temp_clean()

    # -- throttling / concurrency ------------------------------------------------

    def test_min_interval_per_host(self):
        data = good_pdf()
        downloader, transport = make_downloader(
            {DIRECT_URL: resp(status=302, headers={
                "Location": "https://oa.example/final.pdf"}),
             "https://oa.example/final.pdf": pdf_resp(data)},
            min_interval_sec=0.1)
        result = downloader.fetch_fulltext(self.row)
        self.assertTrue(result["ok"])
        self.assertEqual(len(transport.calls), 2)
        gap = transport.calls[1]["time"] - transport.calls[0]["time"]
        self.assertGreaterEqual(gap, 0.09)

    def test_concurrency_semaphore(self):
        data = good_pdf()
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}

        def slow(url, record):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.05)
            with lock:
                state["active"] -= 1
            return pdf_resp(data)

        routes = {"https://oa.example/a.pdf": slow, "https://oa.example/b.pdf": slow}
        downloader, _ = make_downloader(routes, max_concurrency=1)
        results = []

        def run(url):
            results.append(downloader.fetch_fulltext(dict(self.row, direct_url=url)))

        threads = [threading.Thread(target=run, args=(url,)) for url in routes]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(item["ok"] for item in results))
        self.assertEqual(state["peak"], 1)


if __name__ == "__main__":
    unittest.main()
