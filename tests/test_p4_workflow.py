"""Static checks, Node.js offline logic tests, and real n8n import tests for P4 workflow 07.

Covers workflows/07-fulltext-sync.json (rfP4FulltextWf007):
- JSON validity, unique fixed workflow ID, webhook path, Chinese node names/notes, canvas layout
- No hardcoded secrets, real tokens, local paths, or fulltext/path payload pass-through
- All HTTP Request v4.2 nodes: retryOnFail=false, onError=continueRegularOutput, env-only token
- Real jsCode of every Code node executed offline in Node.js: 401/400, cancellation, empty list,
  mixed succeeded/failed/manual_required, duplicate-callback idempotency, finalize failure fallback,
  compact nine-field response
- workflows/01..06 unchanged by SHA-256
- Isolated real n8n 2.50.18 import test
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = ROOT / "workflows" / "07-fulltext-sync.json"
N8N_BIN = ROOT / ".n8n-runtime" / "node_modules" / ".bin" / "n8n"

EXISTING_WORKFLOW_HASHES = {
    "workflows/01-screening.json": "e4bac2ce1acc688f842879bb1a5ea399336e749e150814f562f69dbedb4fdfa7",
    "workflows/01b-screening-webhook.json": "875918ae9719b7c9f1222bf001f43c9d90e32bbb0487833787e524bd7eb00828",
    "workflows/02-paper-search.json": "375c11a7e0acb1fbd9d8b8b8525ed4f5543d36b324614a64e75cfec5f6694338",
    "workflows/03-index.json": "8742f46cf5c059f2e4cb2bc0403c3492a002e8c00b2cbd9ba650fe8db18167df",
    "workflows/04-rag-query.json": "ba23d20223990e9b1505f49392bb8268484b64fa4034f3b26a684ef8e67d8249",
    "workflows/05-paper-extraction.json": "9749cbca6fe0dbed1d9c86c7ab6875c29d3fe11448df3535223841124ece8faf",
    "workflows/06-paper-comparison.json": "39811ee4287b3cddf21b3356cc683fb729185fc8599dba26d5769a02696a11fa",
}

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HEX32_LITERAL_RE = re.compile(r"\b[0-9a-f]{32}\b")
URL_RE = re.compile(r"https?://[^\s'\"`)]+")
SECRET_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")

JOB_ID = "a" * 32
PROJECT_ID = "b" * 32
ITEM_A = "1" * 32
ITEM_B = "2" * 32
ITEM_C = "3" * 32
ITEM_D = "4" * 32
VALID_BACKEND = "http://127.0.0.1:8765"
VALID_TOKEN = "rf_test_token_" + "P" * 24

RESPONSE_KEYS = {
    "jobId",
    "projectId",
    "status",
    "processedItems",
    "succeededItems",
    "failedItems",
    "manualRequiredItems",
    "indexStatus",
    "warningsCount",
}
ERROR_RESPONSE_KEYS = {"allowed", "statusCode", "errorCode", "reason", "jobId", "projectId", "triggerType", "backendUrl"}

FORBIDDEN_JS_APIS = ["require(", "fetch(", "console.", "eval(", "process."]


def load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    return {node["name"]: node for node in workflow["nodes"]}


def run_js_node(
    js_code: str,
    *,
    mode: str,
    items: list[dict],
    env: dict | None = None,
    block_env: bool = False,
    refs: dict | None = None,
) -> list:
    """Execute a Code node's real jsCode in Node.js with mocked n8n helpers."""
    payload = {
        "jsCode": js_code,
        "mode": mode,
        "items": items,
        "env": env if env is not None else {},
        "blockEnv": block_env,
        "refs": refs or {},
    }
    runner = r"""
const input = JSON.parse(process.argv[1]);
const refs = input.refs || {};
function wrapRef(ref) {
  if (ref && typeof ref === 'object' && Object.prototype.hasOwnProperty.call(ref, '__item')) {
    const obj = ref.__item;
    return { item: { json: obj }, first: () => ({ json: obj }) };
  }
  return { item: { json: ref }, first: () => ({ json: ref }) };
}
const mock$ = (name) => {
  if (!Object.prototype.hasOwnProperty.call(refs, name)) {
    throw new Error('unexpected node reference: ' + name);
  }
  return wrapRef(refs[name]);
};
const env = input.blockEnv
  ? new Proxy({}, { get() { throw new Error('env access blocked'); } })
  : input.env;
const inputItems = input.items.map((json) => ({ json }));
const firstItem = inputItems[0] || { json: {} };
const mockInput = {
  first: () => firstItem,
  all: () => inputItems,
  item: firstItem,
};
const fn = new Function('$input', '$', '$env', '$json', input.jsCode);
function toJson(value) {
  if (value && typeof value === 'object' && !Array.isArray(value) && Number.isInteger(value.json)) {
    return value;
  }
  if (value && typeof value === 'object' && value.json !== undefined) {
    return value.json;
  }
  return value;
}
let output;
if (input.mode === 'runOnceForEachItem') {
  output = inputItems.map((entry) => toJson(fn(mockInput, mock$, env, entry.json)));
} else {
  const raw = fn(mockInput, mock$, env, firstItem.json);
  if (Array.isArray(raw)) {
    output = raw.map(toJson);
  } else if (raw === undefined) {
    output = [];
  } else {
    output = [toJson(raw)];
  }
}
process.stdout.write(JSON.stringify(output));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node.js execution failed: {proc.stderr}")
    return json.loads(proc.stdout)


def assert_no_sentinels(testcase: unittest.TestCase, payload: object, sentinels: list[str]) -> None:
    serialized = json.dumps(payload, ensure_ascii=False)
    for sentinel in sentinels:
        testcase.assertNotIn(sentinel, serialized, f"Sensitive sentinel leaked: {sentinel}")


class FulltextWorkflowStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = load_workflow()
        self.raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.nodes = node_map(self.workflow)
        self.functional = [n for n in self.workflow["nodes"] if n["type"] != "n8n-nodes-base.stickyNote"]
        self.stickies = [n for n in self.workflow["nodes"] if n["type"] == "n8n-nodes-base.stickyNote"]

    def test_json_structure_fixed_unique_id_and_inactive(self) -> None:
        self.assertEqual(self.workflow["id"], "rfP4FulltextWf007")
        self.assertFalse(self.workflow["active"])
        self.assertEqual(self.workflow["settings"].get("executionOrder"), "v1")
        self.assertEqual(self.workflow["pinData"], {})
        self.assertEqual(self.workflow["tags"], [])
        self.assertEqual(self.workflow["meta"].get("instanceId"), "researchflow-local-template")
        uuid.UUID(self.workflow["versionId"])
        self.assertTrue(CJK_RE.search(self.workflow["name"]))

        workflow_ids: list[str] = []
        for path in sorted((ROOT / "workflows").glob("*.json")):
            workflow_id = load_workflow_file(path).get("id")
            if isinstance(workflow_id, str) and workflow_id:
                workflow_ids.append(workflow_id)
        self.assertEqual(len(workflow_ids), len(set(workflow_ids)), "Workflow IDs must be unique across workflows")
        self.assertIn("rfP4FulltextWf007", workflow_ids)
        self.assertEqual(workflow_ids.count("rfP4FulltextWf007"), 1)

    def test_webhook_and_response_contract(self) -> None:
        webhook = self.nodes["Webhook 触发"]
        self.assertEqual(webhook["type"], "n8n-nodes-base.webhook")
        self.assertEqual(webhook["typeVersion"], 2)
        self.assertEqual(webhook["parameters"]["httpMethod"], "POST")
        self.assertEqual(webhook["parameters"]["path"], "researchflow-fulltext-sync")
        self.assertEqual(webhook["parameters"]["responseMode"], "responseNode")
        uuid.UUID(webhook["webhookId"])

        error_resp = self.nodes["返回鉴权或参数错误"]
        self.assertEqual(error_resp["type"], "n8n-nodes-base.respondToWebhook")
        self.assertEqual(error_resp["parameters"]["respondWith"], "json")
        self.assertIn("$json.statusCode", error_resp["parameters"]["options"]["responseCode"])
        for token in ["accepted", "errorCode", "reason"]:
            self.assertIn(token, error_resp["parameters"]["responseBody"])
        self.assertNotIn("RESEARCHFLOW_WEBHOOK_TOKEN", error_resp["parameters"]["responseBody"])

        ok_resp = self.nodes["返回精简响应"]
        self.assertEqual(ok_resp["parameters"]["respondWith"], "json")
        self.assertIn("$json.response", ok_resp["parameters"]["responseBody"])
        self.assertIn("$json.httpStatus", ok_resp["parameters"]["options"]["responseCode"])
        self.assertNotIn("RESEARCHFLOW_WEBHOOK_TOKEN", ok_resp["parameters"]["responseBody"])

    def test_security_and_privacy_redlines(self) -> None:
        lower = self.raw_text.lower()
        self.assertIsNone(SECRET_KEY_RE.search(self.raw_text), "Found potential API key")
        self.assertIsNone(HEX32_LITERAL_RE.search(self.raw_text), "Found hardcoded 32-hex literal")
        self.assertNotIn("/users/", lower)
        self.assertNotIn("/home/", lower)
        self.assertNotIn("sqlite", lower)
        for forbidden in [
            "pdfbase64",
            "base64",
            "textcontent",
            "filecontent",
            "fulltextcontent",
            "fulltextbody",
            "rawtext",
            "documenttext",
            "apikey",
            "api_key",
            "zoterokey",
            "writetoken",
            "write_token",
            "error_message",
        ]:
            self.assertNotIn(forbidden, lower, f"Forbidden field/token in workflow: {forbidden}")
        self.assertNotRegex(
            self.raw_text,
            r"RESEARCHFLOW_WEBHOOK_TOKEN\s*[:=]\s*['\"](?!\$env)",
            "Hardcoded webhook token in workflow",
        )
        urls = URL_RE.findall(self.raw_text)
        self.assertGreater(len(urls), 0)
        for url in urls:
            self.assertTrue(
                url.startswith("http://127.0.0.1") or url.startswith("http://localhost"),
                f"Non-loopback URL in workflow: {url}",
            )

    def test_http_nodes_hardening_and_id_only_requests(self) -> None:
        http_expected = {
            "读取全文同步任务": "GET",
            "调用单条全文同步接口": "POST",
            "调用任务收尾汇总接口": "POST",
        }
        http_nodes = [n for n in self.functional if n["type"] == "n8n-nodes-base.httpRequest"]
        self.assertEqual({n["name"] for n in http_nodes}, set(http_expected))
        for node in http_nodes:
            self.assertEqual(node["typeVersion"], 4.2, node["name"])
            self.assertIs(node.get("retryOnFail"), False, f"retryOnFail must be false: {node['name']}")
            self.assertEqual(node.get("onError"), "continueRegularOutput", node["name"])
            self.assertIs(node["parameters"].get("sendHeaders"), True, node["name"])
            headers = {
                p.get("name"): p.get("value")
                for p in node["parameters"].get("headerParameters", {}).get("parameters", [])
            }
            self.assertEqual(
                headers,
                {"X-ResearchFlow-Token": "={{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}"},
                f"Token must come from env only: {node['name']}",
            )
            self.assertEqual(node["parameters"]["method"], http_expected[node["name"]])
            self.assertNotIn("http://", node["parameters"]["url"], f"Hardcoded URL: {node['name']}")
            for token in ["backendUrl", "/api/fulltext/jobs/"]:
                self.assertIn(token, node["parameters"]["url"], node["name"])
        for node in self.functional:
            self.assertIsNot(node.get("retryOnFail"), True, f"retryOnFail=true on node: {node['name']}")

        read_task = self.nodes["读取全文同步任务"]
        for token in ["$json.jobId", "projectId", "$json.projectId"]:
            self.assertIn(token, read_task["parameters"]["url"])
        self.assertEqual(read_task["parameters"]["options"]["timeout"], 30000)

        process = self.nodes["调用单条全文同步接口"]
        for token in ["/items/", "$json.itemId", "/process"]:
            self.assertIn(token, process["parameters"]["url"])
        self.assertEqual(
            process["parameters"]["jsonBody"],
            "={{ JSON.stringify({ projectId: $json.projectId }) }}",
        )
        self.assertEqual(process["parameters"]["options"]["timeout"], 120000)

        finalize = self.nodes["调用任务收尾汇总接口"]
        self.assertIn("/finalize", finalize["parameters"]["url"])
        self.assertEqual(
            finalize["parameters"]["jsonBody"],
            "={{ JSON.stringify({ projectId: $json.projectId }) }}",
        )
        self.assertEqual(finalize["parameters"]["options"]["timeout"], 180000)
        for node in [process, finalize]:
            body = node["parameters"]["jsonBody"]
            for forbidden in ["fulltext", "fullText", "path", "pdf", "doi", "zotero", "apiKey", "token", "secret"]:
                self.assertNotIn(forbidden, body, node["name"])

    def test_all_nodes_chinese_notes_ids_canvas_and_connections(self) -> None:
        expected = {
            "Webhook 触发": ("n8n-nodes-base.webhook", 2),
            "鉴权与参数校验": ("n8n-nodes-base.code", 2),
            "是否通过鉴权与校验": ("n8n-nodes-base.if", 2.2),
            "返回鉴权或参数错误": ("n8n-nodes-base.respondToWebhook", 1.5),
            "读取全文同步任务": ("n8n-nodes-base.httpRequest", 4.2),
            "解析任务状态与待处理项": ("n8n-nodes-base.code", 2),
            "是否已取消或读取失败": ("n8n-nodes-base.if", 2.2),
            "是否有待处理项": ("n8n-nodes-base.if", 2.2),
            "拆分待处理项ID": ("n8n-nodes-base.code", 2),
            "逐项同步循环": ("n8n-nodes-base.splitInBatches", 3),
            "调用单条全文同步接口": ("n8n-nodes-base.httpRequest", 4.2),
            "整理单条同步结果": ("n8n-nodes-base.code", 2),
            "是否单条同步成功": ("n8n-nodes-base.if", 2.2),
            "记录单条成功": ("n8n-nodes-base.code", 2),
            "是否需人工处理": ("n8n-nodes-base.if", 2.2),
            "记录单条需人工": ("n8n-nodes-base.code", 2),
            "记录单条失败": ("n8n-nodes-base.code", 2),
            "汇总循环计数并准备收尾": ("n8n-nodes-base.code", 2),
            "调用任务收尾汇总接口": ("n8n-nodes-base.httpRequest", 4.2),
            "解析收尾结果": ("n8n-nodes-base.code", 2),
            "汇总全文同步结果": ("n8n-nodes-base.code", 2),
            "返回精简响应": ("n8n-nodes-base.respondToWebhook", 1.5),
        }
        self.assertEqual(len(self.functional), len(expected))
        self.assertGreaterEqual(len(self.stickies), 4)
        seen_ids: set[str] = set()
        for node in self.workflow["nodes"]:
            self.assertNotIn(node["id"], seen_ids, f"Duplicate node id: {node['id']}")
            seen_ids.add(node["id"])
            uuid.UUID(node["id"])
            self.assertTrue(CJK_RE.search(node["name"]), f"Node name must be Chinese: {node['name']}")
            if node["type"] != "n8n-nodes-base.stickyNote":
                self.assertTrue(node.get("notes", "").strip(), f"Missing notes: {node['name']}")
                self.assertTrue(CJK_RE.search(node["notes"]), f"Notes must be Chinese: {node['name']}")
            if node["type"] == "n8n-nodes-base.webhook":
                uuid.UUID(node["webhookId"])
            if node["type"] == "n8n-nodes-base.code":
                code = node["parameters"]["jsCode"]
                self.assertIn(node["parameters"].get("mode"), ["runOnceForAllItems", "runOnceForEachItem"])
                for forbidden in FORBIDDEN_JS_APIS:
                    self.assertNotIn(forbidden, code, f"Forbidden JS API in {node['name']}: {forbidden}")
        for name, (node_type, version) in expected.items():
            self.assertIn(name, self.nodes, f"Missing node: {name}")
            self.assertEqual(self.nodes[name]["type"], node_type, name)
            self.assertEqual(self.nodes[name]["typeVersion"], version, name)

        self.assertEqual(self.nodes["逐项同步循环"]["parameters"]["batchSize"], 1)

        # Canvas: functional nodes do not overlap; stickies are disjoint and below the stage headers.
        for i, a in enumerate(self.functional):
            ax, ay = a["position"]
            for b in self.functional[i + 1 :]:
                bx, by = b["position"]
                self.assertFalse(
                    abs(ax - bx) < 180 and abs(ay - by) < 110,
                    f"Functional nodes overlap: {a['name']} / {b['name']}",
                )
        for i, a in enumerate(self.stickies):
            ax, ay = a["position"]
            aw, ah = a["parameters"]["width"], a["parameters"]["height"]
            self.assertLess(ay, 0)
            for b in self.stickies[i + 1 :]:
                bx, by = b["position"]
                bw, bh = b["parameters"]["width"], b["parameters"]["height"]
                disjoint = ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay
                self.assertTrue(disjoint, f"Sticky notes overlap: {a['name']} / {b['name']}")
        for node in self.functional:
            self.assertGreaterEqual(node["position"][1], 300, f"Functional node should be below notes: {node['name']}")

        # Connections: valid, reachable from webhook, stickies never wired, loop/failure branches exact.
        conns = self.workflow["connections"]
        names = set(self.nodes)
        for source, outputs in conns.items():
            self.assertIn(source, names, f"Dangling source: {source}")
            for output_list in outputs.get("main", []):
                for edge in output_list:
                    self.assertIn(edge["node"], names, f"Dangling target: {edge['node']}")
                    self.assertEqual(edge["type"], "main")
        reachable: set[str] = set()
        stack = ["Webhook 触发"]
        while stack:
            current = stack.pop()
            if current in reachable or current not in names:
                continue
            reachable.add(current)
            for output_list in conns.get(current, {}).get("main", []):
                for edge in output_list:
                    stack.append(edge["node"])
        self.assertEqual(reachable, {n["name"] for n in self.functional}, "Unreachable/orphan functional nodes")
        for sticky in self.stickies:
            self.assertNotIn(sticky["name"], conns, "Sticky note must not be wired")

        def targets(name: str, index: int) -> list[str]:
            outputs = conns.get(name, {}).get("main", [])
            if index >= len(outputs):
                return []
            return [edge["node"] for edge in outputs[index]]

        self.assertEqual(targets("是否通过鉴权与校验", 0), ["读取全文同步任务"])
        self.assertEqual(targets("是否通过鉴权与校验", 1), ["返回鉴权或参数错误"])
        self.assertEqual(targets("解析任务状态与待处理项", 0), ["是否已取消或读取失败"])
        self.assertEqual(targets("是否已取消或读取失败", 0), ["汇总全文同步结果"])
        self.assertEqual(targets("是否已取消或读取失败", 1), ["是否有待处理项"])
        self.assertEqual(targets("是否有待处理项", 0), ["拆分待处理项ID"])
        self.assertEqual(targets("是否有待处理项", 1), ["汇总循环计数并准备收尾"])
        self.assertEqual(targets("拆分待处理项ID", 0), ["逐项同步循环"])
        self.assertEqual(targets("逐项同步循环", 0), ["汇总循环计数并准备收尾"])
        self.assertEqual(targets("逐项同步循环", 1), ["调用单条全文同步接口"])
        self.assertEqual(targets("调用单条全文同步接口", 0), ["整理单条同步结果"])
        self.assertEqual(targets("整理单条同步结果", 0), ["是否单条同步成功"])
        self.assertEqual(targets("是否单条同步成功", 0), ["记录单条成功"])
        self.assertEqual(targets("是否单条同步成功", 1), ["是否需人工处理"])
        self.assertEqual(targets("是否需人工处理", 0), ["记录单条需人工"])
        self.assertEqual(targets("是否需人工处理", 1), ["记录单条失败"])
        for record in ["记录单条成功", "记录单条需人工", "记录单条失败"]:
            self.assertEqual(targets(record, 0), ["逐项同步循环"], f"{record} must loop back without retry")
        self.assertEqual(targets("汇总循环计数并准备收尾", 0), ["调用任务收尾汇总接口"])
        self.assertEqual(targets("调用任务收尾汇总接口", 0), ["解析收尾结果"])
        self.assertEqual(targets("解析收尾结果", 0), ["汇总全文同步结果"])
        self.assertEqual(targets("汇总全文同步结果", 0), ["返回精简响应"])

    def test_existing_workflows_01_to_06_unchanged(self) -> None:
        for relative_path, expected_hash in EXISTING_WORKFLOW_HASHES.items():
            path = ROOT / relative_path
            self.assertTrue(path.is_file(), f"Missing existing workflow: {relative_path}")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(actual, expected_hash, f"Existing workflow was modified: {relative_path}")


def load_workflow_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class FulltextWorkflowNodeLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = load_workflow()
        cls.nodes = node_map(cls.workflow)
        cls.code = {name: node["parameters"]["jsCode"] for name, node in cls.nodes.items() if node["type"] == "n8n-nodes-base.code"}
        cls.mode = {name: node["parameters"]["mode"] for name, node in cls.nodes.items() if node["type"] == "n8n-nodes-base.code"}

    def auth(self, body: object, headers: dict | None = None, env: dict | None = None, block_env: bool = False) -> dict:
        base_env = {"RESEARCHFLOW_WEBHOOK_TOKEN": VALID_TOKEN}
        if env is not None:
            base_env.update(env)
        if headers is None:
            headers = {"x-researchflow-token": VALID_TOKEN}
        output = run_js_node(
            self.code["鉴权与参数校验"],
            mode=self.mode["鉴权与参数校验"],
            items=[{"headers": headers, "body": body}],
            env=base_env,
            block_env=block_env,
        )
        self.assertEqual(len(output), 1)
        return output[0]

    def parse(self, response: dict, auth: dict | None = None) -> dict:
        auth_payload = auth or {"jobId": JOB_ID, "projectId": PROJECT_ID, "backendUrl": VALID_BACKEND, "triggerType": "manual"}
        output = run_js_node(
            self.code["解析任务状态与待处理项"],
            mode=self.mode["解析任务状态与待处理项"],
            items=[response],
            refs={"鉴权与参数校验": auth_payload},
        )
        self.assertEqual(len(output), 1)
        return output[0]

    def classify(self, response: dict, origin: dict | None = None) -> dict:
        origin_payload = origin if origin is not None else {"jobId": JOB_ID, "projectId": PROJECT_ID, "itemId": ITEM_A}
        output = run_js_node(
            self.code["整理单条同步结果"],
            mode=self.mode["整理单条同步结果"],
            items=[response],
            refs={"拆分待处理项ID": {"__item": origin_payload}},
        )
        self.assertEqual(len(output), 1)
        return output[0]

    def record(self, name: str, row: dict) -> dict:
        output = run_js_node(
            self.code[name],
            mode=self.mode[name],
            items=[row],
        )
        self.assertEqual(len(output), 1)
        return output[0]

    def aggregate(self, rows: list[dict], parse: dict, auth: dict | None = None) -> dict:
        auth_payload = auth or {"jobId": JOB_ID, "projectId": PROJECT_ID, "backendUrl": VALID_BACKEND}
        output = run_js_node(
            self.code["汇总循环计数并准备收尾"],
            mode=self.mode["汇总循环计数并准备收尾"],
            items=rows,
            refs={"解析任务状态与待处理项": parse, "鉴权与参数校验": auth_payload},
        )
        self.assertEqual(len(output), 1)
        return output[0]

    def parse_finalize(self, response: dict, pre: dict) -> dict:
        output = run_js_node(
            self.code["解析收尾结果"],
            mode=self.mode["解析收尾结果"],
            items=[response],
            refs={"汇总循环计数并准备收尾": pre},
        )
        self.assertEqual(len(output), 1)
        return output[0]

    def summary(self, item: dict, parse: dict | None = None) -> dict:
        refs = {}
        if parse is not None:
            refs["解析任务状态与待处理项"] = parse
        output = run_js_node(
            self.code["汇总全文同步结果"],
            mode=self.mode["汇总全文同步结果"],
            items=[item],
            refs=refs,
        )
        self.assertEqual(len(output), 1)
        return output[0]

    def execute_chain(
        self,
        *,
        body: dict,
        token: str = VALID_TOKEN,
        env: dict | None = None,
        get_response: dict | None = None,
        process_responses: dict[str, dict] | None = None,
        finalize_response: dict | None = None,
    ) -> dict:
        """Simulate the n8n graph in Python using each node's real Node.js jsCode."""
        headers = {"X-ResearchFlow-Token": token}
        auth = self.auth(body, headers=headers, env=env)
        calls: list[dict] = []
        if not auth["allowed"]:
            return {
                "httpStatus": auth["statusCode"],
                "body": {"accepted": False, "errorCode": auth["errorCode"], "reason": auth["reason"]},
                "calls": calls,
                "auth": auth,
            }
        calls.append({"node": "读取全文同步任务", "jobId": auth["jobId"], "projectId": auth["projectId"]})
        parsed = self.parse(get_response or {}, auth)
        if parsed["canceled"] or parsed["readFailed"]:
            result = self.summary(parsed, parsed)
            return {"httpStatus": result["httpStatus"], "body": result["response"], "calls": calls, "parse": parsed}

        rows: list[dict] = []
        if parsed["hasPending"]:
            split_output = run_js_node(
                self.code["拆分待处理项ID"],
                mode=self.mode["拆分待处理项ID"],
                items=[parsed],
                refs={"解析任务状态与待处理项": parsed},
            )
            self.assertEqual(len(split_output), parsed["pendingCount"])
            process_responses = process_responses or {}
            for item in split_output:
                calls.append({"node": "调用单条全文同步接口", **item})
                response = process_responses.get(item["itemId"], {"status": "failed", "errorCode": "UNEXPECTED"})
                classified = self.classify(response, origin=item)
                if classified["succeeded"]:
                    row = self.record("记录单条成功", classified)
                elif classified["manualRequired"]:
                    row = self.record("记录单条需人工", classified)
                else:
                    row = self.record("记录单条失败", classified)
                rows.append(row)

        pre = self.aggregate(rows, parsed, auth)
        calls.append({"node": "调用任务收尾汇总接口", "jobId": pre["jobId"], "projectId": pre["projectId"]})
        normalized = self.parse_finalize(finalize_response or {}, pre)
        result = self.summary(normalized, parsed)
        return {
            "httpStatus": result["httpStatus"],
            "body": result["response"],
            "calls": calls,
            "parse": parsed,
            "pre": pre,
            "rows": rows,
        }


