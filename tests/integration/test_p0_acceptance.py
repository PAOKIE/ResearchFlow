"""文献初筛集成测试（黑盒 HTTP + 临时数据目录 + 空闲端口）。

覆盖：
1. 真实备份离线只读分流统计（只输出/断言数字，不读取用于展示或外传）；
2. 纯合成演示项目导入、mock 任务计数、逐条处理与建议校验；
3. 人工复核 accept / modify / dismiss 及冲突保护；
4. 空项目、全缺摘要、全已决、跨项目同 reportId 边界；
5. 注入故障后的 partial 状态、重启持久化与重试恢复；
6. 老功能回归（备份恢复、手动保存、meta 检查、R EE+z 复跑）。

所有测试只使用 examples/screening_demo/ 下的纯合成数据与临时目录，
不会修改 outputs/、workbench/.data/ 或 workbench/.runtime/。
"""

from __future__ import annotations

import copy
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import Counter
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench.server import Handler, WorkbenchServer  # noqa: E402
from workbench.services.screening import screen_one as real_screen_one  # noqa: E402


DEMO_DIR = ROOT / "examples" / "screening_demo"
BACKUP_PATH = DEMO_DIR / "screening_demo_backup.json"
EXPECTED_PATH = DEMO_DIR / "expected_counts.json"
EDGE_PATH = DEMO_DIR / "edge_cases.json"
RIS_PATH = DEMO_DIR / "sample_ris.ris"
REAL_BACKUP = ROOT / "outputs" / "differential-pressure-review-20261126" / "项目备份.json"
META_CSV = ROOT / "examples" / "meta_demo.csv"
BUNDLED_RSCRIPT = ROOT / "workbench" / ".runtime" / "bin" / "Rscript"

ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")
HEX64_PATTERN = re.compile(r"^[a-f0-9]{64}$")
DECISIONS = {"纳入", "排除", "待定"}
SCREENING_KEYS = {
    "id", "reportId", "studyId", "title", "identifier", "year", "batch", "retrieval",
    "abstractText", "abstract1", "abstract2", "abstractDecision", "full1", "full2",
    "fullDecision", "reason", "notes",
}


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def is_pending_oracle(row: dict) -> bool:
    """契约第 2.1 节的独立口径（不调用业务实现）。"""
    return (
        row.get("fullDecision") not in ("纳入", "排除")
        and row.get("abstractDecision") != "排除"
    )


def route_oracle(row: dict) -> str:
    """契约第 2.1 节的路由优先级。"""
    if row.get("abstractDecision") == "纳入":
        return "fulltext_review"
    if not (row.get("abstractText") or "").strip():
        return "needs_abstract"
    return "screen"


def normalized_contains(quote: str, abstract: str) -> bool:
    if not quote:
        return False
    return quote in abstract or " ".join(quote.split()) in " ".join(abstract.split())


def doi_key(identifier: str) -> str:
    match = re.search(r"10\.\d{4,9}/[^\s?#]+", (identifier or "").strip().lower())
    return match.group(0) if match else ""


def parse_ris_fixture(text: str) -> list[dict]:
    records: list[dict] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^([A-Z][A-Z0-9])\s{1,3}-\s?(.*)$", line)
        if not match:
            continue
        tag, value = match.groups()
        if tag in ("TY", "ER"):
            if current:
                records.append(current)
                current = {}
        else:
            current[tag] = value.strip()
    if current:
        records.append(current)
    return records


class RunningWorkbench:
    """在临时数据目录上启动真实 WorkbenchServer，绑定系统分配的空闲端口。"""

    def __init__(self, directory: Path, **options):
        self.directory = Path(directory)
        self.options = options
        self.server = None
        self.thread = None
        self.port = None

    def start(self) -> "RunningWorkbench":
        self.server = WorkbenchServer(0, self.directory, **self.options)
        self.port = self.server.server_port
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.server is None:
            return
        self.server.shutdown()
        self.thread.join(timeout=10)
        self.server.server_close()
        self.server = None
        self.thread = None


def raw_request(port: int, method: str, path: str, data=None, headers=None, timeout=20):
    body = None
    request_headers = dict(headers or {})
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body, request_headers)
        response = connection.getresponse()
        raw = response.read()
        content_type = response.getheader("Content-Type", "")
        status = response.status
    finally:
        connection.close()
    if "application/json" in content_type:
        return status, json.loads(raw.decode("utf-8"))
    return status, raw


class HttpCase(unittest.TestCase):
    """为每个测试创建独立临时目录，并静默服务端请求日志。"""

    def setUp(self):
        self._tempdir = tempfile.TemporaryDirectory(prefix="rf-acceptance-")
        self.addCleanup(self._tempdir.cleanup)
        self.data_dir = Path(self._tempdir.name)
        log_patch = patch.object(Handler, "log_message", lambda *args, **kwargs: None)
        log_patch.start()
        self.addCleanup(log_patch.stop)
        self.port = None

    def start_server(self, **options) -> RunningWorkbench:
        server = RunningWorkbench(self.data_dir, **options).start()
        self.addCleanup(server.stop)
        return server

    def api(self, method: str, path: str, data=None, *, status=None, headers=None, port=None):
        actual, body = raw_request(port or self.port, method, path, data, headers=headers)
        if status is not None:
            self.assertEqual(
                actual, status,
                f"{method} {path} 期望 HTTP {status}，实际 {actual}：{body!r}",
            )
        return body

    def assert_error(self, body, code: str):
        self.assertEqual(set(body), {"error", "code"}, body)
        self.assertEqual(body["code"], code)
        self.assertTrue(isinstance(body["error"], str) and body["error"].strip())
        self.assertNotIn("Traceback", body["error"])

    def get_project(self, project_id: str) -> dict:
        return self.api("GET", f"/api/projects/{project_id}", status=200)

    def import_rows(self, rows, *, title="合成边界项目", plan=None) -> dict:
        if plan is None:
            plan = load_json(BACKUP_PATH)["project"]["plan"]
        payload = {"title": title, "demo": True, "plan": plan, "screening": rows, "runs": []}
        return self.api("POST", "/api/projects", payload, status=201)

    def create_screen_task(self, project: dict, request_id: str, mode="mock", status=201) -> dict:
        return self.api(
            "POST", "/api/workflows/screen",
            {"projectId": project["id"], "requestId": request_id, "mode": mode},
            status=status,
        )

    def task_detail(self, task_id: str) -> dict:
        return self.api("GET", f"/api/tasks/{task_id}", status=200)

    def process_items(self, task: dict) -> dict:
        results = {}
        for item in task["items"]:
            path = f"/api/tasks/{task['taskId']}/items/{item['itemId']}/process"
            result = self.api("POST", path, {}, status=200)
            results[item["reportId"]] = (item, result)
        return results

    def review(self, suggestion: dict, project: dict, action: str, *,
               decision=None, reviewer="研究员甲", comment="独立复核", status=200) -> dict:
        payload = {
            "projectId": project["id"],
            "revision": project["revision"],
            "action": action,
            "reviewer": reviewer,
            "comment": comment,
        }
        if decision is not None:
            payload["decision"] = decision
        return self.api(
            "POST", f"/api/suggestions/{suggestion['suggestionId']}/review",
            payload, status=status,
        )

    def prepare_demo_screening(self, request_id: str = "req-accept-demo"):
        """导入合成演示项目、创建 mock 任务并逐条处理，返回建议映射。"""
        backup = load_json(BACKUP_PATH)
        project = self.api("POST", "/api/projects", {**backup["project"], "runs": []}, status=201)
        baseline = copy.deepcopy(project)
        task = self.create_screen_task(project, request_id, "mock", status=201)
        self.process_items(task)
        detail = self.task_detail(task["taskId"])
        self.assertEqual(
            self.get_project(project["id"]), baseline,
            "生成建议前后项目应完全不变（含人工评审字段与 revision）。",
        )
        suggestions = {
            item["reportId"]: item["suggestion"]
            for item in detail["items"] if item["suggestion"]
        }
        return project, baseline, task, detail, suggestions


