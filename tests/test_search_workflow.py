"""Offline static and runtime tests for workflows/02-paper-search.json."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unicodedata
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = ROOT / "workflows" / "02-paper-search.json"
DOC_PATH = ROOT / "docs" / "n8n-search-setup.md"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HEX32_RE = re.compile(r"\b[0-9a-f]{32}\b")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

ALLOWED_NODE_TYPES = {
    "n8n-nodes-base.manualTrigger",
    "n8n-nodes-base.set",
    "n8n-nodes-base.code",
    "n8n-nodes-base.if",
    "n8n-nodes-base.httpRequest",
    "n8n-nodes-base.merge",
    "n8n-nodes-base.stickyNote",
}

NODE_HARNESS = r"""
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
try {
  const fn = new Function('$input', '$', payload.code);
  const input = {
    all: () => payload.items.map((json) => ({ json })),
    first: () => ({ json: payload.items[0] }),
  };
  const $ = (name) => {
    if (!Object.prototype.hasOwnProperty.call(payload.nodeOutputs, name)) {
      throw new Error('Unknown referenced node: ' + name);
    }
    const data = payload.nodeOutputs[name];
    return {
      all: () => data.map((json) => ({ json })),
      first: () => ({ json: data[0] }),
    };
  };
  const output = fn(input, $);
  if (output && typeof output.then === 'function') {
    output.then((resolved) => process.stdout.write(JSON.stringify(resolved))).catch((error) => {
      process.stderr.write(String(error && error.message ? error.message : error));
      process.exit(1);
    });
  } else {
    process.stdout.write(JSON.stringify(output));
  }
} catch (error) {
  process.stderr.write(String(error && error.message ? error.message : error));
  process.exit(1);
}
"""


def load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    return {node["name"]: node for node in workflow["nodes"]}


def is_functional_node(node: dict) -> bool:
    return node.get("type") != "n8n-nodes-base.stickyNote"


def get_assignment_map(set_node: dict) -> dict[str, object]:
    assignments = set_node["parameters"]["assignments"]["assignments"]
    return {item["name"]: item["value"] for item in assignments}


def make_item_output(*items: dict) -> list[dict]:
    return [{"json": item} for item in items]


class WorkflowCodeRunner:
    """Runs a workflow Code node's JS code with Node.js, without network access."""

    def __init__(self, workflow: dict) -> None:
        self.nodes = node_map(workflow)

    def run(self, node_name: str, input_items: list[dict], node_outputs: dict[str, list[dict]] | None = None) -> list[dict]:
        node = self.nodes[node_name]
        self.assert_code_type(node, node_name)
        js_code = node["parameters"]["jsCode"]
        node_outputs = node_outputs or {}
        normalized_outputs = {
            name: [entry["json"] if isinstance(entry, dict) and "json" in entry else entry for entry in entries]
            for name, entries in node_outputs.items()
        }
        payload = json.dumps(
            {
                "code": js_code,
                "items": input_items,
                "nodeOutputs": normalized_outputs,
            },
            ensure_ascii=False,
        )
        node_bin = shutil.which("node") or "node"
        proc = subprocess.run(
            [node_bin, "-e", NODE_HARNESS],
            input=payload,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"Node error in {node_name}: {proc.stderr.strip()}")
        result = json.loads(proc.stdout)
        if not isinstance(result, list):
            raise AssertionError(f"Code node {node_name} did not return an item array")
        for item in result:
            if not isinstance(item, dict) or "json" not in item or not isinstance(item["json"], dict):
                raise AssertionError(f"Code node {node_name} returned invalid item: {item!r}")
        return [item["json"] for item in result]

    def run_expect_error(self, node_name: str, input_items: list[dict], node_outputs: dict[str, list[dict]] | None = None) -> str:
        try:
            self.run(node_name, input_items, node_outputs)
        except AssertionError as exc:
            return str(exc)
        raise AssertionError(f"Expected Code node {node_name} to reject invalid input")

    @staticmethod
    def assert_code_type(node: dict, node_name: str) -> None:
        if node.get("type") != "n8n-nodes-base.code":
            raise AssertionError(f"{node_name} is not a Code node")


DEFAULT_PARAMS = {
    "workbenchUrl": "http://127.0.0.1:8765",
    "projectId": "REPLACE_WITH_PROJECT_ID",
    "query": "MEMS differential pressure sensor temperature compensation machine learning",
    "queryZh": "",
    "limitPerSource": 10,
    "yearFrom": "",
    "yearTo": "",
    "sources": "openalex,crossref",
    "enrichMissingAbstracts": False,
    "risText": "",
    "batchId": "S20261223-120000",
}


class TestSearchWorkflowStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        cls.workflow = load_workflow()
        cls.nodes = node_map(cls.workflow)

    def test_valid_json_fixed_id_and_top_level_structure(self) -> None:
        for key in ("id", "name", "nodes", "connections", "pinData", "active", "settings", "versionId"):
            self.assertIn(key, self.workflow)
        self.assertEqual(self.workflow["id"], "rfP1SearchWf0002")
        self.assertEqual(self.workflow["versionId"], "00000000-0000-4000-8000-000000000003")
        self.assertEqual(self.workflow["name"], "ResearchFlow P1 - 多来源文献检索工作流")
        self.assertIs(self.workflow["active"], False)
        self.assertEqual(self.workflow["pinData"], {})
        self.assertEqual(self.workflow["settings"].get("executionOrder"), "v1")
        self.assertIsInstance(self.workflow["nodes"], list)
        self.assertIsInstance(self.workflow["connections"], dict)
        self.assertGreaterEqual(len([n for n in self.workflow["nodes"] if is_functional_node(n)]), 13)

    def test_unique_node_names_ids_and_no_dangling_connections(self) -> None:
        nodes = self.workflow["nodes"]
        names = [n["name"] for n in nodes]
        ids = [n["id"] for n in nodes]
        self.assertEqual(len(names), len(set(names)), "Node names must be unique")
        self.assertEqual(len(ids), len(set(ids)), "Node ids must be unique")
        for node in nodes:
            self.assertRegex(node["id"], UUID_RE, f"Invalid node id: {node['id']}")
            self.assertIsInstance(node.get("position"), list)
            self.assertEqual(len(node["position"]), 2)
            self.assertIsInstance(node["position"][0], (int, float))
            self.assertIsInstance(node["position"][1], (int, float))

        conns = self.workflow["connections"]
        for source_name, spec in conns.items():
            self.assertIn(source_name, self.nodes, f"Connection source missing: {source_name}")
            self.assertEqual(set(spec.keys()), {"main"}, f"Unexpected connection types on {source_name}")
            for branch in spec["main"]:
                self.assertIsInstance(branch, list)
                for edge in branch:
                    self.assertIn(edge["node"], self.nodes, f"Connection target missing: {edge['node']}")
                    self.assertEqual(edge.get("type"), "main")
                    self.assertIsInstance(edge.get("index"), int)
                    self.assertGreaterEqual(edge["index"], 0)
                    self.assertNotEqual(edge["node"], source_name, "Self connections are not expected")

        # Every functional node must be reachable from the manual trigger (no orphan nodes).
        functional = {n["name"] for n in nodes if is_functional_node(n)}
        reachable: set[str] = set()
        stack = ["手动触发"]
        while stack:
            current = stack.pop()
            if current in reachable:
                continue
            reachable.add(current)
            for branch in conns.get(current, {}).get("main", []):
                for edge in branch:
                    stack.append(edge["node"])
        self.assertEqual(functional - reachable, set(), "Functional nodes must not be dangling/unreachable")

        # Sticky notes should not appear in connections.
        sticky_names = {n["name"] for n in nodes if not is_functional_node(n)}
        for name in conns:
            self.assertNotIn(name, sticky_names)
            for branch in conns[name]["main"]:
                for edge in branch:
                    self.assertNotIn(edge["node"], sticky_names)

    def test_chinese_names_notes_and_readable_layout(self) -> None:
        positions = set()
        functional_positions = set()
        for node in self.workflow["nodes"]:
            self.assertRegex(node["name"], CJK_RE, f"Node name should be Chinese: {node['name']}")
            notes = node.get("notes", "")
            self.assertTrue(notes and CJK_RE.search(notes), f"Node missing Chinese notes: {node['name']}")
            pos = tuple(node["position"])
            self.assertNotIn(pos, positions, f"Overlapping position at {pos}")
            positions.add(pos)
            if is_functional_node(node):
                functional_positions.add(pos)

        self.assertEqual(len(functional_positions), len([n for n in self.workflow["nodes"] if is_functional_node(n)]))

        def x(name: str) -> float:
            return self.nodes[name]["position"][0]

        def y(name: str) -> float:
            return self.nodes[name]["position"][1]

        self.assertLess(x("手动触发"), x("参数配置"))
        self.assertLess(x("参数配置"), x("校验检索参数"))
        self.assertLess(x("校验检索参数"), x("判断是否检索 OpenAlex"))
        self.assertLess(x("校验检索参数"), x("判断是否检索 Crossref"))
        self.assertLess(x("判断是否检索 OpenAlex"), x("检索 OpenAlex 文献"))
        self.assertLess(x("检索 OpenAlex 文献"), x("清洗 OpenAlex 文献"))
        self.assertLess(x("判断是否检索 Crossref"), x("检索 Crossref 文献"))
        self.assertLess(x("检索 Crossref 文献"), x("清洗 Crossref 文献"))
        self.assertLessEqual(x("清洗 OpenAlex 文献"), x("合并两来源结果"))
        self.assertLessEqual(x("清洗 Crossref 文献"), x("合并两来源结果"))
        self.assertLess(x("合并两来源结果"), x("合并与严格去重"))
        self.assertLess(x("合并与严格去重"), x("统计汇总"))
        self.assertLess(x("统计汇总"), x("输出人工确认提示"))

        # OpenAlex and Crossref branches are laid out on separate horizontal rows.
        self.assertLess(y("检索 OpenAlex 文献"), y("检索 Crossref 文献"))
        self.assertLess(y("清洗 OpenAlex 文献"), y("清洗 Crossref 文献"))
        self.assertNotEqual(y("判断是否检索 OpenAlex"), y("判断是否检索 Crossref"))

    def test_required_nodes_and_node_types(self) -> None:
        types = {node["type"] for node in self.workflow["nodes"]}
        self.assertTrue(types.issubset(ALLOWED_NODE_TYPES), f"Unexpected node types: {types - ALLOWED_NODE_TYPES}")
        self.assertEqual(
            types,
            {
                "n8n-nodes-base.manualTrigger",
                "n8n-nodes-base.set",
                "n8n-nodes-base.code",
                "n8n-nodes-base.if",
                "n8n-nodes-base.httpRequest",
                "n8n-nodes-base.merge",
                "n8n-nodes-base.stickyNote",
            },
        )

        required = {
            "手动触发": "n8n-nodes-base.manualTrigger",
            "参数配置": "n8n-nodes-base.set",
            "校验检索参数": "n8n-nodes-base.code",
            "检索 OpenAlex 文献": "n8n-nodes-base.httpRequest",
            "检索 Crossref 文献": "n8n-nodes-base.httpRequest",
            "清洗 OpenAlex 文献": "n8n-nodes-base.code",
            "清洗 Crossref 文献": "n8n-nodes-base.code",
            "合并与严格去重": "n8n-nodes-base.code",
            "统计汇总": "n8n-nodes-base.code",
            "输出人工确认提示": "n8n-nodes-base.code",
        }
        for name, expected_type in required.items():
            self.assertIn(name, self.nodes)
            self.assertEqual(self.nodes[name]["type"], expected_type)
            if expected_type == "n8n-nodes-base.code":
                self.assertEqual(self.nodes[name]["parameters"].get("mode"), "runOnceForAllItems")
                self.assertTrue(self.nodes[name]["parameters"].get("jsCode", "").strip())

        self.assertEqual(self.nodes["检索 OpenAlex 文献"]["typeVersion"], 4.2)
        self.assertEqual(self.nodes["检索 Crossref 文献"]["typeVersion"], 4.2)
        self.assertEqual(self.nodes["判断是否检索 OpenAlex"]["type"], "n8n-nodes-base.if")
        self.assertEqual(self.nodes["判断是否检索 OpenAlex"]["typeVersion"], 2.2)
        self.assertEqual(self.nodes["判断是否检索 Crossref"]["type"], "n8n-nodes-base.if")
        self.assertEqual(self.nodes["判断是否检索 Crossref"]["typeVersion"], 2.2)
        self.assertEqual(self.nodes["合并两来源结果"]["type"], "n8n-nodes-base.merge")
        self.assertEqual(self.nodes["合并两来源结果"]["typeVersion"], 3.3)
        self.assertEqual(self.nodes["合并两来源结果"]["parameters"].get("mode"), "append")
        self.assertEqual(self.nodes["合并两来源结果"]["parameters"].get("numberInputs"), 2)

        # No LLM, import, command-execution or external messaging node types/names.
        for node in self.workflow["nodes"]:
            lowered_type = node["type"].lower()
            lowered_name = node["name"].lower()
            for forbidden in ("langchain", "openai", "anthropic", "llm", "telegram", "email", "executecommand", "import"):
                self.assertNotIn(forbidden, lowered_type)
                self.assertNotIn(forbidden, lowered_name)

    def test_parameter_config_defaults(self) -> None:
        set_node = self.nodes["参数配置"]
        self.assertEqual(set_node["type"], "n8n-nodes-base.set")
        self.assertEqual(set_node["typeVersion"], 3.4)
        assignments = get_assignment_map(set_node)
        self.assertEqual(assignments["workbenchUrl"], "http://127.0.0.1:8765")
        self.assertEqual(assignments["projectId"], "REPLACE_WITH_PROJECT_ID")
        self.assertEqual(
            assignments["query"],
            "MEMS differential pressure sensor temperature compensation machine learning",
        )
        self.assertEqual(assignments["queryZh"], "")
        self.assertEqual(assignments["limitPerSource"], 10)
        self.assertEqual(assignments["yearFrom"], "")
        self.assertEqual(assignments["yearTo"], "")
        self.assertIn("openalex", str(assignments["sources"]))
        self.assertIn("crossref", str(assignments["sources"]))
        self.assertIs(assignments["enrichMissingAbstracts"], False)
        self.assertEqual(assignments["risText"], "")
        self.assertIn("$now.toFormat", str(assignments.get("batchId", "")))

        assignment_ids = [item["id"] for item in set_node["parameters"]["assignments"]["assignments"]]
        self.assertEqual(len(assignment_ids), len(set(assignment_ids)))

    def test_security_red_lines_and_no_auto_import_or_paid_llm(self) -> None:
        lower = self.raw_text.lower()
        for forbidden in (
            "api_key",
            "api key",
            "apikey",
            "token",
            "secret",
            "password",
            "bearer",
            "authorization",
            "$env",
            "sk-",
            "/users/",
            "/home/",
            "c:\\users",
            "/private/",
            "~/",
            "file://",
            "/import",
            "/api/projects",
            "/api/workflows",
            "sqlite",
            "openai",
            "anthropic",
            "langchain",
            "telegram",
            "executecommand",
        ):
            self.assertNotIn(forbidden, lower, f"Forbidden text found in workflow: {forbidden}")

        self.assertEqual(HEX32_RE.findall(self.raw_text), [], "No real 32-hex IDs may be hardcoded")
        self.assertIn("REPLACE_WITH_PROJECT_ID", self.raw_text)
        self.assertNotIn("/api/search/run", json.dumps(self.workflow["connections"], ensure_ascii=False))

        http_nodes = [n for n in self.workflow["nodes"] if n["type"] == "n8n-nodes-base.httpRequest"]
        self.assertEqual({n["name"] for n in http_nodes}, {"检索 OpenAlex 文献", "检索 Crossref 文献"})
        for node in http_nodes:
            params = node["parameters"]
            self.assertEqual(node["typeVersion"], 4.2)
            self.assertEqual(params.get("method"), "GET")
            url = params.get("url", "")
            self.assertTrue(url.startswith("={{ $json."), f"Unexpected URL expression: {url}")
            self.assertIn("Url }}", url)
            self.assertNotIn("/api/", url)
            self.assertNotIn("/import", url)
            self.assertNotIn("authentication", json.dumps(params, ensure_ascii=False).lower())
            self.assertNotIn("credential", json.dumps(node, ensure_ascii=False).lower())
            self.assertNotIn("sendBody", params)
            self.assertEqual(node.get("onError"), "continueRegularOutput")
            self.assertIs(node.get("retryOnFail"), True)
            self.assertIn(node.get("maxTries"), (2, 3))
            self.assertIsInstance(node.get("waitBetweenTries"), int)
            self.assertGreaterEqual(node.get("waitBetweenTries"), 500)
            self.assertEqual(params["options"]["response"]["response"].get("fullResponse"), True)
            self.assertGreaterEqual(params["options"].get("timeout", 0), 10000)

        openalex_params = self.nodes["检索 OpenAlex 文献"]["parameters"]
        self.assertEqual(openalex_params.get("url"), "={{ $json.openalexUrl }}")
        self.assertFalse(openalex_params.get("sendHeaders", False))
        self.assertNotIn("headerParameters", openalex_params)

        crossref_params = self.nodes["检索 Crossref 文献"]["parameters"]
        self.assertEqual(crossref_params.get("url"), "={{ $json.crossrefUrl }}")
        self.assertTrue(crossref_params.get("sendHeaders"))
        headers = crossref_params["headerParameters"]["parameters"]
        header_map = {entry["name"].lower(): entry["value"] for entry in headers}
        self.assertEqual(header_map.get("user-agent"), "ResearchFlow/1.0")

    def test_parallel_branch_merge_and_confirmation_topology(self) -> None:
        conns = self.workflow["connections"]

        def targets(source: str, output_index: int = 0) -> list[tuple[str, int]]:
            branches = conns.get(source, {}).get("main", [])
            if output_index >= len(branches):
                return []
            return [(edge["node"], edge["index"]) for edge in branches[output_index]]

        self.assertEqual(
            {name for name, _ in targets("校验检索参数")},
            {"判断是否检索 OpenAlex", "判断是否检索 Crossref"},
        )
        self.assertEqual(targets("判断是否检索 OpenAlex", 0), [("检索 OpenAlex 文献", 0)])
        self.assertEqual(targets("判断是否检索 OpenAlex", 1), [("清洗 OpenAlex 文献", 0)])
        self.assertEqual(targets("判断是否检索 Crossref", 0), [("检索 Crossref 文献", 0)])
        self.assertEqual(targets("判断是否检索 Crossref", 1), [("清洗 Crossref 文献", 0)])

        self.assertEqual(targets("检索 OpenAlex 文献"), [("清洗 OpenAlex 文献", 0)])
        self.assertEqual(targets("检索 Crossref 文献"), [("清洗 Crossref 文献", 0)])
        # Merge v3 input slot 0 = OpenAlex cleaning, slot 1 = Crossref cleaning.
        self.assertEqual(targets("清洗 OpenAlex 文献"), [("合并两来源结果", 0)])
        self.assertEqual(targets("清洗 Crossref 文献"), [("合并两来源结果", 1)])
        self.assertEqual(targets("合并两来源结果"), [("合并与严格去重", 0)])
        self.assertEqual(targets("合并与严格去重"), [("统计汇总", 0)])
        self.assertEqual(targets("统计汇总"), [("输出人工确认提示", 0)])
        self.assertEqual(targets("手动触发"), [("参数配置", 0)])
        self.assertEqual(targets("参数配置"), [("校验检索参数", 0)])

        for name, token in (
            ("判断是否检索 OpenAlex", "sources.includes('openalex')"),
            ("判断是否检索 Crossref", "sources.includes('crossref')"),
        ):
            node = self.nodes[name]
            condition = node["parameters"]["conditions"]["conditions"][0]
            self.assertIn(token, condition["leftValue"])
            self.assertIs(condition["rightValue"], True)
            self.assertEqual(condition["operator"], {"type": "boolean", "operation": "equals"})