class AuthNodeTests(FulltextWorkflowNodeLogicTests):
    def test_valid_request_defaults_manual_and_loopback_backend(self) -> None:
        auth = self.auth({"jobId": JOB_ID, "projectId": PROJECT_ID})
        self.assertTrue(auth["allowed"])
        self.assertEqual(auth["statusCode"], 200)
        self.assertEqual(auth["jobId"], JOB_ID)
        self.assertEqual(auth["projectId"], PROJECT_ID)
        self.assertEqual(auth["triggerType"], "manual")
        self.assertEqual(auth["backendUrl"], VALID_BACKEND)

    def test_schedule_trigger_and_env_backend_precedence(self) -> None:
        auth = self.auth(
            {"jobId": JOB_ID, "projectId": PROJECT_ID, "triggerType": "schedule"},
            env={"RESEARCHFLOW_BACKEND_URL": "http://localhost:9000/"},
        )
        self.assertTrue(auth["allowed"])
        self.assertEqual(auth["triggerType"], "schedule")
        self.assertEqual(auth["backendUrl"], "http://localhost:9000")

        bad_env = self.auth(
            {"jobId": JOB_ID, "projectId": PROJECT_ID},
            env={"RESEARCHFLOW_BACKEND_URL": "https://evil.example"},
        )
        self.assertTrue(bad_env["allowed"])
        self.assertEqual(bad_env["backendUrl"], VALID_BACKEND)

        invalid_port = self.auth(
            {"jobId": JOB_ID, "projectId": PROJECT_ID},
            env={"RESEARCHFLOW_BACKEND_URL": "http://127.0.0.1:99999"},
        )
        self.assertTrue(invalid_port["allowed"])
        self.assertEqual(invalid_port["backendUrl"], VALID_BACKEND)

    def test_header_name_is_case_insensitive(self) -> None:
        auth = self.auth(
            {"jobId": JOB_ID, "projectId": PROJECT_ID},
            headers={"X-ResearchFlow-Token": VALID_TOKEN},
        )
        self.assertTrue(auth["allowed"])

    def test_auth_failures_return_401_without_token_echo(self) -> None:
        wrong = "rf_wrong_token_" + "Q" * 20
        cases = [
            (
                self.auth(
                    {"jobId": JOB_ID, "projectId": PROJECT_ID},
                    headers={"x-researchflow-token": wrong},
                ),
                "invalid_token",
            ),
            (
                self.auth(
                    {"jobId": JOB_ID, "projectId": PROJECT_ID},
                    headers={},
                ),
                "missing_request_token",
            ),
            (
                self.auth(
                    {"jobId": JOB_ID, "projectId": PROJECT_ID},
                    env={"RESEARCHFLOW_WEBHOOK_TOKEN": ""},
                ),
                "missing_server_token",
            ),
            (
                self.auth(
                    {"jobId": JOB_ID, "projectId": PROJECT_ID},
                    env={"RESEARCHFLOW_WEBHOOK_TOKEN": "   "},
                ),
                "missing_server_token",
            ),
            (
                self.auth(
                    {"jobId": JOB_ID, "projectId": PROJECT_ID},
                    block_env=True,
                ),
                "env_access_blocked",
            ),
        ]
        for auth, reason in cases:
            self.assertFalse(auth["allowed"])
            self.assertEqual(auth["statusCode"], 401)
            self.assertEqual(auth["errorCode"], "UNAUTHORIZED")
            self.assertEqual(auth["reason"], reason)
            serialized = json.dumps(auth, ensure_ascii=False)
            self.assertNotIn(VALID_TOKEN, serialized)
            self.assertNotIn(wrong, serialized)
            self.assertEqual(set(auth), ERROR_RESPONSE_KEYS)

    def test_rejects_invalid_ids_and_trigger_type_with_400(self) -> None:
        cases = [
            ({"jobId": JOB_ID.upper(), "projectId": PROJECT_ID}, "invalid_job_id"),
            ({"jobId": "a" * 31, "projectId": PROJECT_ID}, "invalid_job_id"),
            ({"jobId": "g" * 32, "projectId": PROJECT_ID}, "invalid_job_id"),
            ({"projectId": PROJECT_ID}, "invalid_job_id"),
            ({"jobId": JOB_ID, "projectId": "b" * 31}, "invalid_project_id"),
            ({"jobId": JOB_ID, "projectId": "B" * 32}, "invalid_project_id"),
            ({"jobId": JOB_ID}, "invalid_project_id"),
            ({"jobId": JOB_ID, "projectId": PROJECT_ID, "triggerType": "cron"}, "invalid_trigger_type"),
            ({"jobId": JOB_ID, "projectId": PROJECT_ID, "triggerType": "MANUAL"}, "invalid_trigger_type"),
            ({"jobId": JOB_ID, "projectId": PROJECT_ID, "triggerType": 1}, "invalid_trigger_type"),
        ]
        for body, reason in cases:
            auth = self.auth(body)
            self.assertFalse(auth["allowed"], body)
            self.assertEqual(auth["statusCode"], 400)
            self.assertEqual(auth["errorCode"], "INVALID_REQUEST")
            self.assertEqual(auth["reason"], reason)
            self.assertEqual(set(auth), ERROR_RESPONSE_KEYS)

    def test_rejects_request_body_non_object(self) -> None:
        for body in [[], ["x"], "text", 12]:
            auth = self.auth(body)
            self.assertFalse(auth["allowed"])
            self.assertEqual(auth["statusCode"], 400)
            self.assertEqual(auth["reason"], "invalid_request_body")

    def test_rejects_any_path_fulltext_doi_or_secret_field(self) -> None:
        sentinel_values = {
            "filePath": "/Users/researcher/private/paper.pdf",
            "localPath": "/tmp/secret.pdf",
            "fullText": "PRIVATE_FULLTEXT_SENTINEL",
            "fulltext": "PRIVATE_FULLTEXT_SENTINEL",
            "content": "PRIVATE_CONTENT_SENTINEL",
            "pdf": "JVBERi0xLjQ=",
            "pdfBase64": "JVBERi0xLjQ=",
            "doi": "10.1000/private-doi",
            "metadata": "PRIVATE_METADATA_SENTINEL",
            "zoteroKey": "ZOTERO_WRITE_KEY_SENTINEL",
            "apiKey": "sk-private-sentinel-1234567890",
            "writeToken": "WRITE_TOKEN_SENTINEL",
            "token": "TOKEN_SENTINEL",
            "secret": "SECRET_SENTINEL",
            "unknown": "UNKNOWN_SENTINEL",
        }
        base = {"jobId": JOB_ID, "projectId": PROJECT_ID}
        for key, sentinel in sentinel_values.items():
            body = {**base, key: sentinel}
            auth = self.auth(body)
            self.assertFalse(auth["allowed"], key)
            self.assertEqual(auth["statusCode"], 400, key)
            self.assertEqual(auth["errorCode"], "INVALID_REQUEST", key)
            self.assertEqual(auth["reason"], "forbidden_request_fields", key)
            assert_no_sentinels(self, auth, [sentinel, "PRIVATE_", "ZOTERO_WRITE_KEY", "sk-private"])
            self.assertNotIn(key, json.dumps(auth, ensure_ascii=False))


