"""Static validation and topology simulation tests for workflows/01-screening.json."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = ROOT / "workflows" / "01-screening.json"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HEX32_RE = re.compile(r"\b[0-9a-f]{32}\b")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    return {node["name"]: node for node in workflow["nodes"]}


def is_functional_node(node: dict) -> bool:
    return node.get("type") != "n8n-nodes-base.stickyNote"


def get_assignment_map(set_node: dict) -> dict[str, str]:
    assignments = set_node["parameters"]["assignments"]["assignments"]
    return {item["name"]: item["value"] for item in assignments}


def _eval_has_pending_screen(task_json: dict) -> bool:
    """Mirror the IF condition in 「检查是否有待处理项」."""
    items = task_json.get("items")
    return isinstance(items, list) and any(
        isinstance(item, dict)
        and item.get("route") == "screen"
        and item.get("status") != "suggested"
        for item in items
    )


def _eval_split_items(task_json: dict, base_url: str) -> list[dict]:
    """Mirror the Code node in 「拆分任务条目」."""
    task_id = task_json["taskId"]
    items = task_json.get("items") if isinstance(task_json.get("items"), list) else []
    return [
        {
            "baseUrl": base_url,
            "taskId": task_id,
            "itemId": item["itemId"],
            "recordId": item["recordId"],
            "reportId": item["reportId"],
            "route": item["route"],
            "status": item["status"],
        }
        for item in items
    ]


def _eval_filter_screen_items(items: list[dict]) -> list[dict]:
    """Mirror the Filter node in 「仅保留需模型初筛项」."""
    return [
        item
        for item in items
        if item.get("route") == "screen" and item.get("status") != "suggested"
    ]


def _render_url(expr: str, ctx: dict) -> str:
    """Minimal renderer for the workflow's n8n URL expressions."""
    base_url = ctx["baseUrl"].rstrip("/")
    if "/api/workflows/screen" in expr:
        return f"{base_url}/api/workflows/screen"
    if "/items/" in expr and "/process" in expr:
        return f"{base_url}/api/tasks/{ctx['taskId']}/items/{ctx['itemId']}/process"
    if "/api/tasks/" in expr:
        return f"{base_url}/api/tasks/{ctx['taskId']}"
    raise AssertionError(f"Unexpected URL expression: {expr}")