class TestSearchWorkflowCodeRuntime(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = load_workflow()
        cls.runner = WorkflowCodeRunner(cls.workflow)

    def validate(self, **overrides) -> dict:
        params = dict(DEFAULT_PARAMS)
        params.update(overrides)
        output = self.runner.run("校验检索参数", [params])
        self.assertEqual(len(output), 1)
        return output[0]

    def test_validation_builds_official_urls_and_normalizes_parameters(self) -> None:
        result = self.validate()
        self.assertTrue(result["validated"])
        self.assertEqual(result["sources"], ["openalex", "crossref"])
        self.assertEqual(result["limitPerSource"], 10)
        self.assertIs(result["enrichMissingAbstracts"], False)
        self.assertIs(result["risProvided"], False)
        self.assertEqual(result["projectId"], "REPLACE_WITH_PROJECT_ID")
        self.assertEqual(
            result["openalexUrl"],
            "https://api.openalex.org/works?search=MEMS%20differential%20pressure%20sensor%20temperature%20compensation%20machine%20learning&per_page=10",
        )
        self.assertEqual(
            result["crossrefUrl"],
            "https://api.crossref.org/works?query.bibliographic=MEMS%20differential%20pressure%20sensor%20temperature%20compensation%20machine%20learning&rows=10",
        )
        self.assertNotIn("api_key", result["openalexUrl"].lower())
        self.assertRegex(result["retrievedAt"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
        self.assertRegex(result["batchId"], r"^[A-Za-z0-9._:-]{1,128}$")
        self.assertNotIn("risText", result)

        with_years = self.validate(yearFrom="2015", yearTo="2026")
        self.assertEqual(with_years["yearFrom"], 2015)
        self.assertEqual(with_years["yearTo"], 2026)
        self.assertIn(
            "filter=from_publication_date%3A2015-01-01%2Cto_publication_date%3A2026-12-31",
            with_years["openalexUrl"],
        )
        self.assertIn(
            "filter=from-pub-date%3A2015-01-01%2Cuntil-pub-date%3A2026-12-31",
            with_years["crossrefUrl"],
        )

        only_from = self.validate(yearFrom=2018)
        self.assertIn("filter=from_publication_date%3A2018-01-01", only_from["openalexUrl"])
        self.assertIn("filter=from-pub-date%3A2018-01-01", only_from["crossrefUrl"])
        only_to = self.validate(yearTo=2024)
        self.assertIn("filter=to_publication_date%3A2024-12-31", only_to["openalexUrl"])
        self.assertIn("filter=until-pub-date%3A2024-12-31", only_to["crossrefUrl"])

        self.assertEqual(self.validate(limitPerSource=1)["limitPerSource"], 1)
        self.assertEqual(self.validate(limitPerSource="50")["limitPerSource"], 50)
        self.assertEqual(self.validate(sources=["crossref"])["sources"], ["crossref"])
        self.assertEqual(self.validate(sources='["openalex"]')["sources"], ["openalex"])
        self.assertEqual(self.validate(sources="openalex; crossref")["sources"], ["openalex", "crossref"])

        project_id = "a" * 32
        accepted = self.validate(projectId=project_id, queryZh="压阻式压力传感器 温度补偿", enrichMissingAbstracts=True, risText="TY  - JOUR\nER  - \n")
        self.assertEqual(accepted["projectId"], project_id)
        self.assertEqual(accepted["queryZh"], "压阻式压力传感器 温度补偿")
        self.assertIs(accepted["enrichMissingAbstracts"], True)
        self.assertIs(accepted["risProvided"], True)
        self.assertNotIn("TY  - JOUR", json.dumps(accepted, ensure_ascii=False))

    def test_validation_rejects_invalid_parameters(self) -> None:
        cases = [
            ({"query": "   "}, "query"),
            ({"limitPerSource": 0}, "limitPerSource"),
            ({"limitPerSource": 51}, "limitPerSource"),
            ({"limitPerSource": 1.5}, "limitPerSource"),
            ({"limitPerSource": "abc"}, "limitPerSource"),
            ({"sources": ""}, "sources"),
            ({"sources": "openalex,unknown"}, "sources"),
            ({"yearFrom": "2025", "yearTo": "2020", "query": "x"}, "yearFrom"),
            ({"yearFrom": "abc"}, "yearFrom"),
            ({"yearTo": "9999"}, "yearTo"),
            ({"projectId": "not-a-project-id"}, "projectId"),
            ({"enrichMissingAbstracts": "maybe"}, "enrichMissingAbstracts"),
        ]
        for overrides, expected_fragment in cases:
            with self.subTest(overrides=overrides):
                params = dict(DEFAULT_PARAMS)
                params.update(overrides)
                error_text = self.runner.run_expect_error("校验检索参数", [params])
                self.assertIn(expected_fragment, error_text)

    def test_openalex_cleaner_restores_inverted_index_and_metadata(self) -> None:
        validated = self.validate()
        response = {
            "body": {
                "meta": {"count": 42, "next_cursor": "next-page-1"},
                "results": [
                    {
                        "id": "https://openalex.org/W123",
                        "title": "MEMS  Differential   Pressure Sensor",
                        "doi": "https://doi.org/10.1016/J.SNA.2020.112345.",
                        "publication_year": 2020,
                        "authorships": [
                            {"author": {"display_name": "Alice Zhang"}},
                            {"author": {"display_name": "Bob Li"}},
                        ],
                        "primary_location": {"source": {"display_name": "Sensors and Actuators A"}},
                        "abstract_inverted_index": {
                            "learning": [3],
                            "MEMS": [0],
                            "sensor": [1],
                            "with": [2],
                        },
                    },
                    {
                        "id": "https://openalex.org/W456",
                        "title": "Missing Abstract Work",
                        "doi": "doi:10.1000/NoAbstract",
                        "publication_year": 2019,
                        "authorships": [],
                        "primary_location": {},
                        "abstract_inverted_index": None,
                    },
                    {"id": "https://openalex.org/W789"},
                ],
            },
            "headers": {"X-RateLimit-Remaining": "7"},
            "statusCode": 200,
        }
        report = self.runner.run("清洗 OpenAlex 文献", [response], {"校验检索参数": [validated]})[0]
        self.assertEqual(report["source"], "openalex")
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["totalHits"], 42)
        self.assertEqual(report["fetchedCount"], 2)
        self.assertEqual(report["nextCursor"], "next-page-1")
        self.assertEqual(report["rateLimitRemaining"], 7)
        self.assertIsNone(report["errorCode"])
        self.assertIsNone(report["errorMessage"])

        first, second = report["candidates"]
        self.assertEqual(first["title"], "MEMS Differential Pressure Sensor")
        self.assertEqual(first["authors"], "Alice Zhang; Bob Li")
        self.assertEqual(first["year"], "2020")
        self.assertEqual(first["doi"], "10.1016/j.sna.2020.112345")
        self.assertEqual(first["abstractText"], "MEMS sensor with learning")
        self.assertEqual(first["journal"], "Sensors and Actuators A")
        self.assertEqual(first["sourceDatabase"], "openalex")
        self.assertEqual(first["sources"], ["openalex"])
        self.assertEqual(first["sourceUrl"], "https://doi.org/10.1016/j.sna.2020.112345")
        self.assertEqual(first["fulltextStatus"], "待获取")
        self.assertIs(first["hasAbstract"], True)
        self.assertIs(first["abstractEnriched"], False)
        self.assertEqual(first["abstractStatus"], "available")
        self.assertEqual(first["dedupeStatus"], "new")
        self.assertEqual(first["dedupeKey"], "doi:10.1016/j.sna.2020.112345")
        self.assertRegex(first["candidateId"], r"^[a-f0-9]{32}$")
        self.assertIs(first["selected"], True)
        self.assertIs(first["imported"], False)
        self.assertEqual(first["sourceMap"]["openalex"]["externalId"], "https://openalex.org/W123")
        self.assertEqual(first["sourceMap"]["openalex"]["batchId"], validated["batchId"])
        self.assertEqual(first["sourceMap"]["openalex"]["query"], validated["query"])

        self.assertEqual(second["doi"], "10.1000/noabstract")
        self.assertEqual(second["abstractText"], "")
        self.assertIs(second["hasAbstract"], False)
        self.assertEqual(second["abstractStatus"], "needs_abstract")
        self.assertRegex(second["candidateId"], r"^[a-f0-9]{32}$")
        self.assertNotEqual(first["candidateId"], second["candidateId"])

    def test_openalex_failure_modes_become_source_reports(self) -> None:
        validated = self.validate()
        cases = [
            ({"error": "Request failed with status code 429"}, "OPENALEX_REQUEST_FAILED", "429"),
            ({"error": {"message": "socket hang up"}}, "OPENALEX_REQUEST_FAILED", "socket hang up"),
            (
                {"body": {"error": "rate limited"}, "headers": {}, "statusCode": 200},
                "OPENALEX_API_ERROR",
                "rate limited",
            ),
            (
                {"body": {"meta": {}}, "headers": {}, "statusCode": 200},
                "OPENALEX_INVALID_RESPONSE",
                "results",
            ),
            (
                {"body": {}, "headers": {}, "statusCode": 503},
                "OPENALEX_HTTP_503",
                "503",
            ),
        ]
        for payload, expected_code, expected_fragment in cases:
            with self.subTest(payload=payload):
                report = self.runner.run("清洗 OpenAlex 文献", [payload], {"校验检索参数": [validated]})[0]
                self.assertEqual(report["source"], "openalex")
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["errorCode"], expected_code)
                self.assertIn(expected_fragment, report["errorMessage"])
                self.assertEqual(report["totalHits"], 0)
                self.assertEqual(report["fetchedCount"], 0)
                self.assertEqual(report["candidates"], [])

    def test_crossref_cleaner_strips_jats_xml_and_metadata(self) -> None:
        validated = self.validate()
        response = {
            "body": {
                "message": {
                    "total-results": 12,
                    "next-cursor": "cursor-2",
                    "items": [
                        {
                            "title": ["MEMS Sensor Study"],
                            "DOI": "https://doi.org/10.1000/ABC.123",
                            "author": [
                                {"given": "Alice", "family": "Zhang"},
                                {"name": "Consortium X"},
                            ],
                            "issued": {"date-parts": [[2021, 6, 1]]},
                            "container-title": ["Journal of Sensors"],
                            "abstract": "<jats:title>Abstract</jats:title><jats:p>MEMS &amp; <jats:italic>sensor</jats:italic>  study&#x2013;ok</jats:p>",
                            "URL": "https://example.invalid/article",
                        },
                        {
                            "title": ["No Abstract Cross"],
                            "DOI": "10.1000/noabs",
                            "author": [{"given": "Carol", "family": "Wu"}],
                            "published-online": {"date-parts": [[2018]]},
                            "container-title": ["Sensors"],
                        },
                    ],
                }
            },
            "headers": {"x-ratelimit-remaining": "3"},
            "statusCode": 200,
        }
        report = self.runner.run("清洗 Crossref 文献", [response], {"校验检索参数": [validated]})[0]
        self.assertEqual(report["source"], "crossref")
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["totalHits"], 12)
        self.assertEqual(report["fetchedCount"], 2)
        self.assertEqual(report["nextCursor"], "cursor-2")
        self.assertEqual(report["rateLimitRemaining"], 3)
        self.assertIsNone(report["errorCode"])

        first, second = report["candidates"]
        self.assertEqual(first["title"], "MEMS Sensor Study")
        self.assertEqual(first["authors"], "Alice Zhang; Consortium X")
        self.assertEqual(first["year"], "2021")
        self.assertEqual(first["doi"], "10.1000/abc.123")
        self.assertEqual(first["journal"], "Journal of Sensors")
        self.assertEqual(first["abstractText"], "Abstract MEMS & sensor study–ok")
        self.assertNotIn("<", first["abstractText"])
        self.assertNotIn("&amp;", first["abstractText"])
        self.assertNotIn("jats", first["abstractText"].lower())
        self.assertNotIn("  ", first["abstractText"])
        self.assertEqual(first["sourceDatabase"], "crossref")
        self.assertEqual(first["sources"], ["crossref"])
        self.assertEqual(first["sourceUrl"], "https://doi.org/10.1000/abc.123")
        self.assertIs(first["hasAbstract"], True)
        self.assertEqual(first["abstractStatus"], "available")
        self.assertEqual(first["dedupeKey"], "doi:10.1000/abc.123")
        self.assertRegex(first["candidateId"], r"^[a-f0-9]{32}$")
        self.assertEqual(first["sourceMap"]["crossref"]["externalId"], "https://doi.org/10.1000/ABC.123")

        self.assertEqual(second["doi"], "10.1000/noabs")
        self.assertEqual(second["year"], "2018")
        self.assertEqual(second["abstractText"], "")
        self.assertIs(second["hasAbstract"], False)
        self.assertEqual(second["abstractStatus"], "needs_abstract")

    def test_crossref_failure_modes_become_source_reports(self) -> None:
        validated = self.validate()
        cases = [
            ({"error": "connect ETIMEDOUT"}, "CROSSREF_REQUEST_FAILED", "ETIMEDOUT"),
            (
                {"body": {"error": "service unavailable"}, "headers": {}, "statusCode": 200},
                "CROSSREF_API_ERROR",
                "service unavailable",
            ),
            (
                {"body": {"message": {}}, "headers": {}, "statusCode": 200},
                "CROSSREF_INVALID_RESPONSE",
                "message.items",
            ),
            (
                {"body": {}, "headers": {}, "statusCode": 502},
                "CROSSREF_HTTP_502",
                "502",
            ),
        ]
        for payload, expected_code, expected_fragment in cases:
            with self.subTest(payload=payload):
                report = self.runner.run("清洗 Crossref 文献", [payload], {"校验检索参数": [validated]})[0]
                self.assertEqual(report["source"], "crossref")
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["errorCode"], expected_code)
                self.assertIn(expected_fragment, report["errorMessage"])
                self.assertEqual(report["fetchedCount"], 0)
                self.assertEqual(report["candidates"], [])

    def test_full_pipeline_dedupe_conflict_stats_and_confirmation(self) -> None:
        secret_ris = "TY  - JOUR\nTI  - PRIVATE RIS SHOULD NOT LEAK\nER  - \n"
        validated = self.validate(
            query="test query",
            queryZh="测试检索",
            yearFrom="2018",
            yearTo="2026",
            risText=secret_ris,
        )

        openalex_body = {
            "meta": {"count": 100, "next_cursor": "oa-next"},
            "results": [
                {
                    "id": "W-shared",
                    "title": "Shared Paper",
                    "doi": "https://doi.org/10.1000/SHARED",
                    "publication_year": 2024,
                    "authorships": [{"author": {"display_name": "OA Author"}}],
                    "primary_location": {"source": {"display_name": "OA Journal"}},
                    "abstract_inverted_index": {"openalex": [0], "abstract": [1]},
                },
                {
                    "id": "W-conflict-a",
                    "title": "Same Title",
                    "doi": "10.1000/conflict-a",
                    "publication_year": 2023,
                    "authorships": [],
                    "primary_location": {},
                    "abstract_inverted_index": None,
                },
                {
                    "id": "W-fill",
                    "title": "Fill Me",
                    "doi": None,
                    "publication_year": 2020,
                    "authorships": [{"author": {"display_name": "OA Filler"}}],
                    "primary_location": {"source": {"display_name": "Fill Journal"}},
                    "abstract_inverted_index": {"fill": [0], "abstract": [1]},
                },
                {
                    "id": "W-year",
                    "title": "Year Key",
                    "doi": None,
                    "publication_year": 2021,
                    "authorships": [],
                    "primary_location": {},
                    "abstract_inverted_index": None,
                },
                {
                    "id": "W-case",
                    "title": "Case DOI",
                    "doi": "https://doi.org/10.1000/CASE",
                    "publication_year": 2019,
                    "authorships": [],
                    "primary_location": {},
                    "abstract_inverted_index": {"short": [0]},
                },
            ],
        }
        openalex_response = {
            "body": openalex_body,
            "headers": {"X-RateLimit-Remaining": "9"},
            "statusCode": 200,
        }
        crossref_response = {
            "body": {
                "message": {
                    "total-results": 50,
                    "next-cursor": "cr-next",
                    "items": [
                        {
                            "title": ["Shared Paper"],
                            "DOI": "10.1000/shared",
                            "author": [{"given": "CR", "family": "Author"}],
                            "issued": {"date-parts": [[2024]]},
                            "container-title": ["CR Journal"],
                        },
                        {
                            "title": ["  same   TITLE "],
                            "DOI": "10.1000/conflict-b",
                            "author": [],
                            "issued": {"date-parts": [[2023]]},
                            "container-title": ["Conflict Journal"],
                            "abstract": "<jats:p>conflict abstract</jats:p>",
                        },
                        {
                            "title": ["Fill Me"],
                            "DOI": "10.1000/filled",
                            "author": [{"given": "CR", "family": "Filler"}],
                            "issued": {"date-parts": [[2020]]},
                            "container-title": ["Fill Journal CR"],
                        },
                        {
                            "title": ["Case DOI"],
                            "DOI": "https://doi.org/10.1000/case",
                            "author": [],
                            "issued": {"date-parts": [[2019]]},
                            "container-title": ["Case Journal"],
                            "abstract": "<jats:p>crossref case abstract</jats:p>",
                        },
                        {
                            "title": ["Year Key"],
                            "DOI": None,
                            "author": [],
                            "issued": {"date-parts": [[2022]]},
                            "container-title": ["Year Journal"],
                            "abstract": "<jats:p>another</jats:p>",
                        },
                        {
                            "title": ["Only Crossref"],
                            "DOI": "10.1000/new-only",
                            "author": [],
                            "issued": {"date-parts": [[2025]]},
                            "container-title": ["Only Journal"],
                            "abstract": "<jats:p>only</jats:p>",
                        },
                    ],
                }
            },
            "headers": {"x-ratelimit-remaining": "4"},
            "statusCode": 200,
        }

        node_outputs = {"校验检索参数": [validated]}
        oa_report = self.runner.run("清洗 OpenAlex 文献", [openalex_response], node_outputs)[0]
        cr_report = self.runner.run("清洗 Crossref 文献", [crossref_response], node_outputs)[0]
        self.assertEqual(oa_report["status"], "completed")
        self.assertEqual(cr_report["status"], "completed")

        # Merge append order should not matter: dedupe sorts reports by source.
        deduped = self.runner.run(
            "合并与严格去重",
            [cr_report, oa_report],
            node_outputs,
        )[0]
        reports = deduped["sourceReports"]
        self.assertEqual([r["source"] for r in reports], ["openalex", "crossref"])
        self.assertEqual(reports[0]["totalHits"], 100)
        self.assertEqual(reports[0]["fetchedCount"], 5)
        self.assertEqual(reports[1]["totalHits"], 50)
        self.assertEqual(reports[1]["fetchedCount"], 6)
        self.assertEqual(
            deduped["dedupeSummary"],
            {"fetchedCount": 11, "uniqueCount": 8, "dedupedCount": 3, "doiConflictCount": 1},
        )

        candidates = deduped["candidates"]
        self.assertEqual(len(candidates), 8)
        candidate_ids = [c["candidateId"] for c in candidates]
        for candidate_id in candidate_ids:
            self.assertRegex(candidate_id, r"^[a-f0-9]{32}$")
        self.assertEqual(len(candidate_ids), len(set(candidate_ids)), "Candidate IDs must be unique")
        for candidate in candidates:
            self.assertIs(candidate["selected"], True)
            self.assertIs(candidate["imported"], False)
            self.assertEqual(candidate["fulltextStatus"], "待获取")
            self.assertIn(candidate["abstractStatus"], {"available", "needs_abstract"})

        by_doi = {}
        for candidate in candidates:
            if candidate["doi"]:
                by_doi.setdefault(candidate["doi"], []).append(candidate)

        shared = by_doi["10.1000/shared"][0]
        self.assertEqual(len(by_doi["10.1000/shared"]), 1)
        self.assertEqual(shared["sources"], ["openalex", "crossref"])
        self.assertEqual(shared["dedupeStatus"], "merged_in_batch")
        self.assertEqual(shared["abstractText"], "openalex abstract")
        self.assertEqual(set(shared["sourceMap"].keys()), {"openalex", "crossref"})
        self.assertEqual(shared["sourceMap"]["crossref"]["externalId"], "10.1000/shared")
        self.assertEqual(shared["title"], "Shared Paper")
        self.assertEqual(shared["authors"], "OA Author")

        # Both sides have different non-empty DOIs: never merge, both kept.
        conflict_a = by_doi["10.1000/conflict-a"][0]
        conflict_b = by_doi["10.1000/conflict-b"][0]
        self.assertEqual(conflict_a["dedupeStatus"], "doi_conflict_kept")
        self.assertEqual(conflict_b["dedupeStatus"], "doi_conflict_kept")
        self.assertNotEqual(conflict_a["candidateId"], conflict_b["candidateId"])
        self.assertEqual(conflict_a["doi"], "10.1000/conflict-a")
        self.assertEqual(conflict_b["doi"], "10.1000/conflict-b")
        self.assertEqual(conflict_a["abstractText"], "")
        self.assertEqual(conflict_a["abstractStatus"], "needs_abstract")
        self.assertEqual(conflict_b["abstractText"], "conflict abstract")

        # One side missing DOI with same title+year: merge and fill DOI.
        filled = by_doi["10.1000/filled"][0]
        self.assertEqual(filled["title"], "Fill Me")
        self.assertEqual(filled["dedupeStatus"], "merged_in_batch")
        self.assertEqual(filled["sources"], ["openalex", "crossref"])
        self.assertEqual(set(filled["sourceMap"].keys()), {"openalex", "crossref"})
        self.assertEqual(filled["abstractText"], "fill abstract")
        self.assertEqual(filled["authors"], "OA Filler")

        # Same DOI with different title/year still merges; original abstract is preserved.
        case = by_doi["10.1000/case"][0]
        self.assertEqual(case["sources"], ["openalex", "crossref"])
        self.assertEqual(case["abstractText"], "short")
        self.assertEqual(case["dedupeStatus"], "merged_in_batch")

        # Same title but different year and no DOI: kept separate.
        year_key_candidates = [c for c in candidates if c["title"] == "Year Key"]
        self.assertEqual(len(year_key_candidates), 2)
        self.assertEqual({c["year"] for c in year_key_candidates}, {"2021", "2022"})
        self.assertEqual({c["dedupeStatus"] for c in year_key_candidates}, {"new"})

        only_crossref = by_doi["10.1000/new-only"][0]
        self.assertEqual(only_crossref["sources"], ["crossref"])
        self.assertEqual(only_crossref["dedupeStatus"], "new")

        stats_output = self.runner.run("统计汇总", [deduped], node_outputs)[0]
        self.assertEqual(stats_output["status"], "completed")
        self.assertEqual(
            stats_output["stats"],
            {
                "totalHits": 150,
                "fetchedCount": 11,
                "dedupedCount": 3,
                "uniqueCount": 8,
                "newCount": 8,
                "existingMatchCount": 0,
                "doiConflictCount": 1,
                "missingAbstractCount": 2,
                "enrichedAbstractCount": 0,
                "screenableCount": 6,
                "failedSources": [],
            },
        )

        final_output = self.runner.run("输出人工确认提示", [stats_output], node_outputs)[0]
        self.assertEqual(final_output["stage"], "人工确认前候选预览")
        self.assertEqual(final_output["status"], "completed")
        self.assertEqual(final_output["stats"], stats_output["stats"])
        self.assertEqual(len(final_output["candidates"]), 8)
        self.assertEqual(final_output["safety"], {
            "manualConfirmationRequired": True,
            "autoImported": False,
            "autoLlmCalled": False,
            "projectMutated": False,
            "paidLlmCalled": False,
            "restrictedFulltextDownloaded": False,
        })
        self.assertIn("不会自动导入", final_output["confirmationPrompt"])
        self.assertIn("付费 LLM", final_output["confirmationPrompt"])
        self.assertIn("共命中 150 条", final_output["confirmationPrompt"])
        self.assertIn("唯一候选 8 条", final_output["confirmationPrompt"])
        self.assertIn("缺摘要 2 条", final_output["confirmationPrompt"])
        self.assertGreaterEqual(len(final_output["nextSteps"]), 3)
        preview = final_output["workbenchGuidance"]["requestPreview"]
        self.assertEqual(preview["query"], "test query")
        self.assertEqual(preview["queryZh"], "测试检索")
        self.assertEqual(preview["sources"], ["openalex", "crossref"])
        self.assertEqual(preview["limitPerSource"], 10)
        self.assertEqual(preview["yearFrom"], 2018)
        self.assertEqual(preview["yearTo"], 2026)
        self.assertIs(preview["enrichMissingAbstracts"], False)
        self.assertIs(preview["hasRisText"], True)
        # RIS raw text must never leak into outputs.
        self.assertNotIn("PRIVATE RIS SHOULD NOT LEAK", json.dumps(final_output, ensure_ascii=False))

    def test_partial_failed_sources_and_single_source(self) -> None:
        validated = self.validate()
        failed_oa = self.runner.run(
            "清洗 OpenAlex 文献",
            [{"error": "Request failed with status code 429"}],
            {"校验检索参数": [validated]},
        )[0]
        completed_cr = self.runner.run(
            "清洗 Crossref 文献",
            [
                {
                    "body": {
                        "message": {
                            "total-results": 5,
                            "items": [
                                {
                                    "title": ["Only Crossref Hit"],
                                    "DOI": "10.1000/only",
                                    "author": [],
                                    "issued": {"date-parts": [[2022]]},
                                    "container-title": ["J"],
                                    "abstract": "<jats:p>abs</jats:p>",
                                }
                            ],
                        }
                    },
                    "headers": {},
                    "statusCode": 200,
                }
            ],
            {"校验检索参数": [validated]},
        )[0]

        deduped = self.runner.run(
            "合并与严格去重",
            [completed_cr, failed_oa],
            {"校验检索参数": [validated]},
        )[0]
        self.assertEqual([r["source"] for r in deduped["sourceReports"]], ["openalex", "crossref"])
        self.assertEqual(deduped["sourceReports"][0]["status"], "failed")
        self.assertEqual(deduped["sourceReports"][0]["errorCode"], "OPENALEX_REQUEST_FAILED")
        self.assertEqual(deduped["sourceReports"][1]["status"], "completed")

        stats_output = self.runner.run("统计汇总", [deduped], {"校验检索参数": [validated]})[0]
        self.assertEqual(stats_output["status"], "partial")
        self.assertEqual(stats_output["stats"]["failedSources"], ["openalex"])
        self.assertEqual(stats_output["stats"]["totalHits"], 5)
        self.assertEqual(stats_output["stats"]["fetchedCount"], 1)
        self.assertEqual(stats_output["stats"]["uniqueCount"], 1)
        self.assertEqual(stats_output["stats"]["missingAbstractCount"], 0)
        self.assertEqual(stats_output["stats"]["screenableCount"], 1)

        final_output = self.runner.run("输出人工确认提示", [stats_output], {"校验检索参数": [validated]})[0]
        self.assertIn("失败来源：openalex", final_output["confirmationPrompt"])
        self.assertEqual(final_output["status"], "partial")

        both_failed_deduped = self.runner.run(
            "合并与严格去重",
            [failed_oa, {"source": "crossref", "status": "failed", "query": validated["query"], "limit": 10, "totalHits": 0, "fetchedCount": 0, "errorCode": "CROSSREF_REQUEST_FAILED", "errorMessage": "timeout", "candidates": []}],
            {"校验检索参数": [validated]},
        )[0]
        both_failed_stats = self.runner.run("统计汇总", [both_failed_deduped], {"校验检索参数": [validated]})[0]
        self.assertEqual(both_failed_stats["status"], "failed")
        self.assertEqual(both_failed_stats["stats"]["failedSources"], ["openalex", "crossref"])
        self.assertEqual(both_failed_stats["stats"]["uniqueCount"], 0)
        self.assertEqual(both_failed_stats["stats"]["screenableCount"], 0)

        single_source_deduped = self.runner.run(
            "合并与严格去重",
            [completed_cr],
            {"校验检索参数": [validated]},
        )[0]
        self.assertEqual(len(single_source_deduped["sourceReports"]), 1)
        single_stats = self.runner.run("统计汇总", [single_source_deduped], {"校验检索参数": [validated]})[0]
        self.assertEqual(single_stats["status"], "completed")
        self.assertEqual(single_stats["stats"]["failedSources"], [])

    def test_dedupe_nfkc_whitespace_and_empty_title_rules(self) -> None:
        validated = self.validate()
        oa_report = {
            "source": "openalex",
            "status": "completed",
            "query": validated["query"],
            "limit": 10,
            "totalHits": 10,
            "fetchedCount": 4,
            "errorCode": None,
            "errorMessage": None,
            "nextCursor": None,
            "rateLimitRemaining": None,
            "retrievedAt": validated["retrievedAt"],
            "candidates": [
                {
                    "candidateId": "0" * 32,
                    "title": "ＭＥＭＳ　Sensor",
                    "authors": "A",
                    "year": "2020",
                    "doi": "",
                    "abstractText": "full width title",
                    "journal": "J1",
                    "sourceDatabase": "openalex",
                    "sources": ["openalex"],
                    "sourceUrl": "",
                    "retrievedAt": validated["retrievedAt"],
                    "batchId": validated["batchId"],
                    "rawQuery": validated["query"],
                    "sourceMap": {"openalex": {"externalId": "oa1"}},
                    "dedupeStatus": "new",
                },
                {
                    "candidateId": "1" * 32,
                    "title": "",
                    "authors": "",
                    "year": "2020",
                    "doi": "",
                    "abstractText": "",
                    "journal": "",
                    "sourceDatabase": "openalex",
                    "sources": ["openalex"],
                    "sourceUrl": "",
                    "retrievedAt": validated["retrievedAt"],
                    "batchId": validated["batchId"],
                    "rawQuery": validated["query"],
                    "sourceMap": {"openalex": {"externalId": "oa2"}},
                    "dedupeStatus": "new",
                },
                {
                    "candidateId": "2" * 32,
                    "title": "",
                    "authors": "",
                    "year": "2020",
                    "doi": "",
                    "abstractText": "",
                    "journal": "",
                    "sourceDatabase": "openalex",
                    "sources": ["openalex"],
                    "sourceUrl": "",
                    "retrievedAt": validated["retrievedAt"],
                    "batchId": validated["batchId"],
                    "rawQuery": validated["query"],
                    "sourceMap": {"openalex": {"externalId": "oa3"}},
                    "dedupeStatus": "new",
                },
                {
                    "candidateId": "3" * 32,
                    "title": "DOI Wins",
                    "authors": "",
                    "year": "2019",
                    "doi": "10.1000/title-oa",
                    "abstractText": "oa abs",
                    "journal": "",
                    "sourceDatabase": "openalex",
                    "sources": ["openalex"],
                    "sourceUrl": "",
                    "retrievedAt": validated["retrievedAt"],
                    "batchId": validated["batchId"],
                    "rawQuery": validated["query"],
                    "sourceMap": {"openalex": {"externalId": "oa4"}},
                    "dedupeStatus": "new",
                },
            ],
        }
        cr_report = {
            "source": "crossref",
            "status": "completed",
            "query": validated["query"],
            "limit": 10,
            "totalHits": 10,
            "fetchedCount": 2,
            "errorCode": None,
            "errorMessage": None,
            "nextCursor": None,
            "rateLimitRemaining": None,
            "retrievedAt": validated["retrievedAt"],
            "candidates": [
                {
                    "candidateId": "4" * 32,
                    "title": "MEMS Sensor",
                    "authors": "B",
                    "year": "2020",
                    "doi": "",
                    "abstractText": "",
                    "journal": "J2",
                    "sourceDatabase": "crossref",
                    "sources": ["crossref"],
                    "sourceUrl": "",
                    "retrievedAt": validated["retrievedAt"],
                    "batchId": validated["batchId"],
                    "rawQuery": validated["query"],
                    "sourceMap": {"crossref": {"externalId": "cr1"}},
                    "dedupeStatus": "new",
                },
                {
                    "candidateId": "5" * 32,
                    "title": "Different Title",
                    "authors": "C",
                    "year": "2025",
                    "doi": "https://doi.org/10.1000/TITLE-OA",
                    "abstractText": "crossref abs",
                    "journal": "J3",
                    "sourceDatabase": "crossref",
                    "sources": ["crossref"],
                    "sourceUrl": "",
                    "retrievedAt": validated["retrievedAt"],
                    "batchId": validated["batchId"],
                    "rawQuery": validated["query"],
                    "sourceMap": {"crossref": {"externalId": "cr2"}},
                    "dedupeStatus": "new",
                },
            ],
        }
        deduped = self.runner.run(
            "合并与严格去重",
            [oa_report, cr_report],
            {"校验检索参数": [validated]},
        )[0]
        candidates = deduped["candidates"]
        # NFKC + whitespace collapsed: full-width "ＭＥＭＳ Sensor" merges with "MEMS Sensor".
        mems = [c for c in candidates if unicodedata.normalize("NFKC", c["title"]).lower() == "mems sensor"]
        self.assertEqual(len(mems), 1)
        self.assertEqual(mems[0]["sources"], ["openalex", "crossref"])
        self.assertEqual(mems[0]["dedupeStatus"], "merged_in_batch")

        # Empty titles with no DOI are never merged even when year matches.
        empty_titles = [c for c in candidates if c["title"] == ""]
        self.assertEqual(len(empty_titles), 2)

        # Same normalized DOI merges even when titles and years differ.
        doi_candidates = [c for c in candidates if c["doi"] == "10.1000/title-oa"]
        self.assertEqual(len(doi_candidates), 1)
        self.assertEqual(doi_candidates[0]["sources"], ["openalex", "crossref"])
        self.assertEqual(doi_candidates[0]["title"], "DOI Wins")
        self.assertEqual(doi_candidates[0]["abstractText"], "oa abs")