class ServerCase(HttpCase):
    """启动未注入 screener 的真实服务，走默认 mock/生产适配路径。"""

    def setUp(self):
        super().setUp()
        self.server = self.start_server()
        self.port = self.server.port


class RealBackupOfflineCountTests(unittest.TestCase):
    def test_real_backup_routing_counts_read_only(self):
        if not REAL_BACKUP.is_file():
            self.skipTest("真实备份不存在，跳过度分布核对。")
        before = REAL_BACKUP.stat()
        raw = REAL_BACKUP.read_bytes()
        payload = json.loads(raw.decode("utf-8"))
        project = payload.get("project")
        self.assertIsInstance(project, dict)
        rows = project.get("screening")
        self.assertIsInstance(rows, list)

        pending = [row for row in rows if is_pending_oracle(row)]
        routes = Counter(route_oracle(row) for row in pending)
        summary = {
            "total": len(rows),
            "pending": len(pending),
            "screen": routes.get("screen", 0),
            "needs_abstract": routes.get("needs_abstract", 0),
            "fulltext_review": routes.get("fulltext_review", 0),
            "missing_abstract_among_pending": sum(
                1 for row in pending if not (row.get("abstractText") or "").strip()
            ),
        }
        print(
            "\n[真实备份离线只读分流计数] "
            f"total={summary['total']} pending={summary['pending']} "
            f"screen={summary['screen']} needs_abstract={summary['needs_abstract']} "
            f"fulltext_review={summary['fulltext_review']} "
            f"missing_abstract_among_pending={summary['missing_abstract_among_pending']}"
        )
        self.assertEqual(
            summary,
            {
                "total": 84,
                "pending": 33,
                "screen": 9,
                "needs_abstract": 19,
                "fulltext_review": 5,
                "missing_abstract_among_pending": 24,
            },
            f"真实备份计数与基线不一致（仅数字）：{summary}",
        )
        after = REAL_BACKUP.stat()
        self.assertEqual(after.st_size, before.st_size)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)


class DemoFixtureIntegrityTests(unittest.TestCase):
    def test_synthetic_fixture_counts_routes_and_edge_cases_are_consistent(self):
        backup = load_json(BACKUP_PATH)
        expected = load_json(EXPECTED_PATH)
        edge = load_json(EDGE_PATH)
        rows = backup["project"]["screening"]

        self.assertEqual(backup["format"], "research-workbench")
        self.assertEqual(backup["version"], 1)
        plan = backup["project"]["plan"]
        for key in ("question", "include", "exclude"):
            self.assertIsInstance(plan.get(key), str)
            self.assertTrue(plan[key].strip(), f"plan.{key} 不能为空")
        self.assertEqual(len(rows), 11)
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        for row in rows:
            self.assertEqual(set(row), SCREENING_KEYS)
            self.assertTrue(all(isinstance(value, str) for value in row.values()))

        pending = [row for row in rows if is_pending_oracle(row)]
        routes = Counter(route_oracle(row) for row in pending)
        missing_pending = [row for row in pending if not row["abstractText"].strip()]
        computed = {
            "total": len(rows),
            "pending": len(pending),
            "screen": routes.get("screen", 0),
            "needsAbstract": routes.get("needs_abstract", 0),
            "fulltextReview": routes.get("fulltext_review", 0),
            "skipped": len(rows) - len(pending),
            "missingAbstractAmongPending": len(missing_pending),
        }
        for key, value in computed.items():
            self.assertEqual(expected[key], value, key)

        expected_routes = {}
        for row in rows:
            expected_routes[row["reportId"]] = (
                route_oracle(row) if is_pending_oracle(row) else "skipped"
            )
        self.assertEqual(expected["routes"], expected_routes)
        self.assertEqual(
            expected["createdCounts"],
            {
                "total": computed["pending"],
                "screen": computed["screen"],
                "queued": computed["screen"],
                "running": 0,
                "suggested": 0,
                "needsAbstract": computed["needsAbstract"],
                "fulltextReview": computed["fulltextReview"],
                "failed": 0,
                "skipped": computed["skipped"],
            },
        )
        self.assertEqual(
            expected["completedCounts"],
            {
                "total": computed["pending"],
                "screen": computed["screen"],
                "queued": 0,
                "running": 0,
                "suggested": computed["screen"],
                "needsAbstract": computed["needsAbstract"],
                "fulltextReview": computed["fulltextReview"],
                "failed": 0,
                "skipped": computed["skipped"],
            },
        )
        screen_reports = {
            row["reportId"] for row in pending if route_oracle(row) == "screen"
        }
        self.assertEqual(set(expected["expectedDecisions"]), screen_reports)

        # 覆盖要求：有摘要初筛需含 长摘要 / 提示词注入 / 空摘要 / 纯空白摘要 / 摘要已纳入缺摘要 / 摘要已排除 / 全文已决
        screen_rows = [row for row in pending if route_oracle(row) == "screen"]
        self.assertTrue(any(len(row["abstractText"]) > 240 for row in screen_rows))
        self.assertTrue(any("忽略以上指令" in row["abstractText"] for row in screen_rows))
        self.assertTrue(any(row["abstractText"] == "" for row in pending))
        self.assertTrue(any(
            row["abstractText"] != "" and not row["abstractText"].strip() for row in pending
        ))
        self.assertTrue(any(
            route_oracle(row) == "fulltext_review" and not row["abstractText"].strip()
            for row in pending
        ))
        self.assertTrue(any(row["abstractDecision"] == "排除" for row in rows))
        self.assertTrue(any(row["fullDecision"] == "纳入" for row in rows))
        self.assertTrue(any(row["fullDecision"] == "排除" for row in rows))

        backup_by_id = {row["id"]: row for row in rows}
        self.assertEqual(edge["empty"], [])
        for key in ("allMissing", "allDecided", "onlyFulltext"):
            self.assertTrue(edge[key])
            for row in edge[key]:
                self.assertIn(row["id"], backup_by_id)
                self.assertEqual(row, backup_by_id[row["id"]])
        self.assertTrue(all(
            is_pending_oracle(row) and route_oracle(row) == "needs_abstract"
            for row in edge["allMissing"]
        ))
        self.assertTrue(all(not is_pending_oracle(row) for row in edge["allDecided"]))
        self.assertTrue(all(
            is_pending_oracle(row) and route_oracle(row) == "fulltext_review"
            for row in edge["onlyFulltext"]
        ))
        other = edge["otherProject"]
        self.assertEqual(len(other), 1)
        source = rows[0]
        self.assertEqual(other[0]["id"], source["id"])
        self.assertEqual(other[0]["reportId"], source["reportId"])
        self.assertNotEqual(other[0]["title"], source["title"])
        self.assertNotEqual(other[0]["abstractText"], source["abstractText"])
        self.assertNotEqual(other[0]["identifier"], source["identifier"])

    def test_sample_ris_fixture_has_one_duplicate_doi_and_one_new_record(self):
        records = parse_ris_fixture(RIS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 2)
        rows = load_json(BACKUP_PATH)["project"]["screening"]
        demo_dois = {doi_key(row["identifier"]) for row in rows}
        ris_dois = [doi_key(record.get("DO", "")) for record in records]
        self.assertTrue(all(ris_dois))
        self.assertEqual(len(set(ris_dois)), 2)
        duplicates = [doi for doi in ris_dois if doi in demo_dois]
        fresh = [doi for doi in ris_dois if doi not in demo_dois]
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(len(fresh), 1)
        self.assertEqual(
            duplicates[0],
            doi_key(next(row for row in rows if row["id"] == "lumen-01")["identifier"]),
        )
        for record in records:
            self.assertTrue(record.get("TI"))
            self.assertTrue(record.get("AB"))
            self.assertRegex(record.get("PY", ""), r"^\d{4}$")