def simulate_workflow(
    workflow: dict,
    *,
    create_response: dict,
    process_handler=None,
) -> list[tuple[str, str]]:
    """
    Simulate executing the workflow strictly following workflow['connections'].

    Returns ordered list of HTTP calls: (method, url).
    """
    nodes = node_map(workflow)
    conns = workflow["connections"]
    calls: list[tuple[str, str]] = []

    if process_handler is None:
        def process_handler(item: dict) -> dict:
            return {"itemId": item["itemId"], "status": "suggested", "suggestionId": f"sug-{item['itemId']}"}

    def next_targets(name: str, output_index: int = 0) -> list[str]:
        outputs = conns.get(name, {}).get("main", [])
        if output_index >= len(outputs):
            return []
        return [edge["node"] for edge in outputs[output_index]]

    # Runtime state mirroring n8n execution context
    params: dict[str, str] = {}
    task_json: dict = {}
    batch_queue: list[dict] = []
    done_buffer: list[dict] = []
    loop_initialized = False

    def run_node(name: str, items: list[dict]) -> None:
        nonlocal params, task_json, batch_queue, done_buffer, loop_initialized
        node = nodes[name]
        ntype = node["type"]

        if ntype == "n8n-nodes-base.manualTrigger":
            for target in next_targets(name, 0):
                run_node(target, [{}])

        elif ntype == "n8n-nodes-base.set":
            raw = get_assignment_map(node)
            params = {
                "baseUrl": raw["baseUrl"],
                "projectId": raw["projectId"],
                "requestId": "req-20261223-120000-001",
                "mode": raw["mode"],
            }
            for target in next_targets(name, 0):
                run_node(target, [params])

        elif ntype == "n8n-nodes-base.httpRequest":
            method = node["parameters"].get("method", "GET")
            url_expr = node["parameters"]["url"]
            execute_once = bool(node.get("executeOnce", False))
            on_error = node.get("onError", "stopWorkflow")

            if name == "创建初筛任务":
                url = _render_url(url_expr, params)
                calls.append((method, url))
                task_json = create_response
                for target in next_targets(name, 0):
                    run_node(target, [task_json])

            elif name == "调用单篇初筛":
                outputs: list[dict] = []
                for item in items:
                    url = _render_url(url_expr, item)
                    calls.append((method, url))
                    try:
                        outputs.append(process_handler(item))
                    except Exception as exc:  # noqa: BLE001 - simulating n8n error catch
                        if on_error == "continueRegularOutput":
                            outputs.append({"error": str(exc), "itemId": item["itemId"]})
                        else:
                            raise
                for target in next_targets(name, 0):
                    run_node(target, outputs)

            elif name == "汇总查询任务":
                invoke_items = items[:1] if execute_once and items else items
                for _ in invoke_items:
                    url = _render_url(url_expr, {"baseUrl": params["baseUrl"], "taskId": task_json["taskId"]})
                    calls.append((method, url))

            else:
                raise AssertionError(f"Unhandled HTTP node: {name}")

        elif ntype == "n8n-nodes-base.if":
            assert len(items) == 1
            branch = 0 if _eval_has_pending_screen(items[0]) else 1
            for target in next_targets(name, branch):
                run_node(target, items)

        elif ntype == "n8n-nodes-base.code":
            split = _eval_split_items(items[0], params["baseUrl"])
            for target in next_targets(name, 0):
                run_node(target, split)

        elif ntype == "n8n-nodes-base.filter":
            filtered = _eval_filter_screen_items(items)
            if filtered:
                for target in next_targets(name, 0):
                    run_node(target, filtered)

        elif ntype == "n8n-nodes-base.splitInBatches":
            batch_size = node["parameters"].get("batchSize", 1)
            assert batch_size == 1, "Expected batchSize=1"
            if not loop_initialized:
                batch_queue = list(items)
                done_buffer = []
                loop_initialized = True
            else:
                done_buffer.extend(items)

            if batch_queue:
                next_batch = batch_queue[:batch_size]
                batch_queue = batch_queue[batch_size:]
                # SplitInBatches v3: main[1] is 'loop'
                for target in next_targets(name, 1):
                    run_node(target, next_batch)
            else:
                # SplitInBatches v3: main[0] is 'done'
                loop_initialized = False
                for target in next_targets(name, 0):
                    run_node(target, list(done_buffer))
        else:
            raise AssertionError(f"Unhandled node type: {ntype}")

    run_node("手动触发", [])
    return calls


class TestScreeningWorkflowStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        cls.workflow = load_workflow()
        cls.nodes = node_map(cls.workflow)

    def test_valid_json_and_top_level_structure(self) -> None:
        for key in ("name", "nodes", "connections", "pinData", "active", "settings"):
            self.assertIn(key, self.workflow)
        self.assertIs(self.workflow["active"], False)
        self.assertEqual(self.workflow["pinData"], {})
        self.assertIsInstance(self.workflow["nodes"], list)
        self.assertGreaterEqual(len([n for n in self.workflow["nodes"] if is_functional_node(n)]), 9)

    def test_security_red_lines_and_no_forbidden_apis(self) -> None:
        lower = self.raw_text.lower()
        for forbidden in (
            "/review",
            "put /api/projects",
            "sqlite",
            "research_llm_api_key",
            "bearer ",
            "/users/",
            "/home/",
            "c:\\users\\",
            "sk-",
        ):
            self.assertNotIn(forbidden, lower, f"Forbidden text found: {forbidden}")

        # Ensure no real 32-char lowercase hex IDs (like leaked projectIds) exist anywhere
        self.assertEqual(HEX32_RE.findall(self.raw_text), [])

        for node in self.workflow["nodes"]:
            if node.get("type") == "n8n-nodes-base.httpRequest":
                method = node["parameters"].get("method", "GET").upper()
                url = node["parameters"].get("url", "")
                self.assertIn(method, {"GET", "POST"})
                self.assertNotIn("/api/projects", url)
                self.assertNotIn("/review", url)

    def test_node_names_unique_chinese_notes_and_positions(self) -> None:
        names = [n["name"] for n in self.workflow["nodes"]]
        self.assertEqual(len(names), len(set(names)), "Node names must be unique")

        func_nodes = [n for n in self.workflow["nodes"] if is_functional_node(n)]
        positions = set()
        for node in func_nodes:
            self.assertRegex(node["name"], CJK_RE, f"Node name should be Chinese: {node['name']}")
            notes = node.get("notes", "")
            self.assertTrue(notes and CJK_RE.search(notes), f"Node missing Chinese notes: {node['name']}")
            pos = tuple(node["position"])
            self.assertEqual(len(pos), 2)
            self.assertNotIn(pos, positions, f"Overlapping position at {pos}")
            positions.add(pos)

        # Verify left-to-right ordering along the main pipeline
        ordered_chain = [
            "手动触发",
            "设置运行参数",
            "创建初筛任务",
            "检查是否有待处理项",
            "拆分任务条目",
            "仅保留需模型初筛项",
            "逐篇循环",
            "汇总查询任务",
        ]
        xs = [self.nodes[name]["position"][0] for name in ordered_chain]
        self.assertEqual(xs, sorted(xs), f"Pipeline x positions must be non-decreasing: {xs}")
        self.assertEqual(len(xs), len(set(xs)), f"Pipeline x positions must be strictly increasing: {xs}")

    def test_default_parameters_and_contract_paths(self) -> None:
        params = get_assignment_map(self.nodes["设置运行参数"])
        self.assertEqual(params["baseUrl"], "http://127.0.0.1:8765")
        self.assertEqual(params["projectId"], "REPLACE_WITH_PROJECT_ID")
        self.assertEqual(params["mode"], "mock")
        self.assertIn("$now.toFormat", params["requestId"])
        # Sample rendered value matches contract regex
        self.assertRegex("req-20261223-135500-123", REQUEST_ID_RE)

        create_node = self.nodes["创建初筛任务"]
        self.assertEqual(create_node["parameters"]["method"], "POST")
        self.assertIn("/api/workflows/screen", create_node["parameters"]["url"])
        self.assertIn("projectId", create_node["parameters"]["jsonBody"])
        self.assertIn("requestId", create_node["parameters"]["jsonBody"])
        self.assertIn("mode", create_node["parameters"]["jsonBody"])

        process_node = self.nodes["调用单篇初筛"]
        self.assertEqual(process_node["parameters"]["method"], "POST")
        process_url = process_node["parameters"]["url"]
        self.assertIn("/api/tasks/", process_url)
        self.assertIn("/items/", process_url)
        self.assertIn("/process", process_url)
        self.assertEqual(process_node["parameters"]["jsonBody"], "{}")

        summary_node = self.nodes["汇总查询任务"]
        self.assertEqual(summary_node["parameters"]["method"], "GET")
        summary_url = summary_node["parameters"]["url"]
        self.assertIn("/api/tasks/", summary_url)
        self.assertIn("设置运行参数", summary_url)
        self.assertIn("创建初筛任务", summary_url)
        self.assertIs(summary_node.get("executeOnce"), True)

    def test_split_in_batches_v3_and_error_handling_wiring(self) -> None:
        loop_node = self.nodes["逐篇循环"]
        self.assertEqual(loop_node["type"], "n8n-nodes-base.splitInBatches")
        self.assertEqual(loop_node["typeVersion"], 3)
        self.assertEqual(loop_node["parameters"]["batchSize"], 1)
        self.assertFalse(loop_node["parameters"].get("options", {}).get("reset", False))

        conns = self.workflow["connections"]

        # SplitInBatches v3: main[0] = done -> 汇总查询任务, main[1] = loop -> 调用单篇初筛
        loop_main = conns["逐篇循环"]["main"]
        self.assertEqual(len(loop_main), 2)
        self.assertEqual([e["node"] for e in loop_main[0]], ["汇总查询任务"])
        self.assertEqual([e["node"] for e in loop_main[1]], ["调用单篇初筛"])

        # Loop body returns strictly back to 逐篇循环
        process_main = conns["调用单篇初筛"]["main"]
        self.assertEqual(len(process_main), 1)
        self.assertEqual([e["node"] for e in process_main[0]], ["逐篇循环"])

        # IF node: True -> 拆分任务条目, False -> 汇总查询任务
        if_main = conns["检查是否有待处理项"]["main"]
        self.assertEqual(len(if_main), 2)
        self.assertEqual([e["node"] for e in if_main[0]], ["拆分任务条目"])
        self.assertEqual([e["node"] for e in if_main[1]], ["汇总查询任务"])

        # Fault tolerance on single-item call
        process_node = self.nodes["调用单篇初筛"]
        self.assertEqual(process_node.get("onError"), "continueRegularOutput")
        self.assertIs(process_node.get("retryOnFail"), False)
        self.assertIsNone(process_node.get("maxTries"))

        # Every connection references an existing node
        for src, spec in conns.items():
            self.assertIn(src, self.nodes)
            for branch in spec.get("main", []):
                for edge in branch:
                    self.assertIn(edge["node"], self.nodes)

    def test_condition_and_filter_definitions(self) -> None:
        if_node = self.nodes["检查是否有待处理项"]
        if_cond = if_node["parameters"]["conditions"]["conditions"][0]
        self.assertIn("route === 'screen'", if_cond["leftValue"])
        self.assertIn("status !== 'suggested'", if_cond["leftValue"])

        filter_node = self.nodes["仅保留需模型初筛项"]
        self.assertEqual(filter_node["parameters"]["conditions"]["combinator"], "and")
        rules = filter_node["parameters"]["conditions"]["conditions"]
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[0]["rightValue"], "screen")
        self.assertEqual(rules[0]["operator"]["operation"], "equals")
        self.assertEqual(rules[1]["rightValue"], "suggested")
        self.assertEqual(rules[1]["operator"]["operation"], "notEquals")