class ParseNodeTests(FulltextWorkflowNodeLogicTests):
    def test_parses_pending_ids_counts_index_status_and_strips_extra_fields(self) -> None:
        parsed = self.parse(
            {
                "jobId": JOB_ID,
                "projectId": PROJECT_ID,
                "status": "pending",
                "pendingItemIds": [ITEM_A, ITEM_B, ITEM_A, "bad"],
                "processedItems": 2,
                "succeededItems": 1,
                "failedItems": 0,
                "manualRequiredItems": 0,
                "warningsCount": 3,
                "indexStatus": "not_requested",
                "fullText": "PRIVATE_FULLTEXT_SENTINEL",
                "filePath": "/Users/researcher/private/paper.pdf",
                "error_message": "PRIVATE_ERROR_SENTINEL",
                "zoteroWriteKey": "ZOTERO_WRITE_KEY_SENTINEL",
            }
        )
        self.assertEqual(parsed["pendingItemIds"], [ITEM_A, ITEM_B])
        self.assertEqual(parsed["pendingCount"], 2)
        self.assertTrue(parsed["hasPending"])
        self.assertFalse(parsed["canceled"])
        self.assertFalse(parsed["readFailed"])
        self.assertEqual(parsed["jobStatus"], "pending")
        self.assertEqual(parsed["existingProcessedItems"], 2)
        self.assertEqual(parsed["existingSucceededItems"], 1)
        self.assertEqual(parsed["existingWarningsCount"], 3)
        self.assertEqual(parsed["existingIndexStatus"], "not_requested")
        assert_no_sentinels(self, parsed, ["PRIVATE_", "ZOTERO_WRITE_KEY", "/Users/"])

    def test_scans_items_and_treats_only_pending_statuses_as_actionable(self) -> None:
        items = [
            {"itemId": ITEM_A, "status": "pending"},
            {"itemId": ITEM_B, "status": "queued"},
            {"itemId": ITEM_C, "status": "completed"},
            {"itemId": ITEM_D, "status": "succeeded"},
            {"itemId": "5" * 32, "status": "manual_required"},
            {"itemId": "6" * 32, "status": "failed"},
            {"itemId": "7" * 32, "status": "retry"},
            {"itemId": "8" * 32, "processed": True},
            {"itemId": "9" * 32, "status": "completed", "manualRequired": True},
            {"id": "e" * 32, "state": "waiting"},
            {"itemId": ITEM_A, "status": "pending"},
        ]
        parsed = self.parse({"status": "running", "items": items})
        self.assertEqual(parsed["pendingItemIds"], [ITEM_A, ITEM_B, "7" * 32, "e" * 32])
        self.assertTrue(parsed["hasPending"])

    def test_terminal_items_only_means_no_pending_for_duplicate_callback(self) -> None:
        parsed = self.parse(
            {
                "status": "completed",
                "items": [
                    {"itemId": ITEM_A, "status": "completed"},
                    {"itemId": ITEM_B, "status": "failed"},
                    {"itemId": ITEM_C, "status": "manual_required"},
                ],
                "processedItems": 3,
                "succeededItems": 1,
                "failedItems": 1,
                "manualRequiredItems": 1,
            }
        )
        self.assertEqual(parsed["pendingItemIds"], [])
        self.assertFalse(parsed["hasPending"])
        self.assertFalse(parsed["canceled"])
        self.assertFalse(parsed["readFailed"])

    def test_cancel_and_read_failure_paths(self) -> None:
        for flag in [{"status": "cancelled"}, {"status": "canceled"}, {"canceled": True}, {"cancelRequested": True}]:
            parsed = self.parse({**flag, "pendingItemIds": [ITEM_A], "succeededItems": 2})
            self.assertTrue(parsed["canceled"], flag)
            self.assertFalse(parsed["hasPending"])
            self.assertEqual(parsed["pendingItemIds"], [])
            self.assertEqual(parsed["existingSucceededItems"], 2)

        transport = self.parse(
            {
                "statusCode": 500,
                "error": "backend down /Users/researcher/secret",
                "message": "PRIVATE_ERROR_SENTINEL",
                "errorCode": "fulltext_db_down",
            }
        )
        self.assertTrue(transport["readFailed"])
        self.assertEqual(transport["errorCode"], "FULLTEXT_DB_DOWN")
        self.assertFalse(transport["hasPending"])
        self.assertEqual(transport["pendingItemIds"], [])
        assert_no_sentinels(self, transport, ["PRIVATE_", "/Users/", "backend down"])

        default_code = self.parse({"ok": False, "pendingItemIds": [ITEM_A]})
        self.assertTrue(default_code["readFailed"])
        self.assertEqual(default_code["errorCode"], "FULLTEXT_JOB_READ_FAILED")

        status_404 = self.parse({"statusCode": 404})
        self.assertTrue(status_404["readFailed"])

    def test_derives_existing_counts_and_index_status(self) -> None:
        parsed = self.parse(
            {
                "status": "done",
                "succeededItems": 2,
                "failedItems": 1,
                "manualRequiredItems": 1,
                "warnings": ["w1", "w2"],
                "index": {"status": "queued"},
            }
        )
        self.assertEqual(parsed["jobStatus"], "completed")
        self.assertEqual(parsed["existingProcessedItems"], 4)
        self.assertEqual(parsed["existingWarningsCount"], 2)
        self.assertEqual(parsed["existingIndexStatus"], "queued")

        invalid_index = self.parse({"indexStatus": "not a status!"})
        self.assertEqual(invalid_index["existingIndexStatus"], "")