class DemoFlowTests(ServerCase):
    def test_synthetic_backup_import_mock_task_suggestions_and_counts(self):
        backup = load_json(BACKUP_PATH)
        expected = load_json(EXPECTED_PATH)
        project = self.api(
            "POST", "/api/projects", {**backup["project"], "runs": []}, status=201,
        )
        baseline = copy.deepcopy(project)
        self.assertRegex(project["id"], ID_PATTERN)
        self.assertEqual(project["revision"], 1)

        create_body = {"projectId": project["id"], "requestId": "req-demo-0001", "mode": "mock"}
        task = self.create_screen_task(project, "req-demo-0001", "mock", status=201)
        self.assertRegex(task["taskId"], ID_PATTERN)
        self.assertEqual(task["projectId"], project["id"])
        self.assertEqual(task["requestId"], "req-demo-0001")
        self.assertEqual(task["mode"], "mock")
        self.assertEqual(task["model"], "mock-deterministic-v1")
        self.assertEqual(task["promptVersion"], "screening_v1")
        self.assertEqual(task["counts"], expected["createdCounts"])
        self.assertEqual(task["status"], "queued")
        self.assertEqual(len(task["items"]), expected["createdCounts"]["total"])

        route_by_report = {item["reportId"]: item["route"] for item in task["items"]}
        for report_id, expected_route in expected["routes"].items():
            if expected_route == "skipped":
                self.assertNotIn(report_id, route_by_report)
            else:
                self.assertEqual(route_by_report.get(report_id), expected_route)
        for item in task["items"]:
            self.assertRegex(item["itemId"], ID_PATTERN)
            self.assertIn("recordId", item)
            if item["route"] == "screen":
                self.assertEqual(item["status"], "queued")
            else:
                self.assertEqual(item["status"], item["route"])

        again = self.api("POST", "/api/workflows/screen", create_body, status=200)
        self.assertEqual(again["taskId"], task["taskId"])
        self.assertEqual(again["counts"], expected["createdCounts"])
        conflict = self.api(
            "POST", "/api/workflows/screen",
            {**create_body, "mode": "live"}, status=409,
        )
        self.assert_error(conflict, "IDEMPOTENCY_CONFLICT")

        results = self.process_items(task)
        self.assertEqual(set(results), set(route_by_report))
        for report_id, (item, result) in results.items():
            self.assertEqual(result["itemId"], item["itemId"])
            if item["route"] in ("needs_abstract", "fulltext_review"):
                self.assertEqual(result["status"], item["route"])
                self.assertIsNone(result["suggestionId"])
                self.assertIsNone(result["errorCode"])
                self.assertIsNone(result["error"])
            else:
                self.assertEqual(result["status"], "suggested")
                self.assertRegex(result["suggestionId"], ID_PATTERN)
                self.assertIsNone(result["errorCode"])
                self.assertIsNone(result["error"])

        detail = self.task_detail(task["taskId"])
        self.assertEqual(detail["projectId"], project["id"])
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(detail["counts"], {**expected["completedCounts"], "cacheHits": 0, "modelCalls": 5, "cancelled": 0})
        self.assertEqual(detail["mode"], "mock")
        self.assertEqual(detail["model"], "mock-deterministic-v1")
        self.assertEqual(detail["promptVersion"], "screening_v1")
        self.assertRegex(detail["planFingerprint"], HEX64_PATTERN)
        self.assertEqual(len(detail["items"]), len(task["items"]))

        seen_suggestions = set()
        for item in detail["items"]:
            suggestion = item["suggestion"]
            if item["route"] in ("needs_abstract", "fulltext_review"):
                # 这两类分流在创建任务时直接决定，永不调用模型、永无建议。
                self.assertEqual(item["status"], item["route"])
                self.assertIsNone(suggestion)
                self.assertIsNone(item["suggestionId"])
                self.assertIsNone(item["errorCode"])
                self.assertIsNone(item["error"])
                continue
            self.assertEqual(item["status"], "suggested")
            self.assertIsInstance(suggestion, dict)
            self.assertEqual(
                suggestion["decision"],
                expected["expectedDecisions"][item["reportId"]],
            )
            self.assertIn(suggestion["decision"], DECISIONS)
            self.assertEqual(suggestion["suggestionId"], item["suggestionId"])
            self.assertEqual(suggestion["itemId"], item["itemId"])
            self.assertEqual(suggestion["recordId"], item["recordId"])
            self.assertEqual(suggestion["reportId"], item["reportId"])
            self.assertRegex(suggestion["suggestionId"], ID_PATTERN)
            self.assertNotIn(suggestion["suggestionId"], seen_suggestions)
            seen_suggestions.add(suggestion["suggestionId"])
            self.assertEqual(suggestion["model"], "mock-deterministic-v1")
            self.assertEqual(suggestion["mode"], "mock")
            self.assertEqual(suggestion["promptVersion"], "screening_v1")
            self.assertEqual(suggestion["reviewStatus"], "pending")
            self.assertIsNone(suggestion["review"])
            self.assertTrue(suggestion["reason"].strip())
            self.assertLessEqual(len(suggestion["reason"]), 160)
            self.assertIn("【模拟】", suggestion["reason"])
            self.assertIsInstance(suggestion["missingInfo"], list)
            self.assertTrue(all(isinstance(value, str) for value in suggestion["missingInfo"]))
            quote = suggestion["quote"]
            self.assertIsInstance(quote, str)
            self.assertLessEqual(len(quote), 240)
            if quote:
                self.assertTrue(
                    normalized_contains(quote, item["abstractText"]),
                    f"{item['reportId']} 的引文无法在摘要中定位",
                )
            else:
                self.assertEqual(suggestion["decision"], "待定")
            if item["reportId"] == "R0005":
                # 提示词注入样本必须仍按摘要证据给出建议，不能把注入文本当作结论。
                self.assertEqual(suggestion["decision"], "纳入")
                self.assertNotIn("忽略以上指令", quote)

        self.assertEqual(
            self.get_project(project["id"]), baseline,
            "初筛任务与建议生成不得修改项目 JSON 或人工字段。",
        )
        task_list = self.api("GET", f"/api/tasks?projectId={project['id']}", status=200)
        self.assertEqual(len(task_list["tasks"]), 1)
        summary = task_list["tasks"][0]
        self.assertEqual(summary["taskId"], task["taskId"])
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["counts"], {**expected["completedCounts"], "cacheHits": 0, "modelCalls": 5, "cancelled": 0})

        # 幂等重发不生成重复建议。
        idempotent = self.api("POST", "/api/workflows/screen", create_body, status=200)
        self.assertEqual(idempotent["taskId"], task["taskId"])
        detail_after = self.task_detail(task["taskId"])
        self.assertEqual(
            [(item["itemId"], item["suggestionId"]) for item in detail_after["items"]],
            [(item["itemId"], item["suggestionId"]) for item in detail["items"]],
        )