class TestScreeningWorkflowSimulation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = load_workflow()

    def test_mixed_batch_skips_non_screen_and_summarizes_once(self) -> None:
        create_response = {
            "taskId": "task-mixed",
            "status": "queued",
            "counts": {
                "total": 4,
                "screen": 2,
                "queued": 2,
                "needsAbstract": 1,
                "fulltextReview": 1,
                "suggested": 0,
                "failed": 0,
                "skipped": 2,
            },
            "items": [
                {"itemId": "i1", "recordId": "r1", "reportId": "R1", "route": "screen", "status": "queued"},
                {"itemId": "i2", "recordId": "r2", "reportId": "R2", "route": "needs_abstract", "status": "needs_abstract"},
                {"itemId": "i3", "recordId": "r3", "reportId": "R3", "route": "fulltext_review", "status": "fulltext_review"},
                {"itemId": "i4", "recordId": "r4", "reportId": "R4", "route": "screen", "status": "queued"},
            ],
        }
        calls = simulate_workflow(self.workflow, create_response=create_response)
        self.assertEqual(
            calls,
            [
                ("POST", "http://127.0.0.1:8765/api/workflows/screen"),
                ("POST", "http://127.0.0.1:8765/api/tasks/task-mixed/items/i1/process"),
                ("POST", "http://127.0.0.1:8765/api/tasks/task-mixed/items/i4/process"),
                ("GET", "http://127.0.0.1:8765/api/tasks/task-mixed"),
            ],
        )

    def test_all_needs_abstract_batch_goes_direct_to_summary(self) -> None:
        create_response = {
            "taskId": "task-no-abs",
            "status": "completed",
            "counts": {
                "total": 3,
                "screen": 0,
                "queued": 0,
                "needsAbstract": 3,
                "fulltextReview": 0,
                "suggested": 0,
                "failed": 0,
                "skipped": 0,
            },
            "items": [
                {"itemId": "a1", "recordId": "r1", "reportId": "R1", "route": "needs_abstract", "status": "needs_abstract"},
                {"itemId": "a2", "recordId": "r2", "reportId": "R2", "route": "needs_abstract", "status": "needs_abstract"},
                {"itemId": "a3", "recordId": "r3", "reportId": "R3", "route": "needs_abstract", "status": "needs_abstract"},
            ],
        }
        calls = simulate_workflow(self.workflow, create_response=create_response)
        self.assertEqual(
            calls,
            [
                ("POST", "http://127.0.0.1:8765/api/workflows/screen"),
                ("GET", "http://127.0.0.1:8765/api/tasks/task-no-abs"),
            ],
        )

    def test_empty_batch_goes_direct_to_summary(self) -> None:
        create_response = {
            "taskId": "task-empty",
            "status": "completed",
            "counts": {"total": 0, "screen": 0},
            "items": [],
        }
        calls = simulate_workflow(self.workflow, create_response=create_response)
        self.assertEqual(
            calls,
            [
                ("POST", "http://127.0.0.1:8765/api/workflows/screen"),
                ("GET", "http://127.0.0.1:8765/api/tasks/task-empty"),
            ],
        )

    def test_single_item_failure_continues_and_summarizes_once(self) -> None:
        create_response = {
            "taskId": "task-fail",
            "status": "queued",
            "counts": {"total": 3, "screen": 3, "queued": 3},
            "items": [
                {"itemId": "f1", "recordId": "r1", "reportId": "R1", "route": "screen", "status": "queued"},
                {"itemId": "f2", "recordId": "r2", "reportId": "R2", "route": "screen", "status": "queued"},
                {"itemId": "f3", "recordId": "r3", "reportId": "R3", "route": "screen", "status": "queued"},
            ],
        }

        def flaky_process(item: dict) -> dict:
            if item["itemId"] == "f2":
                raise TimeoutError("Simulated network timeout")
            return {"itemId": item["itemId"], "status": "suggested"}

        calls = simulate_workflow(
            self.workflow,
            create_response=create_response,
            process_handler=flaky_process,
        )
        self.assertEqual(
            calls,
            [
                ("POST", "http://127.0.0.1:8765/api/workflows/screen"),
                ("POST", "http://127.0.0.1:8765/api/tasks/task-fail/items/f1/process"),
                ("POST", "http://127.0.0.1:8765/api/tasks/task-fail/items/f2/process"),
                ("POST", "http://127.0.0.1:8765/api/tasks/task-fail/items/f3/process"),
                ("GET", "http://127.0.0.1:8765/api/tasks/task-fail"),
            ],
        )

    def test_retry_completed_batch_never_reprocesses(self) -> None:
        create_response = {
            "taskId": "task-done",
            "status": "completed",
            "counts": {"total": 3, "screen": 2, "suggested": 2, "needsAbstract": 1},
            "items": [
                {"itemId": "d1", "recordId": "r1", "reportId": "R1", "route": "screen", "status": "suggested"},
                {"itemId": "d2", "recordId": "r2", "reportId": "R2", "route": "screen", "status": "suggested"},
                {"itemId": "d3", "recordId": "r3", "reportId": "R3", "route": "needs_abstract", "status": "needs_abstract"},
            ],
        }
        calls = simulate_workflow(self.workflow, create_response=create_response)
        self.assertEqual(
            calls,
            [
                ("POST", "http://127.0.0.1:8765/api/workflows/screen"),
                ("GET", "http://127.0.0.1:8765/api/tasks/task-done"),
            ],
        )

    def test_resume_partial_batch_only_processes_incomplete(self) -> None:
        create_response = {
            "taskId": "task-resume",
            "status": "partial",
            "counts": {"total": 4, "screen": 3, "suggested": 1, "failed": 1, "queued": 1, "fulltextReview": 1},
            "items": [
                {"itemId": "s1", "recordId": "r1", "reportId": "R1", "route": "screen", "status": "suggested"},
                {"itemId": "s2", "recordId": "r2", "reportId": "R2", "route": "screen", "status": "failed"},
                {"itemId": "s3", "recordId": "r3", "reportId": "R3", "route": "screen", "status": "queued"},
                {"itemId": "s4", "recordId": "r4", "reportId": "R4", "route": "fulltext_review", "status": "fulltext_review"},
            ],
        }
        calls = simulate_workflow(self.workflow, create_response=create_response)
        self.assertEqual(
            calls,
            [
                ("POST", "http://127.0.0.1:8765/api/workflows/screen"),
                ("POST", "http://127.0.0.1:8765/api/tasks/task-resume/items/s2/process"),
                ("POST", "http://127.0.0.1:8765/api/tasks/task-resume/items/s3/process"),
                ("GET", "http://127.0.0.1:8765/api/tasks/task-resume"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
