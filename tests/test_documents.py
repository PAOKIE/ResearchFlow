"""DocumentStore tests with purely in-memory synthetic PDFs, temp SQLite and no network."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

import pymupdf

from workbench.services.documents import (
    DocumentStore, chunk_page_text, detect_header_footer, detect_parse_quality,
    detect_sections, find_quote_span, normalize_for_match, normalize_with_offsets,
    probe_ocr_engine, run_optional_ocr, safe_filename,
)
from workbench.services.tasks import ApiError


IMAGE = "__IMAGE_PAGE__"
ENGLISH = "Neural networks improve temperature compensation accuracy in sensor systems. " * 20
CHINESE = "本研究提出一种基于神经网络的温度补偿方法，实验结果显著优于传统方案。" * 20
ID_PATTERN_LEN = 32
SCIENTIFIC_TOKENS = (
    "MAE = 0.09 kPa",
    "RMSE = 0.18% FS",
    "R² = 0.996",
    "R2 = 0.996",
    "±0.05 Pa",
    "95% CI",
    "p < 0.05",
    "10⁻³",
    "25 °C",
    "0.5–2.5 V",
    "-40℃ 到 85℃",
    "MLP/SVR/RLS/RBF/MEMS/ANN",
    "α/β/γ/δ/ε/μ/σ/Δ/Ω",
)
SCIENTIFIC_TEXT = (
    "The proposed differential pressure sensor was evaluated carefully. "
    "MAE = 0.09 kPa and RMSE = 0.18% FS were obtained, with R² = 0.996 and R2 = 0.996. "
    "The resolution reached ±0.05 Pa, 95% CI was narrow, p < 0.05, and noise was 10⁻³. "
    "Tests covered 25 °C ambient, 0.5–2.5 V supply, and -40℃ 到 85℃ operation. "
    "Models MLP/SVR/RLS/RBF/MEMS/ANN were compared using α/β/γ/δ/ε/μ/σ/Δ/Ω coefficients. "
) * 5


def make_two_column_pdf():
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    text = (
        "Pressure sensors with neural compensation achieve accurate readings "
        "in varied environments. "
    ) * 3
    rects = (
        pymupdf.Rect(40, 40, 280, 200), pymupdf.Rect(40, 230, 280, 400),
        pymupdf.Rect(40, 430, 280, 600), pymupdf.Rect(315, 40, 555, 200),
        pymupdf.Rect(315, 230, 555, 400), pymupdf.Rect(315, 430, 555, 600),
    )
    for rect in rects:
        page.insert_textbox(rect, text, fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data


def make_pdf(specs):
    doc = pymupdf.open()
    for spec in specs:
        page = doc.new_page()
        if spec == IMAGE:
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 16, 16))
            pixmap.clear_with(120)
            page.insert_image(pymupdf.Rect(50, 50, 200, 200), pixmap=pixmap)
        elif spec:
            rect = pymupdf.Rect(40, 40, 555, 800)
            if page.insert_textbox(rect, spec, fontsize=9, fontname="china-s") < 0:
                raise AssertionError("synthetic text does not fit the page")
    data = doc.tobytes()
    doc.close()
    return data


def make_encrypted_pdf():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "secret text")
    data = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user")
    doc.close()
    return data


class DocumentTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "projects.sqlite3"
        self.storage = self.root / "documents"
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("""
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, updated TEXT NOT NULL,
                    revision INTEGER NOT NULL, payload TEXT NOT NULL
                )
            """)
            self.pid_a, self.pid_b = uuid4().hex, uuid4().hex
            for pid in (self.pid_a, self.pid_b):
                db.execute("INSERT INTO projects VALUES (?, ?, ?, ?, ?)",
                           (pid, "合成项目", "2026-01-01T00:00:00", 1, json.dumps({})))
        self.store = DocumentStore(self.db_path, self.storage)

    def connect(self):
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    def upload(self, data=None, *, pid=None, filename="paper.pdf", **kwargs):
        return self.store.upload_pdf(pid or self.pid_a, filename,
                                     data if data is not None else make_pdf(["Synthetic study."]),
                                     **kwargs)

    def assert_api_error(self, status, code, fn, *args, **kwargs):
        with self.assertRaises(ApiError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.status, status)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def pdf_files(self):
        return sorted(self.storage.rglob("*.pdf"))

    # --- upload & per-page retrospection ---------------------------------

    def test_multilingual_upload_and_exact_chunk_retrospection(self):
        data = make_pdf([ENGLISH, CHINESE, "", "结论：温度补偿有效。"])
        result = self.upload(data, screening_row_id="s0", report_id="R0001")
        self.assertEqual(result["httpStatus"], 201)
        self.assertFalse(result["deduplicated"])
        self.assertEqual(result["status"], "parsed")
        self.assertFalse(result["ocrRequired"])
        self.assertEqual(result["pageCount"], 4)
        self.assertEqual(result["blankPages"], [3])
        self.assertEqual(result["sha256"], sha256(data).hexdigest())
        self.assertEqual(result["byteSize"], len(data))
        self.assertEqual(result["links"], [{"screeningRowId": "s0", "reportId": "R0001"}])
        doc = result["documentId"]
        self.assertRegex(doc, r"^[a-f0-9]{32}$")

        page1 = self.store.get_page(doc, self.pid_a, 1)
        page2 = self.store.get_page(doc, self.pid_a, 2)
        page3 = self.store.get_page(doc, self.pid_a, 3)
        page4 = self.store.get_page(doc, self.pid_a, 4)
        self.assertIn("Neural networks", page1["textContent"])
        self.assertIn("神经网络", page2["textContent"])
        self.assertTrue(page3["isBlank"])
        self.assertEqual(page3["chunks"], [])
        self.assertIn("温度补偿有效", page4["textContent"])
        self.assertGreaterEqual(len(page1["chunks"]), 2)
        self.assertEqual(result["chunkCount"],
                         sum(len(p["chunks"]) for p in (page1, page2, page3, page4)))

        all_pages = {p["pageNumber"]: p for p in (page1, page2, page3, page4)}
        for number, page in all_pages.items():
            self.assertEqual(page["charCount"], len(page["textContent"]))
            self.assertEqual(page["pageHash"], sha256(page["textContent"].encode()).hexdigest())
            for chunk in page["chunks"]:
                # Exact physical-page retrospection: slice must equal chunk text.
                self.assertEqual(
                    page["textContent"][chunk["charStart"]:chunk["charEnd"]],
                    chunk["textContent"])
                self.assertRegex(chunk["chunkId"], r"^[a-f0-9]{32}$")
                expected_id = sha256(
                    f"{doc}:{number}:{chunk['charStart']}:{chunk['charEnd']}:{chunk['chunkHash']}"
                    .encode()).hexdigest()[:32]
                self.assertEqual(chunk["chunkId"], expected_id)
                self.assertEqual(chunk["chunkHash"], sha256(chunk["textContent"].encode()).hexdigest())
                # Chunks never cross pages: text must not belong to another page.
                for other_number, other in all_pages.items():
                    if other_number != number and other["textContent"].strip():
                        self.assertNotIn(chunk["textContent"], other["textContent"])

        detail = self.store.get_document(doc, self.pid_a)
        self.assertEqual([p["pageNumber"] for p in detail["pages"]], [1, 2, 3, 4])
        self.assertTrue(detail["pages"][2]["isBlank"])
        path, name = self.store.get_file_path(doc, self.pid_a)
        self.assertEqual(path.resolve(), (self.storage / self.pid_a / f"{doc}.pdf").resolve())
        self.assertTrue(path.is_file())
        self.assertEqual(name, "paper.pdf")
        self.assert_api_error(404, "PAGE_NOT_FOUND", self.store.get_page, doc, self.pid_a, 5)
        self.assert_api_error(400, "INVALID_REQUEST", self.store.get_page, doc, self.pid_a, 0)

    def test_blank_image_page_marks_page_ocr_only(self):
        result = self.upload(make_pdf(["Real extractable text about sensors.", IMAGE]))
        self.assertEqual(result["status"], "parsed")
        self.assertFalse(result["ocrRequired"])
        doc = result["documentId"]
        page2 = self.store.get_page(doc, self.pid_a, 2)
        self.assertTrue(page2["isBlank"])
        self.assertTrue(page2["ocrRequired"])
        page1 = self.store.get_page(doc, self.pid_a, 1)
        self.assertFalse(page1["ocrRequired"])

    def test_scanned_pdf_needs_ocr(self):
        result = self.upload(make_pdf([IMAGE, IMAGE]))
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(result["status"], "needs_ocr")
        self.assertTrue(result["ocrRequired"])
        self.assertEqual(result["chunkCount"], 0)
        self.assertEqual(result["blankPages"], [1, 2])
        self.assertEqual(len(self.pdf_files()), 1)

    # --- rejection paths ---------------------------------------------------

    def test_encrypted_pdf_rejected_without_residue(self):
        self.assert_api_error(422, "PDF_ENCRYPTED", self.upload, make_encrypted_pdf())
        self.assertEqual(self.pdf_files(), [])
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM documents").fetchone()[0], 0)

    def test_corrupt_and_non_pdf_rejected(self):
        self.assert_api_error(422, "PDF_CORRUPT", self.upload, b"%PDF-1.7\nnot a real pdf body")
        self.assert_api_error(400, "INVALID_PDF", self.upload, b"just plain text")
        self.assert_api_error(400, "INVALID_PDF", self.upload, b"")
        self.assert_api_error(400, "INVALID_PDF", self.upload, content_type="text/plain")
        self.assertEqual(self.pdf_files(), [])

    def test_oversize_pdf_rejected(self):
        store = DocumentStore(self.db_path, self.storage, max_bytes=64)
        self.assert_api_error(413, "PDF_TOO_LARGE", store.upload_pdf,
                              self.pid_a, "big.pdf", make_pdf(["Some text."]))
        self.assertEqual(self.pdf_files(), [])

    def test_invalid_or_missing_project(self):
        self.assert_api_error(400, "INVALID_REQUEST", self.upload, pid="not-an-id")
        self.assert_api_error(404, "NOT_FOUND", self.upload, pid="f" * 32)

    # --- dedup & links -----------------------------------------------------

    def test_sha256_dedup_and_multi_report_links(self):
        data = make_pdf(["Alpha study about temperature compensation."])
        first = self.upload(data, screening_row_id="s0", report_id="R0001")
        second = self.upload(data, filename="renamed.pdf", screening_row_id="s1", report_id="R0002")
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["httpStatus"], 200)
        self.assertEqual(second["documentId"], first["documentId"])
        self.assertEqual(second["links"], [
            {"screeningRowId": "s0", "reportId": "R0001"},
            {"screeningRowId": "s1", "reportId": "R0002"},
        ])
        self.assertEqual(len(self.pdf_files()), 1)
        # Idempotent re-upload with an existing row id adds no duplicate link.
        third = self.upload(data, screening_row_id="s0", report_id="R0001")
        self.assertEqual(len(third["links"]), 2)
        # Same bytes in another project create an independent document.
        other = self.upload(data, pid=self.pid_b)
        self.assertFalse(other["deduplicated"])
        self.assertNotEqual(other["documentId"], first["documentId"])

    def test_link_and_unlink_do_not_touch_other_reports(self):
        result = self.upload(screening_row_id="s0", report_id="R0001")
        doc = result["documentId"]
        linked = self.store.link_document(doc, self.pid_a, "s1", "R0002")
        self.assertEqual(len(linked["links"]), 2)
        again = self.store.link_document(doc, self.pid_a, "s1", "R0002")
        self.assertEqual(len(again["links"]), 2)
        removed = self.store.unlink_document(doc, self.pid_a, "s0")
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["links"], [{"screeningRowId": "s1", "reportId": "R0002"}])
        # Document body, pages, chunks and file remain intact.
        detail = self.store.get_document(doc, self.pid_a)
        self.assertEqual(detail["chunkCount"], result["chunkCount"])
        self.assertTrue(self.store.get_file_path(doc, self.pid_a)[0].is_file())
        missing = self.store.unlink_document(doc, self.pid_a, "s0")
        self.assertFalse(missing["removed"])
        self.assert_api_error(400, "INVALID_REQUEST", self.store.link_document, doc, self.pid_a, "")

    # --- cross-project isolation -------------------------------------------

    def test_cross_project_isolation(self):
        doc = self.upload()["documentId"]
        self.assert_api_error(409, "PROJECT_MISMATCH", self.store.get_document, doc, self.pid_b)
        self.assert_api_error(409, "PROJECT_MISMATCH", self.store.get_page, doc, self.pid_b, 1)
        self.assert_api_error(409, "PROJECT_MISMATCH", self.store.get_file_path, doc, self.pid_b)
        self.assert_api_error(409, "PROJECT_MISMATCH", self.store.delete_document, doc, self.pid_b)
        self.assert_api_error(409, "PROJECT_MISMATCH", self.store.unlink_document, doc, self.pid_b, "s0")
        self.assert_api_error(404, "DOCUMENT_NOT_FOUND", self.store.get_document, "0" * 32, self.pid_a)
        self.assertEqual(self.store.list_documents(self.pid_b), [])
        listing = self.store.list_documents(self.pid_a)
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["documentId"], doc)
        self.assertEqual(listing[0]["vectorCount"], 0)
        self.assertIn("chunkCount", listing[0])
        self.assertIn("blankPages", listing[0])

    # --- filename & path safety ---------------------------------------------

    def test_path_traversal_filename_is_sanitized(self):
        result = self.upload(filename="..\\..\\evil/\x00bad\nname.pdf")
        name = result["filename"]
        self.assertNotIn("/", name)
        self.assertNotIn("\\", name)
        self.assertNotIn("..", name)
        self.assertTrue(all(ch.isprintable() for ch in name))
        doc = result["documentId"]
        path, stored_name = self.store.get_file_path(doc, self.pid_a)
        self.assertEqual(path.resolve(), (self.storage / self.pid_a / f"{doc}.pdf").resolve())
        self.assertEqual(stored_name, name)
        self.assertTrue(path.resolve().is_relative_to(self.storage.resolve()))
        long_name = self.upload(make_pdf(["Other content."]), filename="x" * 300 + ".pdf")
        self.assertLessEqual(len(long_name["filename"]), 120)
        self.assertEqual(safe_filename(""), "document.pdf")
        self.assertEqual(safe_filename("../../etc/passwd"), "passwd")

    # --- delete cascade ------------------------------------------------------

    def test_delete_cascades_tables_vectors_and_file(self):
        data = make_pdf([ENGLISH])
        result = self.upload(data, screening_row_id="s0", report_id="R0001")
        doc = result["documentId"]
        keep = self.upload(make_pdf(["Unrelated second document."]), pid=self.pid_b)["documentId"]
        with closing(self.connect()) as db, db:
            db.execute("""
                CREATE TABLE knowledge_chunk_vectors (
                    chunk_id TEXT PRIMARY KEY, project_id TEXT, document_id TEXT,
                    model_name TEXT, vector_dim INTEGER, vector_blob BLOB,
                    chunk_hash TEXT, updated_at TEXT
                )
            """)
            db.execute("""
                CREATE TABLE knowledge_index_state (
                    project_id TEXT PRIMARY KEY, index_version INTEGER, updated_at TEXT
                )
            """)
            db.execute("INSERT INTO knowledge_index_state VALUES (?, 1, 't')", (self.pid_a,))
            db.execute("INSERT INTO knowledge_chunk_vectors VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("c" * 32, self.pid_a, doc, "local", 4, b"\x00" * 16, "h", "t"))
            db.execute("INSERT INTO knowledge_chunk_vectors VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("d" * 32, self.pid_b, keep, "local", 4, b"\x00" * 16, "h", "t"))
        listed = self.store.list_documents(self.pid_a)
        self.assertEqual(listed[0]["vectorCount"], 1)

        deleted = self.store.delete_document(doc, self.pid_a)
        self.assertTrue(deleted["deleted"])
        self.assertFalse((self.storage / self.pid_a / f"{doc}.pdf").exists())
        with closing(self.connect()) as db:
            for table in ("documents", "document_links", "document_pages",
                          "document_chunks", "knowledge_chunk_vectors"):
                count = db.execute(
                    f"SELECT count(*) FROM {table} WHERE document_id=?", (doc,)).fetchone()[0]
                self.assertEqual(count, 0, table)
            version = db.execute("SELECT index_version FROM knowledge_index_state WHERE project_id=?",
                                 (self.pid_a,)).fetchone()[0]
            self.assertEqual(version, 2)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM knowledge_chunk_vectors WHERE document_id=?",
                (keep,)).fetchone()[0], 1)
        # Other project's document untouched.
        self.assertTrue(self.store.get_file_path(keep, self.pid_b)[0].is_file())
        self.assert_api_error(404, "DOCUMENT_NOT_FOUND", self.store.get_document, doc, self.pid_a)

    def test_delete_without_knowledge_tables(self):
        doc = self.upload()["documentId"]
        self.store.delete_document(doc, self.pid_a)
        self.assertEqual(self.pdf_files(), [])
        self.assertEqual(self.store.list_documents(self.pid_a), [])

    # --- P2.5 parse quality, headers/footers & quote retrospection ----------

    def test_parse_quality_attached_on_upload_and_get_document(self):
        result = self.upload(make_pdf([
            "Clean page about pressure sensors. A second sentence follows here."
        ]))
        quality = result["parseQuality"]
        self.assertIsInstance(quality, dict)
        self.assertEqual(quality["flags"], [])
        self.assertGreaterEqual(quality["score"], 0.9)
        self.assertEqual(quality["ocrEngineAvailable"], probe_ocr_engine()["available"])
        detail = self.store.get_document(result["documentId"], self.pid_a)
        self.assertEqual(detail["parseQuality"], quality)
        self.assertIn("details", quality)

    def test_parse_quality_flags_hyphenation_blank_scanned_and_columns(self):
        hyphen = self.upload(make_pdf([
            "The tempera-\nture compensation improved accuracy significantly "
            "in the tested pressure sensor system."
        ]))
        self.assertIn("hyphenation", hyphen["parseQuality"]["flags"])
        self.assertGreaterEqual(
            hyphen["parseQuality"]["details"]["hyphenationCount"], 1)
        self.assertLess(hyphen["parseQuality"]["score"], 1.0)

        blank = self.upload(make_pdf([
            "Real text page with enough words for parsing quality checks.", ""
        ]))
        self.assertIn("blank_pages", blank["parseQuality"]["flags"])
        self.assertIn(2, blank["parseQuality"]["details"]["blankPages"])

        scanned = self.upload(make_pdf([IMAGE, IMAGE]))
        self.assertEqual(scanned["status"], "needs_ocr")
        self.assertIn("scanned_pdf", scanned["parseQuality"]["flags"])
        self.assertIn("blank_pages", scanned["parseQuality"]["flags"])
        self.assertTrue(scanned["parseQuality"]["details"]["needsOcr"])
        self.assertLess(scanned["parseQuality"]["score"], blank["parseQuality"]["score"])

        columns = self.upload(make_two_column_pdf())
        self.assertIn("double_column", columns["parseQuality"]["flags"])

    def test_header_footer_marked_without_deleting_original_text(self):
        pages_text = [
            (
                "SYNTHETIC TEST FIXTURE\n"
                f"paper_c_svr_sim · 第 {number} 页 / 3 · 报告 R0003\n"
                f"Body sentence for page {number}. MAE = 0.09 kPa.\n"
                f"page {number} / 3"
            )
            for number in (1, 2, 3)
        ]
        result = self.upload(make_pdf(pages_text), screening_row_id="s0", report_id="R0001")
        self.assertIn("header_footer", result["parseQuality"]["flags"])
        doc = result["documentId"]
        for number, original in enumerate(pages_text, start=1):
            page = self.store.get_page(doc, self.pid_a, number)
            raw = page["textContent"]
            # Original page text is preserved verbatim for physical retrospection.
            self.assertIn("SYNTHETIC TEST FIXTURE", raw)
            self.assertIn(f"paper_c_svr_sim · 第 {number} 页 / 3 · 报告 R0003", raw)
            self.assertIn(f"Body sentence for page {number}. MAE = 0.09 kPa.", raw)
            self.assertIn(f"page {number} / 3", raw)
            header_lines = page["headerLines"]
            self.assertEqual(header_lines, page["header_lines"])
            self.assertIn("SYNTHETIC TEST FIXTURE", header_lines)
            self.assertIn(f"page {number} / 3", header_lines)
            self.assertTrue(any(
                f"第 {number} 页 / 3" in line for line in header_lines))
            header_chunks = [c for c in page["chunks"] if c["is_header_footer"]]
            body_chunks = [c for c in page["chunks"] if not c["is_header_footer"]]
            self.assertTrue(header_chunks)
            self.assertTrue(body_chunks)
            for chunk in page["chunks"]:
                self.assertEqual(raw[chunk["charStart"]:chunk["charEnd"]], chunk["textContent"])
                self.assertEqual(chunk["isHeaderFooter"], chunk["is_header_footer"])
            for chunk in header_chunks:
                self.assertNotIn("Body sentence", chunk["textContent"])
            self.assertTrue(any("Body sentence" in c["textContent"] for c in body_chunks))
            joined_headers = "".join(c["textContent"] for c in header_chunks)
            self.assertIn("SYNTHETIC TEST FIXTURE", joined_headers)
            self.assertIn(f"page {number} / 3", joined_headers)
        detail = self.store.get_document(doc, self.pid_a)
        self.assertIn("page 1 / 3", detail["pages"][0]["header_lines"])
        self.assertEqual(detail["pages"][0]["headerLines"],
                         self.store.get_page(doc, self.pid_a, 1)["headerLines"])

    def test_uploaded_page_quote_retrospection(self):
        original = "The sensor achieved MAE = 0.09 kPa and RMSE = 0.18% FS at 25 °C."
        result = self.upload(make_pdf([original]))
        page = self.store.get_page(result["documentId"], self.pid_a, 1)
        raw = page["textContent"]
        for quote in ("MAE = 0.09 kPa", "RMSE = 0.18% FS", "25 °C"):
            span = find_quote_span(raw, quote)
            self.assertIsNotNone(span)
            start, end = span
            self.assertEqual(normalize_for_match(raw[start:end]),
                             normalize_for_match(quote))
            self.assertIn(quote, raw[start:end])
        multiline = "MAE = 0.09 kPa\n  at 25 °C"
        span = find_quote_span(multiline, "MAE = 0.09 kPa at 25 °C")
        self.assertIsNotNone(span)
        self.assertEqual(multiline[span[0]:span[1]], multiline)

    def test_legacy_database_migrates_optional_columns_idempotently(self):
        old_db = self.root / "legacy.sqlite3"
        with closing(sqlite3.connect(old_db)) as db, db:
            db.executescript("""
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, updated TEXT NOT NULL,
                    revision INTEGER NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE documents (
                    document_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL, filename TEXT NOT NULL, storage_relpath TEXT NOT NULL,
                    mime_type TEXT NOT NULL, byte_size INTEGER NOT NULL, page_count INTEGER NOT NULL,
                    status TEXT NOT NULL, ocr_required INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT, error_message TEXT, text_fingerprint TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(project_id, sha256)
                );
                CREATE TABLE document_links (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, document_id TEXT NOT NULL,
                    screening_row_id TEXT NOT NULL, report_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, UNIQUE(project_id, document_id, screening_row_id)
                );
                CREATE TABLE document_pages (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, document_id TEXT NOT NULL,
                    page_number INTEGER NOT NULL, char_count INTEGER NOT NULL,
                    is_blank INTEGER NOT NULL DEFAULT 0, ocr_required INTEGER NOT NULL DEFAULT 0,
                    text_content TEXT NOT NULL, page_hash TEXT NOT NULL, UNIQUE(document_id, page_number)
                );
                CREATE TABLE document_chunks (
                    chunk_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, document_id TEXT NOT NULL,
                    page_number INTEGER NOT NULL, chunk_index INTEGER NOT NULL,
                    char_start INTEGER NOT NULL, char_end INTEGER NOT NULL,
                    text_content TEXT NOT NULL, chunk_hash TEXT NOT NULL,
                    embedding_model TEXT, embedding_version TEXT, created_at TEXT NOT NULL,
                    UNIQUE(document_id, page_number, chunk_index)
                );
            """)
            db.execute("INSERT INTO projects VALUES (?, ?, ?, ?, ?)",
                       (self.pid_a, "旧库项目", "2026-01-01T00:00:00", 1, json.dumps({})))
        legacy_store = DocumentStore(old_db, self.root / "legacy_storage")
        result = legacy_store.upload_pdf(
            self.pid_a, "legacy.pdf",
            make_pdf(["Abstract\nLegacy schema study about pressure sensors. " * 4]))
        self.assertIn("parseQuality", result)
        detail = legacy_store.get_document(result["documentId"], self.pid_a)
        self.assertIn("parseQuality", detail)
        page = legacy_store.get_page(result["documentId"], self.pid_a, 1)
        self.assertTrue(page["chunks"])
        for chunk in page["chunks"]:
            self.assertIn("is_header_footer", chunk)
            self.assertIn("section", chunk)
        with closing(sqlite3.connect(old_db)) as db:
            document_columns = {row[1] for row in db.execute("PRAGMA table_info(documents)")}
            chunk_columns = {row[1] for row in db.execute("PRAGMA table_info(document_chunks)")}
            links_columns = {row[1] for row in db.execute("PRAGMA table_info(document_links)")}
        self.assertIn("parse_quality", document_columns)
        self.assertIn("section", chunk_columns)
        self.assertIn("is_header_footer", chunk_columns)
        self.assertNotIn("parse_quality", links_columns)
        # Re-opening an already migrated database is idempotent.
        DocumentStore(old_db, self.root / "legacy_storage")
        with closing(sqlite3.connect(old_db)) as db:
            self.assertIn(
                "parse_quality",
                {row[1] for row in db.execute("PRAGMA table_info(documents)")})


class HelperTest(unittest.TestCase):
    def test_normalize_for_match(self):
        self.assertEqual(normalize_for_match("  a\n\t b  c\n"), "a b c")
        self.assertEqual(normalize_for_match(""), "")
        self.assertEqual(normalize_for_match(None), "")

    def test_chunk_page_text_short_and_empty(self):
        self.assertEqual(chunk_page_text(""), [])
        self.assertEqual(chunk_page_text("   \n "), [])
        pieces = chunk_page_text("abc")
        self.assertEqual(pieces, [{"charStart": 0, "charEnd": 3, "textContent": "abc"}])

    def test_chunk_page_text_windows_and_overlap(self):
        text = "x" * 1200
        pieces = chunk_page_text(text)
        self.assertGreater(len(pieces), 2)
        for piece in pieces:
            self.assertEqual(text[piece["charStart"]:piece["charEnd"]], piece["textContent"])
            self.assertLessEqual(piece["charEnd"] - piece["charStart"], 500)
        for prev, nxt in zip(pieces, pieces[1:]):
            self.assertEqual(nxt["charStart"], prev["charEnd"] - 80)
        self.assertEqual(pieces[0]["charStart"], 0)
        self.assertEqual(pieces[-1]["charEnd"], len(text))
        with self.assertRaises(ValueError):
            chunk_page_text("text", target_size=0)
        with self.assertRaises(ValueError):
            chunk_page_text("text", target_size=10, overlap=10)

    def test_chunk_page_text_prefers_sentence_boundaries(self):
        text = ("这是一句完整的中文句子。" * 60) + "结尾"
        pieces = chunk_page_text(text)
        for piece in pieces:
            self.assertEqual(text[piece["charStart"]:piece["charEnd"]], piece["textContent"])
        self.assertTrue(pieces[0]["textContent"].endswith("。"))

    def _assert_chunk_contract(self, text, pieces, target_size):
        self.assertTrue(pieces)
        self.assertEqual(pieces[0]["charStart"], 0)
        self.assertEqual(pieces[-1]["charEnd"], len(text))
        for piece in pieces:
            start, end = piece["charStart"], piece["charEnd"]
            self.assertEqual(text[start:end], piece["textContent"])
            self.assertEqual(piece["text_content"], piece["textContent"])
            self.assertEqual(piece["char_start"], start)
            self.assertEqual(piece["char_end"], end)
            self.assertLessEqual(end - start, target_size)

    def test_chunk_page_text_protects_scientific_metrics_words_and_symbols(self):
        text = SCIENTIFIC_TEXT
        for token in SCIENTIFIC_TOKENS:
            self.assertIn(token, text)
        occurrences = {}
        for token in SCIENTIFIC_TOKENS:
            found = []
            index = 0
            while True:
                index = text.find(token, index)
                if index < 0:
                    break
                found.append((index, index + len(token)))
                index += 1
            occurrences[token] = found
        for target_size, overlap in ((140, 0), (140, 30), (200, 60), (320, 80), (500, 80)):
            pieces = chunk_page_text(text, target_size=target_size, overlap=overlap)
            self._assert_chunk_contract(text, pieces, target_size)
            for token, spans in occurrences.items():
                for start, end in spans:
                    # No chunk boundary (start or end, hence overlap start too)
                    # may fall strictly inside a protected scientific token.
                    for boundary in (piece["charStart"] for piece in pieces):
                        self.assertFalse(start < boundary < end,
                                         (token, target_size, overlap, boundary))
                    for piece in pieces:
                        for boundary in (piece["charStart"], piece["charEnd"]):
                            self.assertFalse(start < boundary < end,
                                             (token, target_size, overlap, boundary))
                        for piece_boundary in (piece["charStart"], piece["charEnd"]):
                            if 0 < piece_boundary < len(text):
                                left, right = text[piece_boundary - 1], text[piece_boundary]
                                self.assertFalse(
                                    left.isascii() and right.isascii()
                                    and left.isalpha() and right.isalpha(),
                                    ("split English word", token, piece_boundary,
                                     text[piece_boundary - 10:piece_boundary + 10]))
                    self.assertTrue(any(
                        piece["charStart"] <= start and end <= piece["charEnd"]
                        for piece in pieces), (token, target_size, overlap, start, end))
        # Explicitly guard against the historical "erential" / "AE" regressions.
        for target_size, overlap in ((160, 60), (240, 80), (500, 80)):
            pieces = chunk_page_text(text, target_size=target_size, overlap=overlap)
            for piece in pieces:
                self.assertNotIn("erential pressure", piece["textContent"][:20])
                self.assertFalse(piece["textContent"].startswith("AE = "))
                self.assertFalse(piece["textContent"].startswith("AE="))

    def test_chunk_page_text_detects_sections_english_and_chinese(self):
        english = (
            "Abstract\n" + "This study evaluates pressure sensors. " * 3 + "\n"
            "1. Introduction\n" + "Pressure sensors are important. " * 3 + "\n"
            "2 Related Work\n" + "Prior work used MLP models. " * 3 + "\n"
            "3. Methodology\n" + "We propose a neural compensation method. " * 3 + "\n"
            "4 Experimental Setup\n" + "The setup used 25 °C and 0.5–2.5 V. " * 3 + "\n"
            "5 Results\n" + "MAE = 0.09 kPa was obtained. " * 3 + "\n"
            "6 Discussion\n" + "We discuss the limitations. " * 3 + "\n"
            "7 Conclusion\n" + "The method is effective. " * 3 + "\n"
            "References\n" + "[1] A reference paper. " * 3
        )
        expected = {
            "Abstract", "Introduction", "Related Work", "Methodology",
            "Experimental Setup", "Results", "Discussion", "Conclusion", "References",
        }
        sections = detect_sections(english)
        self.assertEqual({item["section"] for item in sections}, expected)
        pieces = chunk_page_text(english, target_size=80, overlap=20)
        self._assert_chunk_contract(english, pieces, 80)
        self.assertTrue(expected <= {piece.get("section") for piece in pieces})
        for piece in pieces:
            expected_section = next((
                item["section"] for item in reversed(sections)
                if item["start"] <= piece["charStart"]), None)
            self.assertEqual(piece.get("section"), expected_section)

        chinese = (
            "摘要\n" + "本文研究压力传感器。 " * 4 + "\n"
            "1. 引言\n" + "压力传感器很重要。 " * 4 + "\n"
            "相关工作\n" + "已有工作使用神经网络。 " * 4 + "\n"
            "方法\n" + "本文提出一种补偿模型。 " * 4 + "\n"
            "实验平台\n" + "实验在室温条件下进行。 " * 4 + "\n"
            "结果\n" + "误差明显降低。 " * 4 + "\n"
            "讨论\n" + "我们讨论了方法局限。 " * 4 + "\n"
            "结论\n" + "该方法稳定有效。 " * 4 + "\n"
            "参考文献\n" + "[1] 一篇参考文献。 " * 4
        )
        zh_sections = detect_sections(chinese)
        self.assertEqual({item["section"] for item in zh_sections}, expected)
        zh_pieces = chunk_page_text(chinese, target_size=70, overlap=15)
        self._assert_chunk_contract(chinese, zh_pieces, 70)
        self.assertTrue(expected <= {piece.get("section") for piece in zh_pieces})

    def test_normalize_with_offsets_and_find_quote_span(self):
        raw = "  MAE = 0.09 kPa\n\n RMSE = 0.18% FS\tand 25 °C  "
        normalized, offsets = normalize_with_offsets(raw)
        self.assertEqual(normalized, normalize_for_match(raw))
        self.assertEqual(len(offsets), len(normalized))
        self.assertTrue(all(0 <= offset < len(raw) for offset in offsets))
        self.assertEqual(offsets, sorted(offsets))
        for index, char in enumerate(normalized):
            if char == " ":
                self.assertTrue(raw[offsets[index]].isspace())
            else:
                self.assertEqual(raw[offsets[index]], char)
        self.assertEqual(normalize_with_offsets(""), ("", []))
        self.assertEqual(normalize_with_offsets(None), ("", []))

        quote = "MAE = 0.09 kPa RMSE = 0.18% FS and 25 °C"
        span = find_quote_span(raw, quote)
        self.assertIsNotNone(span)
        start, end = span
        self.assertEqual(raw[start:end], "MAE = 0.09 kPa\n\n RMSE = 0.18% FS\tand 25 °C")
        self.assertEqual(normalize_for_match(raw[start:end]), quote)
        self.assertIsNone(find_quote_span(raw, "RMSE = 0.99% FS"))
        self.assertIsNone(find_quote_span(raw, ""))
        self.assertIsNone(find_quote_span(raw, "   "))
        self.assertIsNone(find_quote_span("", "MAE"))
        self.assertEqual(find_quote_span("alpha beta alpha", "alpha"), (0, 5))
        self.assertEqual(find_quote_span("温度补偿\n精度提升", "温度补偿 精度提升"),
                         (0, len("温度补偿\n精度提升")))

    def test_detect_parse_quality_contract_and_flags(self):
        clean = detect_parse_quality([
            {"text": "A clean sentence with enough words for parsing quality checks."}
        ])
        self.assertEqual(set(clean), {"score", "flags", "ocrEngineAvailable", "details"})
        self.assertEqual(clean["flags"], [])
        self.assertGreaterEqual(clean["score"], 0.9)
        self.assertIsInstance(clean["ocrEngineAvailable"], bool)
        self.assertEqual(clean["ocrEngineAvailable"], probe_ocr_engine()["available"])

        garbled = detect_parse_quality([{"text": "Sensor \ufffd\ufffd output \ufffd broken."}])
        self.assertIn("garbled_text", garbled["flags"])
        self.assertGreaterEqual(garbled["details"]["garbledCharCount"], 3)
        self.assertLess(garbled["score"], 1.0)

        table = detect_parse_quality([
            {"text": "MAE    RMSE    R2\n0.09   0.18    0.996\nA normal line follows."}
        ])
        self.assertIn("table_misalignment", table["flags"])

        hyphen = detect_parse_quality([
            {"text": "The tempera-\nture compensation improved accuracy significantly."}
        ])
        self.assertIn("hyphenation", hyphen["flags"])
        self.assertGreaterEqual(hyphen["details"]["hyphenationCount"], 1)

        blank = detect_parse_quality([
            {"text": "Page with text."}, {"text": "", "isBlank": True}
        ])
        self.assertIn("blank_pages", blank["flags"])
        self.assertEqual(blank["details"]["blankPages"], [2])

        scanned = detect_parse_quality([
            {"text": "", "hasImages": True, "isBlank": True, "ocrRequired": True},
            {"text": "", "hasImages": True, "isBlank": True, "ocrRequired": True},
        ])
        self.assertIn("scanned_pdf", scanned["flags"])
        self.assertTrue(scanned["details"]["needsOcr"])
        self.assertLess(scanned["score"], clean["score"])

        broken = detect_parse_quality([
            {"text": "This is\na broken\nshort line\nfragment set\nin a page\nnow done"}
        ])
        self.assertIn("abnormal_line_breaks", broken["flags"])

        columns = detect_parse_quality([
            {"text": "Two columns of text.", "layout": {"doubleColumn": True}}
        ])
        self.assertIn("double_column", columns["flags"])

        repeated_title = detect_parse_quality([
            {"text": "Pressure Sensor Calibration Study\nBody words for page one."},
            {"text": "Pressure Sensor Calibration Study\nBody words for page two."},
        ])
        self.assertIn("repeated_title", repeated_title["flags"])

    def test_header_footer_detection_marks_repeated_lines_and_keeps_text(self):
        pages = [
            (f"SYNTHETIC TEST FIXTURE\npaper_c_svr_sim · 第 {number} 页 / 3 · 报告 R0003\n"
             f"Body {number} about pressure sensors.\npage {number} / 3")
            for number in (1, 2, 3)
        ]
        detected = detect_header_footer(pages)
        self.assertEqual(len(detected), 3)
        for number, (text, info) in enumerate(zip(pages, detected), start=1):
            self.assertEqual(info["headerLines"], info["header_lines"])
            self.assertIn("SYNTHETIC TEST FIXTURE", info["headerLines"])
            self.assertIn(f"page {number} / 3", info["headerLines"])
            self.assertTrue(any(f"第 {number} 页 / 3" in line for line in info["headerLines"]))
            self.assertTrue(info["spans"])
            for span in info["spans"]:
                self.assertEqual(text[span["start"]:span["end"]].strip(), span["text"])
        chunks = chunk_page_text(
            pages[0], target_size=500, overlap=80,
            header_spans=[(span["start"], span["end"])
                          for span in detected[0]["spans"]])
        flagged = [chunk for chunk in chunks if chunk["is_header_footer"]]
        body = [chunk for chunk in chunks if not chunk["is_header_footer"]]
        self.assertTrue(flagged)
        self.assertTrue(body)
        self.assertTrue(all("Body " in chunk["textContent"] for chunk in body))
        self.assertFalse(any("Body " in chunk["textContent"] for chunk in flagged))
        self.assertTrue(any("SYNTHETIC TEST FIXTURE" in chunk["textContent"]
                            for chunk in flagged))

    def test_probe_and_optional_ocr_are_honest(self):
        probe = probe_ocr_engine()
        self.assertIsInstance(probe, dict)
        self.assertIsInstance(probe["available"], bool)
        self.assertIn("engine", probe)
        self.assertIn("reason", probe)
        if probe["available"]:
            self.assertIn(probe["engine"], ("tesseract", "ocrmypdf"))
        else:
            self.assertIsNone(probe["engine"])
            self.assertIn("tesseract", probe["reason"])
            self.assertIn("ocrmypdf", probe["reason"])
            self.assertIn("needs_ocr", probe["reason"])
        result = run_optional_ocr("/nonexistent/path/scan.pdf", 1)
        self.assertIsInstance(result, dict)
        self.assertIsInstance(result["available"], bool)
        if not probe["available"]:
            self.assertFalse(result["available"])
            self.assertIsNone(result["engine"])
            self.assertIn("needs_ocr", result["reason"])


if __name__ == "__main__":
    unittest.main()