class SplitAndClassificationNodeTests(FulltextWorkflowNodeLogicTests):
    def test_split_outputs_only_three_id_fields(self) -> None:
        parsed = {
            "jobId": JOB_ID,
            "projectId": PROJECT_ID,
            "pendingItemIds": [ITEM_A, ITEM_B],
            "fullText": "PRIVATE_FULLTEXT_SENTINEL",
            "filePath": "/Users/researcher/private/paper.pdf",
            "backendUrl": VALID_BACKEND,
        }
        output = run_js_node(
            self.code["拆分待处理项ID"],
            mode=self.mode["拆分待处理项ID"],
            items=[parsed],
            refs={"解析任务状态与待处理项": parsed},
        )
        self.assertEqual(len(output), 2)
        self.assertEqual({row["itemId"] for row in output}, {ITEM_A, ITEM_B})
        for row in output:
            self.assertEqual(set(row), {"jobId", "projectId", "itemId"})
        assert_no_sentinels(self, output, ["PRIVATE_", "/Users/", VALID_BACKEND])

        empty = run_js_node(
            self.code["拆分待处理项ID"],
            mode=self.mode["拆分待处理项ID"],
            items=[{"jobId": JOB_ID, "projectId": PROJECT_ID, "pendingItemIds": []}],
            refs={"解析任务状态与待处理项": {"jobId": JOB_ID, "projectId": PROJECT_ID, "pendingItemIds": []}},
        )
        self.assertEqual(empty, [])

    def test_classify_success_failure_manual_and_whitelists_output(self) -> None:
        success_cases = [
            {"status": "succeeded", "warningsCount": 2},
            {"status": "completed"},
            {"status": "linked"},
            {"status": "reused"},
            {"status": "downloaded"},
            {"status": "skipped"},
            {"ok": True, "documentId": "d" * 32},
        ]
        for response in success_cases:
            row = self.classify(response)
            self.assertEqual(row["outcome"], "succeeded", response)
            self.assertTrue(row["succeeded"])
            self.assertFalse(row["manualRequired"])
            self.assertEqual(row["errorCode"], "")

        manual = self.classify(
            {
                "status": "manual_required",
                "errorCode": "LOGIN_REQUIRED",
                "warningsCount": 1,
                "fullText": "PRIVATE_FULLTEXT_SENTINEL",
            }
        )
        self.assertEqual(manual["outcome"], "manual_required")
        self.assertFalse(manual["succeeded"])
        self.assertTrue(manual["manualRequired"])
        self.assertEqual(manual["errorCode"], "LOGIN_REQUIRED")
        self.assertEqual(manual["warningsCount"], 1)
        assert_no_sentinels(self, manual, ["PRIVATE_"])

        flagged = self.classify({"status": "failed", "manualRequired": True})
        self.assertEqual(flagged["outcome"], "manual_required")
        conflict = self.classify({"overallStatus": "manual_required", "errorCode": "MATCH_CONFLICT"})
        self.assertEqual(conflict["outcome"], "manual_required")

        failed = self.classify(
            {
                "status": "failed",
                "errorCode": "DOWNLOAD_403",
                "error": "raw /Users/researcher/secret error text",
                "fullText": "PRIVATE_FULLTEXT_SENTINEL",
                "warnings": ["a", "b"],
            }
        )
        self.assertEqual(failed["outcome"], "failed")
        self.assertFalse(failed["succeeded"])
        self.assertFalse(failed["manualRequired"])
        self.assertEqual(failed["errorCode"], "DOWNLOAD_403")
        self.assertEqual(failed["warningsCount"], 2)
        assert_no_sentinels(self, failed, ["PRIVATE_", "/Users/", "raw "])

        transport = self.classify({"statusCode": 500, "error": "boom", "message": "PRIVATE_ERROR_SENTINEL"})
        self.assertEqual(transport["outcome"], "failed")
        self.assertEqual(transport["errorCode"], "FULLTEXT_PROCESS_FAILED")
        assert_no_sentinels(self, transport, ["PRIVATE_", "boom"])

        derived = self.classify({"status": "error"})
        self.assertEqual(derived["outcome"], "failed")
        self.assertEqual(derived["errorCode"], "FULLTEXT_ITEM_FAILED")

        for row in [manual, flagged, failed, transport, derived]:
            self.assertEqual(set(row), {"itemId", "outcome", "succeeded", "manualRequired", "errorCode", "warningsCount"})
            self.assertEqual(row["itemId"], ITEM_A)

    def test_classify_fallback_item_id_and_warning_clamp(self) -> None:
        row = self.classify(
            {"itemId": ITEM_B, "status": "succeeded", "warnings": ["w"] * 1001},
            origin={},
        )
        self.assertEqual(row["itemId"], ITEM_B)
        self.assertEqual(row["warningsCount"], 999)

    def test_record_nodes_keep_only_whitelisted_fields(self) -> None:
        success = self.record(
            "记录单条成功",
            {
                "itemId": ITEM_A,
                "warningsCount": 3,
                "fullText": "PRIVATE_FULLTEXT_SENTINEL",
                "filePath": "/Users/researcher/private/paper.pdf",
                "errorMessage": "PRIVATE_ERROR_SENTINEL",
            },
        )
        self.assertEqual(
            success,
            {
                "itemId": ITEM_A,
                "outcome": "succeeded",
                "succeeded": True,
                "manualRequired": False,
                "errorCode": "",
                "warningsCount": 3,
            },
        )
        assert_no_sentinels(self, success, ["PRIVATE_", "/Users/"])

        manual = self.record(
            "记录单条需人工",
            {"itemId": ITEM_B, "errorCode": "login required!", "warningsCount": -1, "fullText": "PRIVATE_"},
        )
        self.assertEqual(manual["outcome"], "manual_required")
        self.assertTrue(manual["manualRequired"])
        self.assertEqual(manual["errorCode"], "")
        self.assertEqual(manual["warningsCount"], 0)
        assert_no_sentinels(self, manual, ["PRIVATE_"])

        manual_code = self.record("记录单条需人工", {"itemId": ITEM_B, "errorCode": "LOGIN_REQUIRED"})
        self.assertEqual(manual_code["errorCode"], "LOGIN_REQUIRED")

        failed = self.record(
            "记录单条失败",
            {"itemId": ITEM_C, "errorCode": "bad code /Users/researcher", "warningsCount": 5000},
        )
        self.assertEqual(failed["outcome"], "failed")
        self.assertEqual(failed["errorCode"], "FULLTEXT_ITEM_FAILED")
        self.assertEqual(failed["warningsCount"], 999)
        assert_no_sentinels(self, failed, ["/Users/"])

        for row in [success, manual, manual_code, failed]:
            self.assertEqual(set(row), {"itemId", "outcome", "succeeded", "manualRequired", "errorCode", "warningsCount"})