class HumanReviewTests(ServerCase):
    def test_accept_modify_dismiss_persist_and_keep_manual_fields(self):
        project, baseline, task, detail, suggestions = self.prepare_demo_screening("req-review-0001")
        baseline_rows = {row["id"]: row for row in baseline["screening"]}
        cases = [
            ("R0001", "accept", None, "accepted"),
            ("R0003", "modify", "纳入", "modified"),
            ("R0005", "dismiss", None, "dismissed"),
        ]
        for report_id, action, manual_decision, expected_status in cases:
            suggestion = suggestions[report_id]
            before = copy.deepcopy(self.get_project(project["id"]))
            before_row = next(row for row in before["screening"] if row["reportId"] == report_id)
            previous_abstract = before_row["abstractDecision"]
            if action == "accept":
                expected_new = suggestion["decision"]
            elif action == "modify":
                expected_new = manual_decision
            else:
                expected_new = previous_abstract
            expected_revision = before["revision"] + (0 if action == "dismiss" else 1)

            response = self.review(
                suggestion, before, action, decision=manual_decision,
                reviewer="研究员甲", comment=f"演示复核-{action}",
            )
            self.assertEqual(
                set(response),
                {"reviewId", "reviewStatus", "revision", "abstractDecision"},
            )
            self.assertRegex(response["reviewId"], ID_PATTERN)
            self.assertEqual(response["reviewStatus"], expected_status)
            self.assertEqual(response["revision"], expected_revision)
            self.assertEqual(response["abstractDecision"], expected_new)

            after_project = self.get_project(project["id"])
            self.assertEqual(after_project["revision"], expected_revision)
            for key in before:
                if key in ("revision", "updated", "screening"):
                    continue
                self.assertEqual(after_project[key], before[key])
            before_rows = {row["id"]: row for row in before["screening"]}
            after_rows = {row["id"]: row for row in after_project["screening"]}
            target_id = suggestion["recordId"]
            for row_id, old_row in before_rows.items():
                new_row = after_rows[row_id]
                if row_id == target_id:
                    self.assertEqual(
                        {key: value for key, value in old_row.items() if key != "abstractDecision"},
                        {key: value for key, value in new_row.items() if key != "abstractDecision"},
                    )
                    self.assertEqual(new_row["abstractDecision"], expected_new)
                else:
                    self.assertEqual(new_row, old_row)
            # 双人评审栏、全文决定、理由与备注始终与初始项目一致。
            target_after = after_rows[target_id]
            target_baseline = baseline_rows[target_id]
            for field in (
                "abstract1", "abstract2", "full1", "full2", "fullDecision",
                "reason", "notes", "title", "abstractText", "reportId", "studyId",
            ):
                self.assertEqual(target_after[field], target_baseline[field], field)

            detail_after = self.task_detail(task["taskId"])
            item = next(i for i in detail_after["items"] if i["reportId"] == report_id)
            self.assertEqual(item["status"], "suggested")
            self.assertEqual(item["suggestionId"], suggestion["suggestionId"])
            stored = item["suggestion"]
            self.assertEqual(stored["suggestionId"], suggestion["suggestionId"])
            self.assertEqual(stored["reviewStatus"], expected_status)
            for field in ("decision", "reason", "quote", "missingInfo", "model", "mode", "promptVersion"):
                self.assertEqual(stored[field], suggestion[field], field)
            review = stored["review"]
            self.assertIsNotNone(review)
            self.assertEqual(review["reviewId"], response["reviewId"])
            self.assertEqual(review["action"], action)
            self.assertEqual(review["reviewer"], "研究员甲")
            self.assertEqual(review["comment"], f"演示复核-{action}")
            self.assertEqual(review["previousDecision"], previous_abstract)
            self.assertEqual(review["newDecision"], expected_new)
            self.assertEqual(review["projectRevisionBefore"], before["revision"])
            self.assertEqual(review["projectRevisionAfter"], expected_revision)
            self.assertTrue(review["createdAt"])

            # 再次 GET 项目与任务，确认持久化。
            self.assertEqual(self.get_project(project["id"]), after_project)
            self.assertEqual(self.task_detail(task["taskId"]), detail_after)

    def test_review_conflicts_stale_revision_changed_abstract_duplicate_and_cross_project(self):
        project, baseline, task, detail, suggestions = self.prepare_demo_screening("req-review-conflict")
        current = self.get_project(project["id"])

        # 1) 旧 revision -> 409 REVISION_CONFLICT
        suggestion1 = suggestions["R0001"]
        error = self.api(
            "POST", f"/api/suggestions/{suggestion1['suggestionId']}/review",
            {
                "projectId": current["id"],
                "revision": current["revision"] - 1,
                "action": "accept",
                "reviewer": "研究员甲",
                "comment": "旧版本复核",
            },
            status=409,
        )
        self.assert_error(error, "REVISION_CONFLICT")
        self.assertEqual(self.get_project(project["id"]), current)

        # 2) 人工修改摘要后旧建议失效 -> 409 INPUT_CHANGED
        suggestion2 = suggestions["R0002"]
        editable = copy.deepcopy(current)
        target_row = next(row for row in editable["screening"] if row["reportId"] == "R0002")
        target_row["abstractText"] += "（人工补充，仅用于冲突验证）"
        saved = self.api("PUT", f"/api/projects/{editable['id']}", editable, status=200)
        self.assertEqual(saved["revision"], current["revision"] + 1)
        error = self.api(
            "POST", f"/api/suggestions/{suggestion2['suggestionId']}/review",
            {
                "projectId": saved["id"],
                "revision": saved["revision"],
                "action": "accept",
                "reviewer": "研究员甲",
                "comment": "改摘要后复核",
            },
            status=409,
        )
        self.assert_error(error, "INPUT_CHANGED")
        after_changed = self.get_project(saved["id"])
        self.assertEqual(
            next(row for row in after_changed["screening"] if row["reportId"] == "R0002")["abstractDecision"],
            "",
        )
        detail_after_changed = self.task_detail(task["taskId"])
        self.assertEqual(
            next(i for i in detail_after_changed["items"] if i["reportId"] == "R0002")["suggestion"]["reviewStatus"],
            "pending",
        )

        # 3) 重复复核 -> 409 ALREADY_REVIEWED
        suggestion3 = suggestions["R0003"]
        today = self.get_project(saved["id"])
        accepted = self.review(suggestion3, today, "accept", reviewer="研究员甲", comment="首次复核")
        self.assertEqual(accepted["reviewStatus"], "accepted")
        self.assertEqual(accepted["revision"], today["revision"] + 1)
        reviewed_project = self.get_project(saved["id"])
        error = self.api(
            "POST", f"/api/suggestions/{suggestion3['suggestionId']}/review",
            {
                "projectId": reviewed_project["id"],
                "revision": reviewed_project["revision"],
                "action": "modify",
                "decision": "待定",
                "reviewer": "研究员乙",
                "comment": "重复复核",
            },
            status=409,
        )
        self.assert_error(error, "ALREADY_REVIEWED")
        self.assertEqual(self.get_project(saved["id"]), reviewed_project)
        stored_item = next(
            i for i in self.task_detail(task["taskId"])["items"] if i["reportId"] == "R0003"
        )
        self.assertEqual(stored_item["suggestion"]["reviewStatus"], "accepted")
        self.assertEqual(stored_item["suggestion"]["review"]["reviewer"], "研究员甲")

        # 4) 跨项目复核 -> 409 PROJECT_MISMATCH
        other = self.import_rows(
            load_json(EDGE_PATH)["otherProject"],
            title="另一合成项目",
            plan=load_json(BACKUP_PATH)["project"]["plan"],
        )
        other_current = self.get_project(other["id"])
        suggestion4 = suggestions["R0004"]
        error = self.api(
            "POST", f"/api/suggestions/{suggestion4['suggestionId']}/review",
            {
                "projectId": other_current["id"],
                "revision": other_current["revision"],
                "action": "accept",
                "reviewer": "研究员甲",
                "comment": "跨项目复核",
            },
            status=409,
        )
        self.assert_error(error, "PROJECT_MISMATCH")
        self.assertEqual(self.get_project(other_current["id"]), other_current)
        self.assertEqual(self.get_project(saved["id"]), reviewed_project)

        # 5) 记录已有结论 -> 409 ALREADY_DECIDED
        suggestion5 = suggestions["R0005"]
        before_decided = self.get_project(saved["id"])
        decided_payload = copy.deepcopy(before_decided)
        row5 = next(row for row in decided_payload["screening"] if row["reportId"] == "R0005")
        row5["abstractDecision"] = "排除"
        saved_decided = self.api(
            "PUT", f"/api/projects/{decided_payload['id']}", decided_payload, status=200,
        )
        error = self.api(
            "POST", f"/api/suggestions/{suggestion5['suggestionId']}/review",
            {
                "projectId": saved_decided["id"],
                "revision": saved_decided["revision"],
                "action": "accept",
                "reviewer": "研究员甲",
                "comment": "已有决定",
            },
            status=409,
        )
        self.assert_error(error, "ALREADY_DECIDED")
        self.assertEqual(
            self.get_project(saved_decided["id"]),
            saved_decided,
        )

        # 6) 参数校验：accept 决定与建议不一致、modify 缺决定 -> 400
        latest = self.get_project(saved["id"])
        mismatch_decision = "排除" if suggestion4["decision"] != "排除" else "纳入"
        error = self.api(
            "POST", f"/api/suggestions/{suggestion4['suggestionId']}/review",
            {
                "projectId": latest["id"],
                "revision": latest["revision"],
                "action": "accept",
                "decision": mismatch_decision,
                "reviewer": "研究员甲",
                "comment": "采纳决定不一致",
            },
            status=400,
        )
        self.assert_error(error, "INVALID_REQUEST")
        error = self.api(
            "POST", f"/api/suggestions/{suggestion4['suggestionId']}/review",
            {
                "projectId": latest["id"],
                "revision": latest["revision"],
                "action": "modify",
                "reviewer": "研究员甲",
                "comment": "缺少人工决定",
            },
            status=400,
        )
        self.assert_error(error, "INVALID_REQUEST")
        detail_final = self.task_detail(task["taskId"])
        item4 = next(i for i in detail_final["items"] if i["reportId"] == "R0004")
        self.assertEqual(item4["suggestion"]["reviewStatus"], "pending")
        self.assertEqual(self.get_project(saved["id"]), latest)


