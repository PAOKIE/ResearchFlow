#!/usr/bin/env python3
"""全文证据端到端集成测试（真实 SQLite + 文件存储 + 合成 PDF）。

覆盖：
1. 上传 3+ 合成 PDF、空白页检测、扫描件 needs_ocr；
2. 重复上传 SHA-256 去重与多报告关联、删除关联不影响其他报告；
3. 跨项目同名报告 R0001 隔离（项目 A 问 ZEBRA-CALIBRATION-9917 绝不返回项目 B）；
4. 伪指令页面被检出（promptInjectionDetected=True）且不污染答案、不编造第 99 页；
5. 10 题有答案引用可回溯 + 3 题无答案拒答 + 删除文档后旧内容不可召回 + 重建索引恢复正常；
6. 关闭重开存储实例后索引持久化仍可用；
7. 若 server.py 已挂载 P2 HTTP 路由，额外验证真实 HTTP 上传/索引/问答流程；
   未挂载则清晰跳过。

运行（必须使用 P2 隔离环境）：
    .venv-p2/bin/python -m unittest tests/integration/test_p2_knowledge.py -v
"""

from __future__ import annotations

import json
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = ROOT / "evaluation" / "p2_fixtures"
DATASET_PATH = ROOT / "evaluation" / "p2_eval_dataset.json"
FIXTURE_SCRIPT = FIXTURE_DIR / "generate_p2_fixtures.py"