class FinalizeAndSummaryNodeTests(FulltextWorkflowNodeLogicTests):
    def test_aggregate_counts_mixed_rows_and_empty_branch(self) -> None:
        parsed = {
            "jobId": JOB_ID,
            "projectId": PROJECT_ID,
            "backendUrl": VALID_BACKEND,
            "jobStatus": "pending",
            "existingProcessedItems": 2,
            "existingSucceededItems": 1,
            "existingFailedItems": 1,
            "existingManualRequiredItems": 0,
            "existingWarningsCount": 4,
            "existingIndexStatus": "not_requested",
            "pendingCount": 3,
        }
        rows = [
            {"itemId": ITEM_A, "outcome": "succeeded", "warningsCount": 1},
            {"itemId": ITEM_B, "outcome": "failed", "warningsCount": 2},
            {"itemId": ITEM_C, "outcome": "manual_required", "warningsCount": 3},
            {"itemId": ITEM_D, "outcome": "ignored", "warningsCount": 9999},
            {"itemId": ITEM_D, "fullText": "PRIVATE_FULLTEXT_SENTINEL"},
        ]
        pre = self.aggregate(rows, parsed)
        self.assertEqual(pre["runSucceeded"], 1)
        self.assertEqual(pre["runFailed"], 1)
        self.assertEqual(pre["runManualRequired"], 1)
        self.assertEqual(pre["runWarningsCount"], 6)
        self.assertEqual(pre["fallbackProcessedItems"], 5)
        self.assertEqual(pre["fallbackSucceededItems"], 2)
        self.assertEqual(pre["fallbackFailedItems"], 2)
        self.assertEqual(pre["fallbackManualRequiredItems"], 1)
        self.assertEqual(pre["fallbackWarningsCount"], 10)
        self.assertEqual(pre["existingIndexStatus"], "not_requested")
        assert_no_sentinels(self, pre, ["PRIVATE_"])

        # Empty pending branch passes the parse object itself, with no loop rows.
        empty_pre = self.aggregate([parsed], parsed)
        self.assertEqual(empty_pre["runSucceeded"], 0)
        self.assertEqual(empty_pre["runFailed"], 0)
        self.assertEqual(empty_pre["runManualRequired"], 0)
        self.assertEqual(empty_pre["fallbackProcessedItems"], 2)
        self.assertEqual(empty_pre["fallbackSucceededItems"], 1)
        self.assertEqual(empty_pre["fallbackFailedItems"], 1)

    def test_finalize_success_uses_authoritative_counts(self) -> None:
        pre = {
            "jobId": JOB_ID,
            "projectId": PROJECT_ID,
            "backendUrl": VALID_BACKEND,
            "fallbackProcessedItems": 3,
            "fallbackSucceededItems": 2,
            "fallbackFailedItems": 1,
            "fallbackManualRequiredItems": 0,
            "fallbackWarningsCount": 2,
            "existingIndexStatus": "not_requested",
        }
        normalized = self.parse_finalize(
            {
                "status": "partial",
                "processedItems": 9,
                "succeededItems": 7,
                "failedItems": 1,
                "manualRequiredItems": 1,
                "warningsCount": 5,
                "indexStatus": "queued",
                "fullText": "PRIVATE_FULLTEXT_SENTINEL",
                "path": "/Users/researcher/private/paper.pdf",
                "error_message": "PRIVATE_ERROR_SENTINEL",
            },
            pre,
        )
        self.assertFalse(normalized["finalizeFailed"])
        self.assertEqual(normalized["httpStatus"], 200)
        self.assertEqual(normalized["status"], "partial")
        self.assertEqual(normalized["processedItems"], 9)
        self.assertEqual(normalized["succeededItems"], 7)
        self.assertEqual(normalized["failedItems"], 1)
        self.assertEqual(normalized["manualRequiredItems"], 1)
        self.assertEqual(normalized["warningsCount"], 5)
        self.assertEqual(normalized["indexStatus"], "queued")
        assert_no_sentinels(self, normalized, ["PRIVATE_", "/Users/"])

    def test_finalize_missing_counts_falls_back_and_derives_total(self) -> None:
        pre = {
            "jobId": JOB_ID,
            "projectId": PROJECT_ID,
            "fallbackProcessedItems": 3,
            "fallbackSucceededItems": 2,
            "fallbackFailedItems": 1,
            "fallbackManualRequiredItems": 0,
            "fallbackWarningsCount": 2,
            "existingIndexStatus": "not_requested",
        }
        derived = self.parse_finalize({}, pre)
        self.assertFalse(derived["finalizeFailed"])
        self.assertEqual(derived["status"], "partial")
        self.assertEqual(derived["processedItems"], 3)
        self.assertEqual(derived["succeededItems"], 2)
        self.assertEqual(derived["failedItems"], 1)
        self.assertEqual(derived["indexStatus"], "not_requested")
        self.assertEqual(derived["httpStatus"], 200)

        only_counts = self.parse_finalize(
            {"succeededItems": 4, "failedItems": 0, "manualRequiredItems": 0, "indexStatus": "completed"},
            pre,
        )
        self.assertEqual(only_counts["status"], "completed")
        self.assertEqual(only_counts["processedItems"], 4)
        self.assertEqual(only_counts["indexStatus"], "completed")

        status_failed = self.parse_finalize({"status": "failed", "succeededItems": 0}, pre)
        self.assertEqual(status_failed["status"], "failed")
        self.assertEqual(status_failed["httpStatus"], 502)

        all_failed = self.parse_finalize(
            {"succeededItems": 0, "failedItems": 2, "manualRequiredItems": 0},
            pre,
        )
        self.assertEqual(all_failed["status"], "failed")
        self.assertEqual(all_failed["httpStatus"], 502)

    def test_finalize_failure_falls_back_counts_and_returns_502(self) -> None:
        pre = {
            "jobId": JOB_ID,
            "projectId": PROJECT_ID,
            "fallbackProcessedItems": 4,
            "fallbackSucceededItems": 2,
            "fallbackFailedItems": 1,
            "fallbackManualRequiredItems": 1,
            "fallbackWarningsCount": 6,
            "existingIndexStatus": "queued",
        }
        for response in [
            {"statusCode": 500, "error": "boom", "message": "PRIVATE_ERROR_SENTINEL"},
            {"ok": False, "errorCode": "INDEX_BUSY", "fullText": "PRIVATE_FULLTEXT_SENTINEL"},
            {"success": False},
        ]:
            normalized = self.parse_finalize(response, pre)
            self.assertTrue(normalized["finalizeFailed"])
            self.assertEqual(normalized["httpStatus"], 502)
            self.assertEqual(normalized["status"], "failed")
            self.assertEqual(normalized["processedItems"], 4)
            self.assertEqual(normalized["succeededItems"], 2)
            self.assertEqual(normalized["failedItems"], 1)
            self.assertEqual(normalized["manualRequiredItems"], 1)
            self.assertEqual(normalized["warningsCount"], 6)
            self.assertEqual(normalized["indexStatus"], "queued")
            assert_no_sentinels(self, normalized, ["PRIVATE_"])

    def test_summary_compact_response_for_finalized_cancel_and_read_failed(self) -> None:
        finalized = self.summary(
            {
                "finalized": True,
                "httpStatus": 200,
                "jobId": JOB_ID,
                "projectId": PROJECT_ID,
                "status": "partial",
                "processedItems": 4,
                "succeededItems": 2,
                "failedItems": 1,
                "manualRequiredItems": 1,
                "indexStatus": "queued",
                "warningsCount": 3,
                "fullText": "PRIVATE_FULLTEXT_SENTINEL",
                "filePath": "/Users/researcher/private/paper.pdf",
                "apiKey": "sk-private-sentinel-1234567890",
            }
        )
        self.assertEqual(finalized["httpStatus"], 200)
        self.assertEqual(set(finalized["response"]), RESPONSE_KEYS)
        self.assertEqual(finalized["response"]["status"], "partial")
        self.assertEqual(finalized["response"]["processedItems"], 4)
        self.assertEqual(finalized["response"]["manualRequiredItems"], 1)
        assert_no_sentinels(self, finalized, ["PRIVATE_", "/Users/", "sk-private"])

        canceled_parse = {
            "jobId": JOB_ID,
            "projectId": PROJECT_ID,
            "canceled": True,
            "readFailed": False,
            "jobStatus": "cancelled",
            "existingProcessedItems": 2,
            "existingSucceededItems": 2,
            "existingFailedItems": 0,
            "existingManualRequiredItems": 0,
            "existingIndexStatus": "completed",
            "existingWarningsCount": 1,
        }
        canceled = self.summary(canceled_parse, canceled_parse)
        self.assertEqual(canceled["httpStatus"], 200)
        self.assertEqual(canceled["response"]["status"], "cancelled")
        self.assertEqual(canceled["response"]["processedItems"], 2)
        self.assertEqual(canceled["response"]["succeededItems"], 2)
        self.assertEqual(canceled["response"]["indexStatus"], "completed")
        self.assertEqual(canceled["response"]["warningsCount"], 1)
        self.assertEqual(set(canceled["response"]), RESPONSE_KEYS)

        read_failed_parse = {
            "jobId": JOB_ID,
            "projectId": PROJECT_ID,
            "canceled": False,
            "readFailed": True,
            "jobStatus": "unknown",
            "existingProcessedItems": 5,
            "existingSucceededItems": 5,
            "existingFailedItems": 0,
            "existingManualRequiredItems": 0,
            "existingIndexStatus": "queued",
            "existingWarningsCount": 4,
        }
        read_failed = self.summary(read_failed_parse, read_failed_parse)
        self.assertEqual(read_failed["httpStatus"], 502)
        self.assertEqual(read_failed["response"]["status"], "failed")
        self.assertEqual(read_failed["response"]["processedItems"], 0)
        self.assertEqual(read_failed["response"]["succeededItems"], 0)
        self.assertEqual(read_failed["response"]["indexStatus"], "unknown")
        self.assertEqual(read_failed["response"]["warningsCount"], 0)
        self.assertEqual(set(read_failed["response"]), RESPONSE_KEYS)