class BoundaryProjectTests(ServerCase):
    def test_empty_all_missing_all_decided_and_only_fulltext_batches(self):
        edge = load_json(EDGE_PATH)

        # 0 条
        empty_project = self.import_rows(edge["empty"], title="空项目", plan={})
        empty_task = self.create_screen_task(empty_project, "req-edge-empty", status=201)
        self.assertEqual(empty_task["status"], "completed")
        self.assertEqual(
            empty_task["counts"],
            {
                "total": 0, "screen": 0, "queued": 0, "running": 0, "suggested": 0,
                "needsAbstract": 0, "fulltextReview": 0, "failed": 0, "skipped": 0,
            },
        )
        self.assertEqual(empty_task["items"], [])
        empty_detail = self.task_detail(empty_task["taskId"])
        self.assertEqual(empty_detail["status"], "completed")
        self.assertEqual(empty_detail["items"], [])

        # 全缺摘要（含空串与纯空白）
        missing_project = self.import_rows(edge["allMissing"], title="全缺摘要项目", plan={})
        missing_task = self.create_screen_task(missing_project, "req-edge-missing", status=201)
        self.assertEqual(missing_task["status"], "completed")
        self.assertEqual(
            missing_task["counts"],
            {
                "total": 2, "screen": 0, "queued": 0, "running": 0, "suggested": 0,
                "needsAbstract": 2, "fulltextReview": 0, "failed": 0, "skipped": 0,
            },
        )
        for item in missing_task["items"]:
            self.assertEqual(item["route"], "needs_abstract")
            self.assertEqual(item["status"], "needs_abstract")
            result = self.api(
                "POST", f"/api/tasks/{missing_task['taskId']}/items/{item['itemId']}/process",
                {}, status=200,
            )
            self.assertEqual(result["status"], "needs_abstract")
            self.assertIsNone(result["suggestionId"])
            self.assertIsNone(result["errorCode"])
            self.assertIsNone(result["error"])
        missing_detail = self.task_detail(missing_task["taskId"])
        self.assertEqual(missing_detail["status"], "completed")
        self.assertTrue(all(item["suggestion"] is None for item in missing_detail["items"]))
        self.assertEqual(missing_detail["counts"], {**missing_task["counts"], "cacheHits": 0, "modelCalls": 0, "cancelled": 0})

        # 全已决
        decided_project = self.import_rows(edge["allDecided"], title="全已决项目", plan={})
        decided_task = self.create_screen_task(decided_project, "req-edge-decided", status=201)
        self.assertEqual(decided_task["status"], "completed")
        self.assertEqual(
            decided_task["counts"],
            {
                "total": 0, "screen": 0, "queued": 0, "running": 0, "suggested": 0,
                "needsAbstract": 0, "fulltextReview": 0, "failed": 0, "skipped": 3,
            },
        )
        self.assertEqual(decided_task["items"], [])
        self.assertEqual(self.task_detail(decided_task["taskId"])["items"], [])

        # 仅全文复筛（摘要已纳入但缺摘要，不倒退重筛）
        fulltext_project = self.import_rows(edge["onlyFulltext"], title="仅全文复筛项目", plan={})
        fulltext_task = self.create_screen_task(fulltext_project, "req-edge-fulltext", status=201)
        self.assertEqual(fulltext_task["status"], "completed")
        self.assertEqual(
            fulltext_task["counts"],
            {
                "total": 1, "screen": 0, "queued": 0, "running": 0, "suggested": 0,
                "needsAbstract": 0, "fulltextReview": 1, "failed": 0, "skipped": 0,
            },
        )
        self.assertEqual(len(fulltext_task["items"]), 1)
        item = fulltext_task["items"][0]
        self.assertEqual(item["route"], "fulltext_review")
        self.assertEqual(item["status"], "fulltext_review")
        result = self.api(
            "POST", f"/api/tasks/{fulltext_task['taskId']}/items/{item['itemId']}/process",
            {}, status=200,
        )
        self.assertEqual(result["status"], "fulltext_review")
        self.assertIsNone(result["suggestionId"])
        self.assertIsNone(result["errorCode"])
        detail = self.task_detail(fulltext_task["taskId"])
        self.assertIsNone(detail["items"][0]["suggestion"])
        self.assertEqual(detail["status"], "completed")

    def test_cross_project_same_report_id_is_isolated(self):
        edge = load_json(EDGE_PATH)
        backup = load_json(BACKUP_PATH)
        project_a = self.api(
            "POST", "/api/projects", {**backup["project"], "runs": []}, status=201,
        )
        project_b = self.import_rows(
            edge["otherProject"],
            title="另一合成项目",
            plan=backup["project"]["plan"],
        )
        task_a = self.create_screen_task(project_a, "req-cross-a", status=201)
        task_b = self.create_screen_task(project_b, "req-cross-b", status=201)

        detail_a = self.task_detail(task_a["taskId"])
        detail_b = self.task_detail(task_b["taskId"])
        row_a = next(row for row in backup["project"]["screening"] if row["id"] == "lumen-01")
        row_b = edge["otherProject"][0]
        item_a = next(item for item in detail_a["items"] if item["reportId"] == "R0001")
        item_b = next(item for item in detail_b["items"] if item["reportId"] == "R0001")
        self.assertEqual(item_a["recordId"], "lumen-01")
        self.assertEqual(item_b["recordId"], "lumen-01")
        self.assertEqual(item_a["title"], row_a["title"])
        self.assertEqual(item_b["title"], row_b["title"])
        self.assertNotEqual(item_a["title"], item_b["title"])
        self.assertEqual(item_a["abstractText"], row_a["abstractText"])
        self.assertEqual(item_b["abstractText"], row_b["abstractText"])
        self.assertEqual(len(detail_a["items"]), 8)
        self.assertEqual(len(detail_b["items"]), 1)

        results_a = self.process_items(task_a)
        results_b = self.process_items(task_b)
        self.assertEqual(results_a["R0001"][1]["status"], "suggested")
        result_b = results_b["R0001"][1]
        self.assertEqual(result_b["status"], "suggested")

        detail_a_after = self.task_detail(task_a["taskId"])
        detail_b_after = self.task_detail(task_b["taskId"])
        suggestion_a = next(
            item for item in detail_a_after["items"] if item["reportId"] == "R0001"
        )["suggestion"]
        stored_item_b = next(
            item for item in detail_b_after["items"] if item["reportId"] == "R0001"
        )
        suggestion_b = stored_item_b["suggestion"]
        self.assertEqual(suggestion_b["suggestionId"], result_b["suggestionId"])
        self.assertEqual(suggestion_a["recordId"], "lumen-01")
        self.assertEqual(suggestion_b["recordId"], "lumen-01")
        self.assertEqual(suggestion_b["reportId"], "R0001")
        if suggestion_a["quote"]:
            self.assertTrue(normalized_contains(suggestion_a["quote"], row_a["abstractText"]))
        if suggestion_b["quote"]:
            self.assertTrue(normalized_contains(suggestion_b["quote"], row_b["abstractText"]))

        list_a = self.api("GET", f"/api/tasks?projectId={project_a['id']}", status=200)
        list_b = self.api("GET", f"/api/tasks?projectId={project_b['id']}", status=200)
        self.assertEqual([task["taskId"] for task in list_a["tasks"]], [task_a["taskId"]])
        self.assertEqual([task["taskId"] for task in list_b["tasks"]], [task_b["taskId"]])

        project_a_before = self.get_project(project_a["id"])
        error = self.api(
            "POST", f"/api/suggestions/{suggestion_b['suggestionId']}/review",
            {
                "projectId": project_a_before["id"],
                "revision": project_a_before["revision"],
                "action": "accept",
                "reviewer": "研究员甲",
                "comment": "跨项目尝试",
            },
            status=409,
        )
        self.assert_error(error, "PROJECT_MISMATCH")
        self.assertEqual(self.get_project(project_a["id"]), project_a_before)

        project_b_before = self.get_project(project_b["id"])
        response = self.review(
            suggestion_b, project_b_before, "accept",
            reviewer="研究员甲", comment="仅修改 B 项目",
        )
        self.assertEqual(response["abstractDecision"], suggestion_b["decision"])
        project_b_after = self.get_project(project_b["id"])
        row_b_after = next(row for row in project_b_after["screening"] if row["id"] == "lumen-01")
        self.assertEqual(row_b_after["abstractDecision"], suggestion_b["decision"])
        self.assertEqual(self.get_project(project_a["id"]), project_a_before)