class TestSearchDocumentation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = DOC_PATH.read_text(encoding="utf-8") if DOC_PATH.exists() else ""
        cls.lower = cls.text.lower()

    def test_doc_exists_and_covers_setup_commands(self) -> None:
        self.assertTrue(DOC_PATH.exists(), "docs/n8n-search-setup.md must exist")
        self.assertGreater(len(self.text), 2000)
        for required in (
            "workflows/02-paper-search.json",
            "N8N_USER_FOLDER",
            ".n8n-data",
            ".n8n-runtime",
            "import:workflow",
            "rfP1SearchWf0002",
            "n8n execute",
            "Test workflow",
        ):
            self.assertIn(required, self.text)

    def test_doc_covers_parameters(self) -> None:
        for parameter in (
            "workbenchUrl",
            "projectId",
            "query",
            "queryZh",
            "limitPerSource",
            "yearFrom",
            "yearTo",
            "sources",
            "enrichMissingAbstracts",
            "risText",
        ):
            self.assertIn(parameter, self.text)
        self.assertIn("REPLACE_WITH_PROJECT_ID", self.text)
        self.assertIn("1..50", self.text)

    def test_doc_covers_fault_tolerance_retry_and_n8n_pitfall(self) -> None:
        for required in (
            "retryOnFail",
            "maxTries",
            "waitBetweenTries",
            "continueRegularOutput",
            "2.50.18",
            "HTTP 200",
            "$env",
            "onError",
            "partial",
            "failedSources",
        ):
            self.assertIn(required, self.text)
        self.assertIn("error", self.lower)

    def test_doc_covers_cleaning_dedupe_stats_rules(self) -> None:
        for required in (
            "abstract_inverted_index",
            "JATS",
            "doi_conflict_kept",
            "DOI",
            "reference_key",
            "totalHits",
            "fetchedCount",
            "dedupedCount",
            "uniqueCount",
            "missingAbstractCount",
            "screenableCount",
            "failedSources",
            "sourceMap",
        ):
            self.assertIn(required, self.text)

    def test_doc_covers_workbench_integration_and_privacy(self) -> None:
        for required in (
            "POST /api/search/run",
            "GET /api/search/runs",
            "/api/search/runs/{runId}/import",
            "revision",
            "人工确认",
            "不自动",
            "受限全文",
            "付费 LLM",
            "限流",
            "隐私",
        ):
            self.assertIn(required, self.text)
        self.assertTrue(any(term in self.text for term in ("私人项目", "私人研究资料", "隐私")))
        self.assertIn("python3 -m unittest tests/test_search_workflow.py -v", self.text)


if __name__ == "__main__":
    unittest.main()