class FulltextWorkflowEndToEndLogicTests(FulltextWorkflowNodeLogicTests):
    def test_401_stops_before_any_backend_call(self) -> None:
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID},
            token="rf_wrong_token",
            get_response={"pendingItemIds": []},
        )
        self.assertEqual(result["httpStatus"], 401)
        self.assertEqual(result["body"], {"accepted": False, "errorCode": "UNAUTHORIZED", "reason": "invalid_token"})
        self.assertEqual(result["calls"], [])

    def test_400_forbidden_fulltext_field_stops_before_any_backend_call(self) -> None:
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID, "fullText": "PRIVATE_FULLTEXT_SENTINEL"},
        )
        self.assertEqual(result["httpStatus"], 400)
        self.assertEqual(result["body"]["errorCode"], "INVALID_REQUEST")
        self.assertEqual(result["body"]["reason"], "forbidden_request_fields")
        self.assertEqual(result["calls"], [])
        assert_no_sentinels(self, result, ["PRIVATE_"])

    def test_cancelled_job_skips_loop_and_finalize(self) -> None:
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID},
            get_response={
                "status": "cancelled",
                "pendingItemIds": [ITEM_A],
                "succeededItems": 1,
                "processedItems": 1,
            },
            process_responses={ITEM_A: {"status": "succeeded"}},
            finalize_response={"status": "completed"},
        )
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(result["body"]["status"], "cancelled")
        self.assertEqual(result["body"]["succeededItems"], 1)
        self.assertEqual(set(result["body"]), RESPONSE_KEYS)
        self.assertEqual([c["node"] for c in result["calls"]], ["读取全文同步任务"])

    def test_empty_pending_skips_loop_and_finalizes_once(self) -> None:
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID},
            get_response={
                "status": "pending",
                "pendingItemIds": [],
                "items": [{"itemId": ITEM_A, "status": "completed"}, {"itemId": ITEM_B, "status": "failed"}],
                "processedItems": 2,
                "succeededItems": 1,
                "failedItems": 1,
                "indexStatus": "not_requested",
                "warningsCount": 1,
            },
            finalize_response={
                "status": "partial",
                "processedItems": 2,
                "succeededItems": 1,
                "failedItems": 1,
                "manualRequiredItems": 0,
                "warningsCount": 1,
                "indexStatus": "completed",
            },
        )
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(result["body"]["status"], "partial")
        self.assertEqual(result["body"]["processedItems"], 2)
        self.assertEqual(result["body"]["failedItems"], 1)
        self.assertEqual(result["body"]["indexStatus"], "completed")
        self.assertEqual(set(result["body"]), RESPONSE_KEYS)
        self.assertEqual(
            [c["node"] for c in result["calls"]],
            ["读取全文同步任务", "调用任务收尾汇总接口"],
        )

    def test_mixed_success_failure_manual_does_not_interrupt_remainder(self) -> None:
        get_response = {
            "status": "running",
            "pendingItemIds": [ITEM_A, ITEM_B, ITEM_C, ITEM_D],
            "processedItems": 0,
            "succeededItems": 0,
            "failedItems": 0,
            "manualRequiredItems": 0,
            "warningsCount": 0,
            "indexStatus": "not_requested",
        }
        process_responses = {
            ITEM_A: {"itemId": ITEM_A, "status": "succeeded", "warningsCount": 1},
            ITEM_B: {"itemId": ITEM_B, "statusCode": 500, "error": "boom", "message": "PRIVATE_ERROR_SENTINEL"},
            ITEM_C: {"itemId": ITEM_C, "status": "manual_required", "errorCode": "LOGIN_REQUIRED"},
            ITEM_D: {"itemId": ITEM_D, "status": "reused", "warningsCount": 2},
        }
        finalize_response = {
            "status": "partial",
            "processedItems": 4,
            "succeededItems": 2,
            "failedItems": 1,
            "manualRequiredItems": 1,
            "warningsCount": 3,
            "indexStatus": "queued",
            "fullText": "PRIVATE_FULLTEXT_SENTINEL",
            "filePath": "/Users/researcher/private/paper.pdf",
        }
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID, "triggerType": "manual"},
            get_response=get_response,
            process_responses=process_responses,
            finalize_response=finalize_response,
        )
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(result["body"]["status"], "partial")
        self.assertEqual(result["body"]["processedItems"], 4)
        self.assertEqual(result["body"]["succeededItems"], 2)
        self.assertEqual(result["body"]["failedItems"], 1)
        self.assertEqual(result["body"]["manualRequiredItems"], 1)
        self.assertEqual(result["body"]["indexStatus"], "queued")
        self.assertEqual(result["body"]["warningsCount"], 3)
        self.assertEqual(set(result["body"]), RESPONSE_KEYS)
        assert_no_sentinels(self, result["body"], ["PRIVATE_", "/Users/"])
        process_calls = [c for c in result["calls"] if c["node"] == "调用单条全文同步接口"]
        self.assertEqual([c["itemId"] for c in process_calls], [ITEM_A, ITEM_B, ITEM_C, ITEM_D])
        for call in process_calls:
            self.assertEqual(set(call), {"node", "jobId", "projectId", "itemId"})
            for forbidden in ["fullText", "path", "doi", "metadata", "zotero", "apiKey", "token"]:
                self.assertNotIn(forbidden, call)
        finalize_calls = [c for c in result["calls"] if c["node"] == "调用任务收尾汇总接口"]
        self.assertEqual(len(finalize_calls), 1)
        outcomes = [row["outcome"] for row in result["rows"]]
        self.assertEqual(outcomes, ["succeeded", "failed", "manual_required", "succeeded"])
        # Finalize fallback counts match even though finalize supplied authoritative counts.
        self.assertEqual(result["pre"]["fallbackProcessedItems"], 4)
        self.assertEqual(result["pre"]["fallbackSucceededItems"], 2)
        self.assertEqual(result["pre"]["fallbackFailedItems"], 1)
        self.assertEqual(result["pre"]["fallbackManualRequiredItems"], 1)

    def test_duplicate_callback_is_idempotent_and_reprocesses_nothing(self) -> None:
        completed_items = [
            {"itemId": ITEM_A, "status": "completed"},
            {"itemId": ITEM_B, "status": "failed"},
            {"itemId": ITEM_C, "status": "manual_required"},
        ]
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID, "triggerType": "schedule"},
            get_response={
                "status": "completed",
                "items": completed_items,
                "processedItems": 3,
                "succeededItems": 1,
                "failedItems": 1,
                "manualRequiredItems": 1,
                "warningsCount": 2,
                "indexStatus": "completed",
            },
            process_responses={
                ITEM_A: {"status": "succeeded"},
                ITEM_B: {"status": "succeeded"},
                ITEM_C: {"status": "succeeded"},
            },
            finalize_response={
                "status": "partial",
                "processedItems": 3,
                "succeededItems": 1,
                "failedItems": 1,
                "manualRequiredItems": 1,
                "warningsCount": 2,
                "indexStatus": "completed",
            },
        )
        self.assertEqual(result["httpStatus"], 200)
        self.assertEqual(result["body"]["status"], "partial")
        self.assertEqual(result["body"]["processedItems"], 3)
        self.assertEqual(result["body"]["succeededItems"], 1)
        self.assertEqual(result["body"]["failedItems"], 1)
        self.assertEqual(result["body"]["manualRequiredItems"], 1)
        self.assertEqual(result["body"]["indexStatus"], "completed")
        self.assertEqual(result["rows"], [])
        self.assertEqual([c["node"] for c in result["calls"]], ["读取全文同步任务", "调用任务收尾汇总接口"])

    def test_read_failure_returns_502_without_loop_or_finalize(self) -> None:
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID},
            get_response={
                "statusCode": 503,
                "error": "service unavailable /Users/researcher/private",
                "message": "PRIVATE_ERROR_SENTINEL",
            },
        )
        self.assertEqual(result["httpStatus"], 502)
        self.assertEqual(result["body"]["status"], "failed")
        self.assertEqual(result["body"]["processedItems"], 0)
        self.assertEqual(result["body"]["indexStatus"], "unknown")
        self.assertEqual(set(result["body"]), RESPONSE_KEYS)
        self.assertEqual([c["node"] for c in result["calls"]], ["读取全文同步任务"])
        assert_no_sentinels(self, result["body"], ["PRIVATE_", "/Users/"])

    def test_finalize_failure_returns_502_with_loop_fallback_counts(self) -> None:
        result = self.execute_chain(
            body={"jobId": JOB_ID, "projectId": PROJECT_ID},
            get_response={
                "status": "pending",
                "pendingItemIds": [ITEM_A, ITEM_B],
                "succeededItems": 1,
                "failedItems": 0,
                "manualRequiredItems": 0,
                "processedItems": 1,
                "warningsCount": 1,
                "indexStatus": "queued",
            },
            process_responses={
                ITEM_A: {"status": "succeeded", "warningsCount": 2},
                ITEM_B: {"status": "failed", "errorCode": "DOWNLOAD_403"},
            },
            finalize_response={
                "statusCode": 500,
                "error": "finalize failed",
                "message": "PRIVATE_ERROR_SENTINEL",
                "path": "/Users/researcher/private/paper.pdf",
            },
        )
        self.assertEqual(result["httpStatus"], 502)
        self.assertEqual(result["body"]["status"], "failed")
        self.assertEqual(result["body"]["processedItems"], 3)
        self.assertEqual(result["body"]["succeededItems"], 2)
        self.assertEqual(result["body"]["failedItems"], 1)
        self.assertEqual(result["body"]["manualRequiredItems"], 0)
        self.assertEqual(result["body"]["indexStatus"], "queued")
        self.assertEqual(result["body"]["warningsCount"], 3)
        self.assertEqual(set(result["body"]), RESPONSE_KEYS)
        assert_no_sentinels(self, result["body"], ["PRIVATE_", "/Users/"])


class N8nImportIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(N8N_BIN.exists(), "Local .n8n-runtime binary not installed")
    def test_real_n8n_25018_isolated_import(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rf-n8n-p4-import-") as tmpdir:
            env = os.environ.copy()
            env.update(
                {
                    "N8N_USER_FOLDER": tmpdir,
                    "N8N_DIAGNOSTICS_ENABLED": "false",
                    "N8N_PERSONALIZATION_ENABLED": "false",
                    "N8N_VERSION_NOTIFICATIONS_ENABLED": "false",
                }
            )
            proc = subprocess.run(
                [str(N8N_BIN), "import:workflow", f"--input={WORKFLOW_PATH}"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"n8n import:workflow failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("Successfully imported 1 workflow", proc.stdout + proc.stderr)
            listing = subprocess.run(
                [str(N8N_BIN), "list:workflow", "--onlyId"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertIn("rfP4FulltextWf007", listing.stdout)


if __name__ == "__main__":
    unittest.main()