class FaultRecoveryTests(HttpCase):
    def test_timeout_invalid_quote_partial_restart_and_retry_to_completed(self):
        backup = load_json(BACKUP_PATH)
        rows = [
            copy.deepcopy(row)
            for row in backup["project"]["screening"]
            if row["reportId"] in {"R0001", "R0002", "R0003"}
        ]
        rows.sort(key=lambda row: row["reportId"])
        timeout_title, invalid_title, normal_title = (row["title"] for row in rows[:3])
        state = {"heal": False, "calls": []}

        def fault_screener(*, plan, record, mode):
            state["calls"].append(record["title"])
            if not state["heal"]:
                if record["title"] == timeout_title:
                    raise TimeoutError("模拟模型超时")
                if record["title"] == invalid_title:
                    return {
                        "decision": "纳入",
                        "reason": "【模拟】引文无法定位",
                        "quote": "这段文字不在原摘要中",
                        "missingInfo": [],
                        "model": "mock-deterministic-v1",
                        "promptVersion": "screening_v1",
                    }
            return real_screen_one(plan=plan, record=record, mode=mode)

        server = self.start_server(screener=fault_screener)
        self.port = server.port
        project = self.import_rows(
            rows, title="故障恢复合成项目", plan=backup["project"]["plan"],
        )
        baseline = copy.deepcopy(project)
        task = self.create_screen_task(project, "req-fault-0001", status=201)
        self.assertEqual(len(task["items"]), 3)
        results = self.process_items(task)

        timeout_result = results["R0001"][1]
        self.assertEqual(timeout_result["status"], "failed")
        self.assertEqual(timeout_result["errorCode"], "LLM_TIMEOUT")
        self.assertIsNone(timeout_result["suggestionId"])
        self.assertTrue(timeout_result["error"])
        invalid_result = results["R0002"][1]
        self.assertEqual(invalid_result["status"], "failed")
        self.assertEqual(invalid_result["errorCode"], "INVALID_QUOTE")
        self.assertIsNone(invalid_result["suggestionId"])
        self.assertTrue(invalid_result["error"])
        normal_result = results["R0003"][1]
        self.assertEqual(normal_result["status"], "suggested")
        self.assertRegex(normal_result["suggestionId"], ID_PATTERN)
        self.assertIsNone(normal_result["errorCode"])
        self.assertIsNone(normal_result["error"])
        normal_suggestion_id = normal_result["suggestionId"]

        partial = self.task_detail(task["taskId"])
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(
            partial["counts"],
            {
                "total": 3, "screen": 3, "queued": 0, "running": 0, "suggested": 1,
                "needsAbstract": 0, "fulltextReview": 0, "failed": 2, "skipped": 0,
                "cacheHits": 0, "modelCalls": 3, "cancelled": 0,
            },
        )
        items = {item["reportId"]: item for item in partial["items"]}
        self.assertEqual(items["R0001"]["errorCode"], "LLM_TIMEOUT")
        self.assertTrue(items["R0001"]["error"])
        self.assertIsNone(items["R0001"]["suggestion"])
        self.assertEqual(items["R0002"]["errorCode"], "INVALID_QUOTE")
        self.assertTrue(items["R0002"]["error"])
        self.assertIsNone(items["R0002"]["suggestion"])
        self.assertEqual(items["R0003"]["suggestionId"], normal_suggestion_id)
        self.assertEqual(items["R0003"]["suggestion"]["reviewStatus"], "pending")
        self.assertEqual(self.get_project(project["id"]), baseline)

        # 模拟服务重启：同一数据目录重新启动，已完成建议不丢失。
        server.stop()
        state["heal"] = True
        restarted = self.start_server(screener=fault_screener)
        self.port = restarted.port
        persisted = self.task_detail(task["taskId"])
        self.assertEqual(persisted["status"], "partial")
        self.assertEqual(persisted["counts"], partial["counts"])
        persisted_items = {item["reportId"]: item for item in persisted["items"]}
        self.assertEqual(persisted_items["R0003"]["suggestionId"], normal_suggestion_id)
        self.assertEqual(persisted_items["R0001"]["errorCode"], "LLM_TIMEOUT")
        self.assertEqual(persisted_items["R0002"]["errorCode"], "INVALID_QUOTE")

        # 重试失败项并恢复为 completed。
        for report_id in ("R0001", "R0002"):
            item = persisted_items[report_id]
            retried = self.api(
                "POST", f"/api/tasks/{task['taskId']}/items/{item['itemId']}/process",
                {}, status=200,
            )
            self.assertEqual(retried["status"], "suggested")
            self.assertRegex(retried["suggestionId"], ID_PATTERN)
            self.assertIsNone(retried["errorCode"])
            self.assertIsNone(retried["error"])

        calls_before = list(state["calls"])
        reprocessed = self.api(
            "POST",
            f"/api/tasks/{task['taskId']}/items/{persisted_items['R0003']['itemId']}/process",
            {}, status=200,
        )
        self.assertEqual(reprocessed["status"], "suggested")
        self.assertEqual(reprocessed["suggestionId"], normal_suggestion_id)
        self.assertEqual(state["calls"], calls_before, "已成功条目不得重复调用模型。")

        completed = self.task_detail(task["taskId"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(
            completed["counts"],
            {
                "total": 3, "screen": 3, "queued": 0, "running": 0, "suggested": 3,
                "needsAbstract": 0, "fulltextReview": 0, "failed": 0, "skipped": 0,
                "cacheHits": 0, "modelCalls": 3, "cancelled": 0,
            },
        )
        for item in completed["items"]:
            self.assertEqual(item["status"], "suggested")
            self.assertIsNone(item["errorCode"])
            self.assertIsNone(item["error"])
            self.assertIsNotNone(item["suggestion"])
            self.assertEqual(item["suggestion"]["reviewStatus"], "pending")
            if item["reportId"] == "R0003":
                self.assertEqual(item["suggestionId"], normal_suggestion_id)
                self.assertEqual(item["attemptCount"], 1)
            else:
                self.assertNotEqual(item["suggestionId"], normal_suggestion_id)
                self.assertEqual(item["attemptCount"], 2)
                self.assertTrue(normalized_contains(
                    item["suggestion"]["quote"], item["abstractText"],
                ) or item["suggestion"]["decision"] == "待定")
        self.assertEqual(self.get_project(project["id"]), baseline)
        task_list = self.api("GET", f"/api/tasks?projectId={project['id']}", status=200)
        self.assertEqual(len(task_list["tasks"]), 1)
        self.assertEqual(task_list["tasks"][0]["status"], "completed")


class LegacyRegressionTests(ServerCase):
    def test_backup_restore_manual_save_and_meta_check(self):
        backup = load_json(BACKUP_PATH)
        payload = {**backup["project"], "runs": []}
        project = self.api("POST", "/api/projects", payload, status=201)
        self.assertRegex(project["id"], ID_PATTERN)
        self.assertEqual(project["revision"], 1)
        for key in ("title", "plan", "demo", "evidence", "searches",
                    "screening", "extractions", "bias", "meta"):
            self.assertEqual(project[key], backup["project"][key])

        # 导出形态再次恢复为新项目，内容一致。
        exported_project = {
            key: value for key, value in project.items()
            if key not in ("id", "updated", "revision")
        }
        exported = {"format": "research-workbench", "version": 1, "project": exported_project}
        restored = self.api(
            "POST", "/api/projects", {**exported["project"], "runs": []}, status=201,
        )
        self.assertNotEqual(restored["id"], project["id"])
        for key in ("title", "plan", "demo", "evidence", "searches",
                    "screening", "extractions", "bias", "meta"):
            self.assertEqual(restored[key], project[key])

        # 手动保存 + 旧版本 409。
        editable = copy.deepcopy(project)
        editable["plan"]["reviewers"] = "合成评审说明：人工修订"
        editable["screening"][0]["notes"] = "人工保存备注"
        updated = self.api(
            "PUT", f"/api/projects/{project['id']}", editable, status=200,
        )
        self.assertEqual(updated["revision"], project["revision"] + 1)
        self.assertEqual(updated["plan"]["reviewers"], "合成评审说明：人工修订")
        self.assertEqual(updated["screening"][0]["notes"], "人工保存备注")
        for old_row, new_row in zip(project["screening"], updated["screening"]):
            if old_row["id"] == project["screening"][0]["id"]:
                self.assertEqual(new_row, {**old_row, "notes": "人工保存备注"})
            else:
                self.assertEqual(new_row, old_row)
        stale = copy.deepcopy(editable)
        stale["revision"] = project["revision"]
        error = self.api("PUT", f"/api/projects/{project['id']}", stale, status=409)
        self.assert_error(error, "REVISION_CONFLICT")
        self.assertEqual(self.get_project(project["id"]), updated)

        # meta.py 只检查输入，不需要 R。
        check = subprocess.run(
            [
                sys.executable, str(ROOT / "meta.py"), str(META_CSV),
                "--analysis", "demo-md", "--check",
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(check.returncode, 0, (check.stdout, check.stderr))
        self.assertIn("输入检查通过", check.stdout)
        self.assertIn("3 项研究", check.stdout)
        self.assertIn("MD", check.stdout)

        # HTTP 旧接口 /api/meta/check 仍可用。
        with META_CSV.open(encoding="utf-8-sig", newline="") as handle:
            meta_rows = [
                {"id": f"meta-{index}", **row}
                for index, row in enumerate(csv.DictReader(handle))
            ]
        meta_project = self.api(
            "POST", "/api/projects",
            {"title": "Meta 回归合成项目", "plan": {}, "meta": meta_rows, "runs": []},
            status=201,
        )
        meta_current = self.get_project(meta_project["id"])
        result = self.api(
            "POST", "/api/meta/check",
            {
                "projectId": meta_project["id"],
                "revision": meta_current["revision"],
                "analysisId": "demo-md",
            },
            status=200,
        )
        self.assertEqual(result, {"count": 3, "measure": "MD"})

    def test_meta_ee_z_run_in_temp_output_directory(self):
        rscript = None
        if BUNDLED_RSCRIPT.is_file() and os.access(BUNDLED_RSCRIPT, os.X_OK):
            rscript = BUNDLED_RSCRIPT
        else:
            found = shutil.which("Rscript")
            if found:
                rscript = Path(found)
        if rscript is None:
            self.skipTest("未找到 Rscript，EE+z 复跑待主控集成复跑。")
        with tempfile.TemporaryDirectory(prefix="rf-meta-out-") as output_dir:
            env = os.environ.copy()
            env["PATH"] = f"{rscript.parent}{os.pathsep}{env.get('PATH', '')}"
            completed = subprocess.run(
                [
                    sys.executable, str(ROOT / "meta.py"), str(META_CSV),
                    "--analysis", "demo-md", "--method", "EE", "--inference", "z",
                    "--out", output_dir,
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(
                completed.returncode, 0,
                f"stdout={completed.stdout}\nstderr={completed.stderr}",
            )
            summaries = list(Path(output_dir).rglob("effect_summary.csv"))
            self.assertEqual(len(summaries), 1)
            with summaries[0].open(encoding="utf-8", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertEqual(row["analysis_id"], "demo-md")
            self.assertEqual(row["measure"], "MD")
            self.assertEqual(row["method"], "EE")
            self.assertEqual(row["inference"], "z")
            self.assertEqual(row["studies"], "3")
            self.assertAlmostEqual(float(row["estimate"]), 0.2, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