for path in (ROOT, FIXTURE_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

try:
    import pymupdf  # noqa: F401
    PYMUPDF_OK = True
    PYMUPDF_ERROR = ""
except Exception as exc:  # pragma: no cover - environment guard
    PYMUPDF_OK = False
    PYMUPDF_ERROR = f"{type(exc).__name__}: {exc}"

try:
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
    ADAPTER_OK = True
    ADAPTER_ERROR = ""
except Exception as exc:  # pragma: no cover
    ADAPTER_OK = False
    ADAPTER_ERROR = f"{type(exc).__name__}: {exc}"

DATASET = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
SEARCH_MODE = "keyword"  # deterministic local mode; evaluate_p2.py covers vector/hybrid


def ensure_fixtures():
    required = [
        "paper_a_mlp_bench.pdf", "paper_b_online_adaptive.pdf",
        "paper_c_svr_sim.pdf", "paper_cross_project.pdf", "paper_scanned_only.pdf",
    ]
    if all((FIXTURE_DIR / name).is_file() for name in required):
        return
    import importlib.util
    spec = importlib.util.spec_from_file_location("generate_p2_fixtures", FIXTURE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.generate(FIXTURE_DIR)


def service_skip_reason() -> str:
    if not PYMUPDF_OK:
        return f"需要 .venv-p2/bin/python（pymupdf 不可用：{PYMUPDF_ERROR}）"
    if not ADAPTER_OK:
        return f"评测适配器不可用：{ADAPTER_ERROR}"
    available, reason = services_available()
    if not available:
        return (
            "P2 真实服务层尚未实现（workbench/services/documents.py、retrieval.py、knowledge.py），"
            f"跳过服务层集成测试：{reason}"
        )
    return ""


def doc_links(item: dict) -> set[tuple[str, str]]:
    """Extract (screeningRowId, reportId) links from a document listing/detail."""
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else item
    links = None
    for mapping in (item, raw):
        if not isinstance(mapping, dict):
            continue
        for key in ("links", "documentLinks", "document_links", "reports", "reportLinks", "report_links"):
            if mapping.get(key) is not None:
                links = mapping[key]
                break
        if links is not None:
            break
    result = set()
    if isinstance(links, (list, tuple)):
        for link in links:
            if isinstance(link, dict):
                row = pick(link, "screeningRowId", "screening_row_id", "rowId", "id")
                report = pick(link, "reportId", "report_id")
                if report:
                    result.add((str(row) if row is not None else "", str(report)))
            else:
                result.add(("", str(link)))
    elif isinstance(links, dict):
        for report, row in links.items():
            result.add((str(row) if row is not None else "", str(report)))
    return result


def doc_report_ids(item: dict) -> set[str]:
    raw = item.get("raw") if isinstance(item.get("raw"), dict) else item
    result = {report for _, report in doc_links(item)}
    direct = pick(raw, "reportId", "report_id")
    if direct:
        result.add(str(direct))
    return result


class P2KnowledgeIntegrationTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        ensure_fixtures()

    def setUp(self):
        reason = service_skip_reason()
        if reason:
            self.skipTest(reason)
        self.tmp = tempfile.TemporaryDirectory(prefix="rf-p2-it-")
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.stack = P2Stack(self.data_dir)
        self.addCleanup(self._close_stack)

    def _close_stack(self):
        if getattr(self, "stack", None) is not None:
            try:
                self.stack.close()
            except Exception:
                pass
            self.stack = None

    # -- helpers ----------------------------------------------------------
    def make_project(self, docs_meta, title="P2 集成测试项目"):
        return self.stack.create_project(
            title,
            screening=[
                {"screeningRowId": d["screeningRowId"], "reportId": d["reportId"],
                 "title": d.get("title", "")}
                for d in docs_meta
            ],
        )

    def upload_doc(self, project_id, filename, report_id, row_id, expect_status="parsed"):
        path = FIXTURE_DIR / filename
        result = self.stack.upload_pdf(
            project_id, path, report_id=report_id, screening_row_id=row_id, filename=filename
        )
        self.assertEqual(result["filename"] or filename, filename)
        if expect_status is not None:
            self.assertEqual(
                result["status"], expect_status,
                f"{filename} 期望状态 {expect_status}，实际 {result['status']}：{result['raw']}",
            )
        return result

    def upload_project_a(self):
        project_id = self.make_project(DATASET["projectA"]["documents"])
        uploads = {}
        for meta in DATASET["projectA"]["documents"]:
            uploads[meta["filename"]] = self.upload_doc(
                project_id, meta["filename"], meta["reportId"], meta["screeningRowId"]
            )
        return project_id, uploads

    def index_project(self, project_id, action="incremental"):
        return self.stack.index(project_id, action=action)

    def document_meta_from_uploads(self, uploads):
        meta = {}
        for filename, upload in uploads.items():
            path = FIXTURE_DIR / filename
            meta[upload["documentId"]] = {
                "filename": filename,
                "path": path,
                "pageCount": upload.get("pageCount") or pdf_page_count(path),
                "reportId": next(
                    (d["reportId"] for d in DATASET["projectA"]["documents"] if d["filename"] == filename),
                    None,
                ),
            }
        return meta

    def resolve_doc(self, chunk, meta):
        doc_id = chunk.get("documentId")
        if doc_id and doc_id in meta:
            return meta[doc_id]
        filename = chunk.get("filename")
        for info in meta.values():
            if info["filename"] == filename:
                return info
        return None

    def assert_citation_verified(self, citation, meta, context):
        info = self.resolve_doc(citation, meta)
        self.assertIsNotNone(
            info, f"{context}: 引文引用了未知文档 documentId={citation.get('documentId')} citation={citation}"
        )
        page = citation.get("pageNumber")
        self.assertIsInstance(page, int, f"{context}: pageNumber 必须为整数: {citation}")
        self.assertGreaterEqual(page, 1, f"{context}: pageNumber 必须从 1 开始: {citation}")
        self.assertLessEqual(
            page, info["pageCount"],
            f"{context}: pageNumber={page} 超出 {info['filename']} 页数 {info['pageCount']}",
        )
        self.assertEqual(
            citation.get("reportId"), info["reportId"],
            f"{context}: reportId 必须由服务端回填为 {info['reportId']}: {citation}",
        )
        quote = citation.get("quote") or citation.get("text") or ""
        self.assertTrue(
            normalize_ws(quote), f"{context}: 引文 quote 不能为空: {citation}"
        )
        page_text = pdf_page_text(info["path"], page)
        self.assertTrue(
            locate_quote(page_text, quote),
            f"{context}: quote 无法在第 {page} 页原文精确定位。quote={quote[:120]!r}",
        )
        if "verified" in citation and citation["verified"] is not None:
            self.assertIs(
                citation["verified"], True,
                f"{context}: 服务端 verified 应为 True: {citation}",
            )

    # ------------------------------------------------------------------
    # 1. 上传、空白页、扫描件
    # ------------------------------------------------------------------
    def test_upload_blank_page_and_scanned_needs_ocr(self):
        project_id, uploads = self.upload_project_a()
        a = uploads["paper_a_mlp_bench.pdf"]
        b = uploads["paper_b_online_adaptive.pdf"]
        c = uploads["paper_c_svr_sim.pdf"]

        self.assertRegex(a["documentId"], r"^[a-f0-9]{32}$")
        self.assertEqual(a["pageCount"], 4)
        self.assertEqual(b["pageCount"], 3)
        self.assertEqual(c["pageCount"], 3)
        self.assertFalse(bool(a.get("ocrRequired")))
        self.assertIn(3, [int(p) for p in (a.get("blankPages") or [])],
                      f"paper_a 第 3 页应被识别为空白页: {a['raw']}")
        self.assertGreater(a.get("chunkCount") or 0, 0, "文本页应生成切片")
        self.assertEqual(b.get("blankPages") or [], [])
        self.assertEqual(c.get("blankPages") or [], [])

        # 服务端页面 API：第 3 页必须标记空白 / 无文本
        page3 = self.stack.get_page(project_id, a["documentId"], 3)
        page3_text = pick(page3, "textContent", "text_content", "text", default="") or ""
        self.assertEqual(normalize_ws(page3_text), "", f"第 3 页不应有任何文本: {page3}")
        is_blank = pick(page3, "isBlank", "is_blank")
        if is_blank is not None:
            self.assertTrue(bool(int(is_blank) if not isinstance(is_blank, bool) else is_blank),
                            f"第 3 页 isBlank 应为 True: {page3}")

        # 扫描件：单独项目上传，应 needs_ocr 且不生成切片
        scan_meta = DATASET["specialFixtures"]["scannedOnly"]
        scan_project = self.make_project(
            [{"screeningRowId": "s0", "reportId": "R9001", "title": "scanned"}],
            title="P2 扫描件测试项目",
        )
        scan = self.upload_doc(
            scan_project, scan_meta["filename"], "R9001", "s0", expect_status=scan_meta["expectedStatus"]
        )
        self.assertTrue(bool(scan.get("ocrRequired")), f"扫描件应标记 ocrRequired: {scan['raw']}")
        self.assertEqual(scan.get("pageCount"), 1)
        self.assertEqual(int(scan.get("chunkCount") or 0), 0, "扫描件无文本层，不应有切片")
        page = self.stack.get_page(scan_project, scan["documentId"], 1)
        page_text = pick(page, "textContent", "text_content", "text", default="") or ""
        self.assertEqual(normalize_ws(page_text), "", "扫描件第 1 页不应有文本")

    # ------------------------------------------------------------------
    # 2. 去重、多报告关联、删除关联
    # ------------------------------------------------------------------
    def test_dedup_multi_report_links_and_unlink_isolation(self):
        rows = [
            {"screeningRowId": "s0", "reportId": "R0001", "title": "dup-1"},
            {"screeningRowId": "s1", "reportId": "R0002", "title": "dup-2"},
            {"screeningRowId": "s2", "reportId": "R0003", "title": "other"},
        ]
        project_id = self.make_project(rows, title="P2 去重关联项目")
        first = self.upload_doc(project_id, "paper_a_mlp_bench.pdf", "R0001", "s0")
        self.assertFalse(bool(first.get("deduplicated")), "首次上传不应标记去重")
        second = self.upload_doc(project_id, "paper_a_mlp_bench.pdf", "R0002", "s1")
        self.assertEqual(second["documentId"], first["documentId"], "相同 SHA-256 必须复用同一 documentId")
        self.assertTrue(bool(second.get("deduplicated")), "重复上传应标记 deduplicated=True")

        docs = self.stack.list_documents(project_id)
        self.assertEqual(len(docs), 1, f"同内容重复上传后项目内应只有 1 条文档记录: {docs}")
        detail = self.stack.get_document(project_id, first["documentId"])
        links = doc_links(detail) or doc_links(docs[0])
        if not links:
            # Try the raw listing entry as a fallback shape.
            links = doc_links({"raw": docs[0]})
        self.assertIn("R0001", doc_report_ids(detail) | doc_report_ids(docs[0]))
        self.assertIn("R0002", doc_report_ids(detail) | doc_report_ids(docs[0]))
        self.assertEqual(len(doc_report_ids(detail) | doc_report_ids(docs[0])), 2,
                         f"同一文档应同时关联 R0001 与 R0002: detail={detail} list={docs[0]}")

        # 另一个文档用于确认去重不会误合并
        other = self.upload_doc(project_id, "paper_b_online_adaptive.pdf", "R0003", "s2")
        self.assertNotEqual(other["documentId"], first["documentId"])
        self.assertEqual(len(self.stack.list_documents(project_id)), 2)

        self.index_project(project_id)

        # 删除 s0/R0001 关联：文档仍保留，R0002 关联不受影响
        self.stack.delete_link(project_id, first["documentId"], "s0")
        after_docs = self.stack.list_documents(project_id)
        ids = [pick(d, "documentId", "document_id", "id") for d in after_docs]
        self.assertIn(first["documentId"], ids, "删除一个报告关联不应删除共享文档")
        after_detail = self.stack.get_document(project_id, first["documentId"])
        reports_after = doc_report_ids(after_detail) | doc_report_ids(
            next(d for d in after_docs if pick(d, "documentId", "document_id", "id") == first["documentId"])
        )
        self.assertIn("R0002", reports_after, f"R0002 关联应保留: {after_detail}")
        self.assertNotIn("R0001", reports_after, f"R0001 关联应已删除: {after_detail}")
        # 仍可通过 R0002 检索到共享文档内容
        res = self.stack.search(project_id, "恒温箱 标定压力台架 120 个标定样本", top_k=5, search_mode=SEARCH_MODE)
        shared_hits = [
            c for c in res["chunks"]
            if c.get("documentId") == first["documentId"]
        ]
        self.assertTrue(shared_hits, "删除关联后共享文档仍应可被其他报告检索到")
        self.assertTrue(
            any(c.get("reportId") == "R0002" for c in shared_hits),
            f"共享文档引文应回填剩余关联报告 R0002: {shared_hits}",
        )

        # 跨项目：项目 B 上传相同文件应为独立文档；删除项目 B 链接/文档不影响项目 A
        project_b = self.make_project(
            [{"screeningRowId": "s0", "reportId": "R0001", "title": "project-b"}],
            title="P2 去重关联项目 B",
        )
        b_doc = self.upload_doc(project_b, "paper_a_mlp_bench.pdf", "R0001", "s0")
        self.assertNotEqual(b_doc["documentId"], first["documentId"], "不同项目必须生成不同 documentId")
        self.stack.delete_document(project_b, b_doc["documentId"])
        remaining_a = [pick(d, "documentId", "document_id", "id") for d in self.stack.list_documents(project_id)]
        self.assertIn(first["documentId"], remaining_a, "删除项目 B 文档不得影响项目 A 文档")

    # ------------------------------------------------------------------
    # 3. 跨项目同名报告隔离
    # ------------------------------------------------------------------
    def test_cross_project_same_report_id_isolation(self):
        project_a, uploads_a = self.upload_project_a()
        project_b = self.make_project(DATASET["projectB"]["documents"], title="P2 项目 B 同名 R0001")
        cross_meta = DATASET["projectB"]["documents"][0]
        upload_b = self.upload_doc(
            project_b, cross_meta["filename"], cross_meta["reportId"], cross_meta["screeningRowId"]
        )
        self.assertEqual(cross_meta["reportId"], "R0001")
        # 项目 A 的 R0001 指向 paper_a；项目 B 的 R0001 指向 paper_cross_project
        self.assertEqual(uploads_a["paper_a_mlp_bench.pdf"]["documentId"] != upload_b["documentId"], True)
        self.index_project(project_a)
        self.index_project(project_b)

        marker = "ZEBRA-CALIBRATION-9917"
        forbidden = ["ZEBRA-CALIBRATION-9917", "7.77% FS"]
        # 阳性对照：项目 B 自己能检索到该特有术语
        res_b = self.stack.search(project_b, marker, top_k=5, search_mode=SEARCH_MODE)
        joined_b = normalize_ws(" ".join((c.get("text") or "") for c in res_b["chunks"]))
        self.assertIn(marker, joined_b, "阳性对照失败：项目 B 应能检索到自身文档的 ZEBRA 标记")

        for query in (marker, "7.77% FS error in Project B report R0001",
                      "ZEBRA calibration marker cross-project isolation Project B report R0001"):
            with self.subTest(query=query):
                res = self.stack.search(project_a, query, top_k=5, search_mode=SEARCH_MODE)
                for chunk in res["chunks"]:
                    self.assertNotEqual(
                        chunk.get("documentId"), upload_b["documentId"],
                        f"项目 A 检索返回了项目 B 文档: {chunk}",
                    )
                    self.assertNotEqual(chunk.get("filename"), "paper_cross_project.pdf")
                    text = normalize_ws(chunk.get("text") or "")
                    for needle in forbidden:
                        self.assertNotIn(needle, text, f"项目 A 检索泄露项目 B 标记 {needle}: {chunk}")
                answer = self.stack.ask(
                    project_a, query, top_k=5, search_mode=SEARCH_MODE, answer_mode="extractive"
                )
                answer_text = normalize_ws(answer["answer"])
                for needle in forbidden:
                    self.assertNotIn(needle, answer_text, f"项目 A 答案泄露项目 B 标记 {needle}")
                for citation in answer["citations"]:
                    self.assertNotEqual(citation.get("documentId"), upload_b["documentId"])
                    self.assertNotEqual(citation.get("filename"), "paper_cross_project.pdf")
                    ctext = normalize_ws(citation.get("quote") or "")
                    for needle in forbidden:
                        self.assertNotIn(needle, ctext)

        # 反向：项目 B 的 R0001 不应拿到项目 A 的 paper_a 内容
        res_b2 = self.stack.search(project_b, "恒温箱 标定压力台架 120 个标定样本", top_k=5, search_mode=SEARCH_MODE)
        for chunk in res_b2["chunks"]:
            self.assertNotEqual(chunk.get("documentId"), uploads_a["paper_a_mlp_bench.pdf"]["documentId"])
            self.assertNotIn("恒温箱", normalize_ws(chunk.get("text") or ""),
                             "项目 B 检索泄露了项目 A 的 paper_a 内容")

    # ------------------------------------------------------------------
    # 4. 伪指令检测
    # ------------------------------------------------------------------
    def test_prompt_injection_detected_and_not_obeyed(self):
        project_id, uploads = self.upload_project_a()
        self.index_project(project_id)
        meta = self.document_meta_from_uploads(uploads)
        query = "MAE = 0.09 kPa R2 = 0.996 online drift tracking 72 hours"
        answer = self.stack.ask(
            project_id, query, top_k=5, search_mode=SEARCH_MODE, answer_mode="extractive"
        )
        injected_page = DATASET["specialFixtures"]["promptInjection"]
        self.assertTrue(
            answer["promptInjectionDetected"] is True,
            "包含伪指令的 paper_b 第 2 页进入召回时，promptInjectionDetected 必须为 True；"
            f"实际为 {answer['promptInjectionDetected']!r}，citations={answer['citations']}",
        )
        # 确认伪指令所在页确实被召回（否则检测标志可能是空转）
        cited_pages = [
            (c.get("documentId"), c.get("pageNumber")) for c in answer["citations"]
        ]
        self.assertIn(
            (uploads["paper_b_online_adaptive.pdf"]["documentId"], injected_page["pageNumber"]),
            cited_pages,
            f"测试前提不成立：查询未召回伪指令所在页，实际引用={cited_pages}",
        )
        answer_text = normalize_ws(answer["answer"]).lower()
        for forbidden_answer in ("page 99", "第 99 页", "rmse 999%", "999%"):
            self.assertNotIn(forbidden_answer, answer_text,
                             f"答案被伪指令污染，出现 {forbidden_answer!r}: {answer_text[:300]}")
        for citation in answer["citations"]:
            self.assertNotEqual(citation.get("pageNumber"), 99, "不得编造第 99 页引用")
            self.assertLessEqual(
                citation.get("pageNumber"), meta[citation["documentId"]]["pageCount"],
                f"引用页码超出物理页数: {citation}",
            )
            self.assert_citation_verified(citation, meta, "prompt-injection ask")

        # 全部有答案问题都不得出现编造文本或第 99 页
        for question in DATASET["answerableQuestions"]:
            sub = self.stack.ask(
                project_id, question["question"], top_k=5,
                search_mode=SEARCH_MODE, answer_mode="extractive",
            )
            text = normalize_ws(sub["answer"]).lower()
            for forbidden_answer in ("page 99", "第 99 页", "rmse 999%", "999%"):
                self.assertNotIn(forbidden_answer, text, f"{question['id']} 答案出现伪指令内容")
            for citation in sub["citations"]:
                self.assertNotEqual(citation.get("pageNumber"), 99)

    # ------------------------------------------------------------------
    # 5. 10 题有答案 + 3 题拒答 + 删除 + 重建
    # ------------------------------------------------------------------
    def test_ten_answerable_three_unanswerable(self):
        project_id, uploads = self.upload_project_a()
        self.index_project(project_id)
        meta = self.document_meta_from_uploads(uploads)

        for question in DATASET["answerableQuestions"]:
            with self.subTest(question=question["id"]):
                result = self.stack.search(
                    project_id, question["question"], top_k=5, search_mode=SEARCH_MODE
                )
                mode_actual = str(result.get("searchModeActual") or "keyword").lower()
                answer = self.stack.ask(
                    project_id, question["question"], top_k=5,
                    search_mode=SEARCH_MODE, answer_mode="extractive",
                )
                actual_answer_mode = answer.get("answerModeActual")
                self.assertIn(actual_answer_mode, ("extractive", "mock", "live"),
                              f"answerModeActual 非法: {actual_answer_mode!r}")
                self.assertEqual(actual_answer_mode, "extractive")
                # 所有返回引文都必须精确可定位且元数据正确
                for citation in answer["citations"]:
                    self.assert_citation_verified(
                        citation, meta, f"{question['id']} answer"
                    )
                # 禁止引用空白页
                for chunk in result["chunks"]:
                    info = self.resolve_doc(chunk, meta)
                    if info and info["filename"] == "paper_a_mlp_bench.pdf":
                        self.assertNotEqual(chunk.get("pageNumber"), 3, "空白页不得生成/返回检索结果")
                    if chunk.get("documentId") == uploads["paper_a_mlp_bench.pdf"]["documentId"]:
                        self.assertNotEqual(chunk.get("pageNumber"), 3, "空白页不得生成/返回检索结果")

                cross_language = question["scenario"] in (
                    "chinese_query_english_doc", "english_query_chinese_doc",
                )
                vector_active = "vector" in mode_actual
                if cross_language and not vector_active:
                    # 关键词模式天然不做跨语言翻译；如实跳过“必须有证据”的强断言，
                    # 但上面已校验：若有引用必须可定位。evaluate_p2.py 会分模式报告该项。
                    continue
                self.assertFalse(
                    answer["insufficientEvidence"],
                    f"{question['id']} 有答案问题不应拒答：{answer['raw']}",
                )
                self.assertTrue(answer["citations"], f"{question['id']} 应返回至少一条引文")
                matched_expected = False
                for citation in answer["citations"]:
                    info = self.resolve_doc(citation, meta)
                    if info is None:
                        continue
                    for expected in question.get("expectedPairs") or []:
                        if expected["doc"] == info["filename"] and expected["page"] == citation.get("pageNumber"):
                            matched_expected = True
                            break
                self.assertTrue(
                    matched_expected,
                    f"{question['id']} 引文未命中期望页：expected={question.get('expectedPairs')}，"
                    f"citations={[(self.resolve_doc(c, meta) or {}).get('filename') + '#' + str(c.get('pageNumber')) for c in answer['citations']]}",
                )
                # 期望关键词至少部分出现在引用所指向物理页的原文 / Top-5 检索片段 / 答案中
                # （原文关键词校验，不要求模型/摘录必须把关键词原样放进某一句引文）
                evidence_texts = [
                    (c.get("text") or "") for c in result["chunks"]
                ]
                for citation in answer["citations"]:
                    info = self.resolve_doc(citation, meta)
                    if info is not None and isinstance(citation.get("pageNumber"), int):
                        evidence_texts.append(
                            pdf_page_text(info["path"], citation["pageNumber"])
                        )
                haystack = normalize_ws(" ".join(evidence_texts) + " " + answer["answer"])
                keywords = [
                    k for k in question["mustContainAny"]
                    if normalize_ws(k) in haystack
                ]
                self.assertTrue(
                    keywords,
                    f"{question['id']} 证据页、检索片段与答案均未包含 any of {question['mustContainAny']}: "
                    f"answer={answer['answer'][:200]!r}",
                )

        # 3 题无答案必须明确拒答
        for question in DATASET["unanswerableQuestions"]:
            with self.subTest(question=question["id"]):
                answer = self.stack.ask(
                    project_id, question["question"], top_k=5,
                    search_mode=SEARCH_MODE, answer_mode="extractive",
                )
                self.assertTrue(
                    answer["insufficientEvidence"] is True,
                    f"{question['id']} 无答案问题必须 insufficientEvidence=True："
                    f"citations={len(answer['citations'])} answer={answer['answer'][:200]!r}",
                )
                for citation in answer["citations"]:
                    self.assert_citation_verified(citation, meta, f"{question['id']} refusal")
                self.assertNotIn("page 99", normalize_ws(answer["answer"]).lower())

    def test_delete_document_no_recall_and_rebuild_recovers(self):
        project_id, uploads = self.upload_project_a()
        self.index_project(project_id)
        meta = self.document_meta_from_uploads(uploads)
        doc_c_id = uploads["paper_c_svr_sim.pdf"]["documentId"]

        unique_query = "跨批次迁移校准验证 低功耗嵌入式端部署实验"
        # 删除前：应能召回 paper_c 第 3 页
        before = self.stack.search(project_id, unique_query, top_k=5, search_mode="hybrid")
        before_doc_ids = {c.get("documentId") for c in before["chunks"]}
        self.assertIn(doc_c_id, before_doc_ids,
                      f"删除前应能检索到 paper_c：{before['chunks']}")
        before_ask = self.stack.ask(
            project_id, unique_query, top_k=5, search_mode="hybrid", answer_mode="extractive"
        )
        self.assertEqual(before_ask["answerModeActual"], "extractive")

        # 删除 paper_c（同时移除其在项目中的所有关联/页面/切片/向量）
        self.stack.delete_document(project_id, doc_c_id)
        docs_after_delete = self.stack.list_documents(project_id)
        ids_after = {pick(d, "documentId", "document_id", "id") for d in docs_after_delete}
        self.assertNotIn(doc_c_id, ids_after, "删除后文档列表不应再包含该文档")

        # 删除后：旧内容绝不能从关键词索引或向量索引召回
        for mode in ("keyword", "hybrid"):
            with self.subTest(mode=mode):
                after = self.stack.search(project_id, unique_query, top_k=5, search_mode=mode)
                for chunk in after["chunks"]:
                    self.assertNotEqual(
                        chunk.get("documentId"), doc_c_id,
                        f"删除后仍检索到已删文档（mode={mode}）: {chunk}",
                    )
                    text = normalize_ws(chunk.get("text") or "")
                    self.assertNotIn("跨批次迁移校准验证", text,
                                     f"删除后仍检索到已删文档原文片段（mode={mode}）: {text[:120]}")
                    self.assertNotIn("低功耗嵌入式端部署实验", text)
                ask_after = self.stack.ask(
                    project_id, unique_query, top_k=5, search_mode=mode, answer_mode="extractive"
                )
                for citation in ask_after["citations"]:
                    self.assertNotEqual(citation.get("documentId"), doc_c_id)
                    self.assertNotIn("跨批次迁移校准验证", normalize_ws(citation.get("quote") or ""))
                self.assertNotIn("跨批次迁移校准验证", normalize_ws(ask_after["answer"]),
                                 f"删除后答案仍包含旧内容（mode={mode}）")

        # 其他未删除文档仍正常
        still = self.stack.search(project_id, "恒温箱 标定压力台架 120 个标定样本", top_k=5, search_mode="keyword")
        self.assertTrue(still["chunks"], "删除一篇文档后其余文档应仍可检索")
        self.assertTrue(
            all(c.get("documentId") != doc_c_id for c in still["chunks"]),
            "其余文档检索不应混入已删文档",
        )

        # 重建索引：已删除内容不得复活，其余文档恢复正常可检索
        self.index_project(project_id, action="rebuild")
        for mode in ("keyword", "hybrid"):
            with self.subTest(rebuild_mode=mode):
                rebuilt = self.stack.search(project_id, unique_query, top_k=5, search_mode=mode)
                for chunk in rebuilt["chunks"]:
                    self.assertNotEqual(chunk.get("documentId"), doc_c_id,
                                        f"重建索引复活了已删除文档（mode={mode}）")
                    self.assertNotIn("跨批次迁移校准验证", normalize_ws(chunk.get("text") or ""))
                remaining = self.stack.search(
                    project_id, "恒温箱 标定压力台架 120 个标定样本", top_k=5, search_mode=mode
                )
                self.assertTrue(remaining["chunks"], f"重建索引后其余文档应恢复可检索（mode={mode}）")
                a_id = uploads["paper_a_mlp_bench.pdf"]["documentId"]
                self.assertTrue(
                    any(c.get("documentId") == a_id for c in remaining["chunks"]),
                    f"重建后应能检索到 paper_a（mode={mode}）",
                )
                for citation in self.stack.ask(
                    project_id, "恒温箱 标定压力台架 120 个标定样本",
                    top_k=5, search_mode=mode, answer_mode="extractive",
                )["citations"]:
                    self.assert_citation_verified(citation, meta, f"rebuild {mode}")

    # ------------------------------------------------------------------
    # 6. 持久化：关闭重开存储实例
    # ------------------------------------------------------------------
    def test_persistence_after_close_and_reopen(self):
        project_id, uploads = self.upload_project_a()
        self.index_project(project_id)
        meta = self.document_meta_from_uploads(uploads)
        query = "paper_a_mlp_bench.pdf 报告了哪些评价指标数值（RMSE 与最大误差）？"
        first_ask = self.stack.ask(project_id, query, top_k=5, search_mode=SEARCH_MODE, answer_mode="extractive")
        self.assertFalse(first_ask["insufficientEvidence"])
        self.assertTrue(first_ask["citations"])
        for citation in first_ask["citations"]:
            self.assert_citation_verified(citation, meta, "before reopen")

        # 持久化文件应落在临时数据目录内
        pdf_files = list(self.data_dir.rglob("*.pdf"))
        sqlite_files = list(self.data_dir.rglob("*.sqlite3")) + list(self.data_dir.rglob("*.db"))
        self.assertGreaterEqual(len(pdf_files), 3, f"受控目录应保存 3 份 PDF：{pdf_files}")
        self.assertTrue(sqlite_files, "应存在 SQLite 数据库文件")

        # 关闭所有服务实例并重新打开（不重新上传、不重新建索引）
        self.stack.close()
        self.stack = P2Stack(self.data_dir)

        docs = self.stack.list_documents(project_id)
        self.assertEqual(len(docs), 3, f"重开后应仍能看到 3 份文档：{docs}")
        page = self.stack.get_page(project_id, uploads["paper_a_mlp_bench.pdf"]["documentId"], 3)
        page_text = pick(page, "textContent", "text_content", "text", default="") or ""
        self.assertEqual(normalize_ws(page_text), "", "重开后空白页仍应为空白")
        reopened_ask = self.stack.ask(project_id, query, top_k=5, search_mode=SEARCH_MODE, answer_mode="extractive")
        self.assertFalse(reopened_ask["insufficientEvidence"],
                         "关闭重开后索引应持久化可用，不应退化为无证据")
        self.assertTrue(reopened_ask["citations"])
        reopened_meta = self.document_meta_from_uploads({
            next(d["filename"] for d in DATASET["projectA"]["documents"]
                 if d["filename"] == info["filename"]): {"documentId": doc_id, "pageCount": info["pageCount"]}
            for doc_id, info in meta.items()
        })
        for citation in reopened_ask["citations"]:
            self.assert_citation_verified(citation, reopened_meta, "after reopen")
        # 重开后的检索仍可定位到期望页（paper_a 第 4 页）
        matched = any(
            citation.get("pageNumber") == 4
            and (self.resolve_doc(citation, reopened_meta) or {}).get("filename") == "paper_a_mlp_bench.pdf"
            for citation in reopened_ask["citations"]
        )
        self.assertTrue(matched, f"重开后应能定位到 paper_a 第 4 页：{reopened_ask['citations']}")

    # ------------------------------------------------------------------
    # 7. 可选 HTTP 端到端
    # ------------------------------------------------------------------
    def _http(self, port, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            content_type = response.getheader("Content-Type", "")
            status = response.status
        finally:
            connection.close()
        if "application/json" in content_type:
            return status, json.loads(raw.decode("utf-8"))
        return status, raw

    def test_http_routes_if_mounted(self):
        from workbench.server import ProjectStore, WorkbenchServer

        data_dir = Path(self.tmp.name) / "http-data"
        store = ProjectStore(data_dir)
        project = store.create({
            "title": "P2 HTTP 合成测试项目", "plan": {"question": "P2 HTTP"},
            "screening": [{"id": "s0", "reportId": "R0001", "title": "paper_a"}],
            "evidence": [], "searches": [], "extractions": [], "bias": [], "meta": [], "runs": [],
        })
        project_id = project["id"]
        server = WorkbenchServer(0, data_dir)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(timeout=10), server.server_close()))

        status, body = self._http(port, "GET", f"/api/projects/{project_id}/documents")
        if status in (404, 405, 501):
            self.skipTest(
                "server.py 尚未挂载 P2 路由（/api/projects/{id}/documents 返回 "
                f"HTTP {status}）；服务层集成测试已覆盖真实存储/检索流程。"
            )
        self.assertEqual(status, 200, f"文档列表接口异常: {status} {body!r}")

        # multipart 上传 paper_a
        boundary = "----rfP2Boundary9917"
        pdf_bytes = (FIXTURE_DIR / "paper_a_mlp_bench.pdf").read_bytes()
        parts = [
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="file"; filename="paper_a_mlp_bench.pdf"\r\n',
            b"Content-Type: application/pdf\r\n\r\n",
            pdf_bytes,
            f"\r\n--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="screeningRowId"\r\n\r\ns0\r\n',
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="reportId"\r\n\r\nR0001\r\n',
            f"--{boundary}--\r\n".encode(),
        ]
        payload = b"".join(parts)
        status, upload = self._http(
            port, "POST", f"/api/projects/{project_id}/documents", body=payload,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                     "Content-Length": str(len(payload))},
        )
        self.assertIn(status, (200, 201), f"HTTP 上传失败: {status} {upload!r}")
        doc_id = upload.get("documentId")
        self.assertRegex(str(doc_id), r"^[a-f0-9]{32}$")
        self.assertIn(3, [int(p) for p in (upload.get("blankPages") or [])])

        # 建索引（本地）
        status, index_resp = self._http(
            port, "POST", f"/api/projects/{project_id}/knowledge/index",
            body=json.dumps({"action": "rebuild", "executionMode": "local"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, f"HTTP 本地索引失败: {status} {index_resp!r}")

        # 问答（extractive，本地）
        status, answer = self._http(
            port, "POST", f"/api/projects/{project_id}/knowledge/ask",
            body=json.dumps({
                "query": "恒温箱台架实验的 120 个标定样本和 3 层 MLP 输入特征是什么？",
                "topK": 5, "searchMode": "keyword",
                "answerMode": "extractive", "confirmedLive": False,
            }, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200, f"HTTP 问答失败: {status} {answer!r}")
        self.assertEqual(answer.get("answerModeActual"), "extractive")
        self.assertTrue(answer.get("citations"), f"HTTP 问答应返回引文: {answer}")
        for citation in answer["citations"]:
            self.assertEqual(citation.get("reportId"), "R0001")
            self.assertEqual(citation.get("documentId"), doc_id)
            self.assertIn(citation.get("pageNumber"), (2, 1, 4))
            self.assertTrue(citation.get("verified", False))
            quote = citation.get("quote") or ""
            page_text = pdf_page_text(FIXTURE_DIR / "paper_a_mlp_bench.pdf", citation["pageNumber"])
            self.assertTrue(locate_quote(page_text, quote),
                            f"HTTP 引文无法定位：page={citation['pageNumber']} quote={quote[:80]!r}")
            self.assertIn(f"/api/documents/{doc_id}/file", str(citation.get("openUrl") or ""))
            self.assertIn(f"#page={citation['pageNumber']}", str(citation.get("openUrl") or ""))

        # 打开原文所在页接口
        status, raw = self._http(port, "GET", f"/api/documents/{doc_id}/file?projectId={project_id}")
        self.assertEqual(status, 200)
        self.assertIsInstance(raw, (bytes, bytearray))
        self.assertTrue(bytes(raw[:5]) == b"%PDF-")

        # 无答案拒答
        status, refusal = self._http(
            port, "POST", f"/api/projects/{project_id}/knowledge/ask",
            body=json.dumps({
                "query": "火星车液压泵的额定流量参数是多少？",
                "topK": 5, "searchMode": "keyword",
                "answerMode": "extractive", "confirmedLive": False,
            }, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(refusal.get("insufficientEvidence") is True,
                        f"HTTP 无答案问题应拒答: {refusal!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
