"""Static security checks and offline Node.js logic tests for P3 n8n workflows.

Covers:
- workflows/05-paper-extraction.json (rfP3ExtractWf005)
- workflows/06-paper-comparison.json (rfP3CompareWf006)

The real jsCode of every Code node is executed in Node.js with mocked n8n
helpers ($input / $ / $env) so validation, privacy whitelists, failure branches
and compact response contracts are verified without starting n8n or Python.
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
WF05_PATH = ROOT / "workflows" / "05-paper-extraction.json"
WF06_PATH = ROOT / "workflows" / "06-paper-comparison.json"
N8N_BIN = ROOT / ".n8n-runtime" / "node_modules" / ".bin" / "n8n"
EXISTING_WORKFLOW_HASHES = {
    "workflows/01-screening.json": "e4bac2ce1acc688f842879bb1a5ea399336e749e150814f562f69dbedb4fdfa7",
    "workflows/01b-screening-webhook.json": "875918ae9719b7c9f1222bf001f43c9d90e32bbb0487833787e524bd7eb00828",
    "workflows/02-paper-search.json": "375c11a7e0acb1fbd9d8b8b8525ed4f5543d36b324614a64e75cfec5f6694338",
    "workflows/03-index.json": "8742f46cf5c059f2e4cb2bc0403c3492a002e8c00b2cbd9ba650fe8db18167df",
    "workflows/04-rag-query.json": "ba23d20223990e9b1505f49392bb8268484b64fa4034f3b26a684ef8e67d8249",
}

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HEX32_LITERAL_RE = re.compile(r"\b[0-9a-f]{32}\b")
URL_RE = re.compile(r"https?://[^\s'\"`)]+")
SECRET_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")

VALID_PROJECT_ID = "b" * 32
VALID_JOB_ID = "a" * 32
VALID_COMPARISON_ID = "c" * 32
DOC_A = "1" * 32
DOC_B = "2" * 32
DOC_C = "3" * 32
VALID_URL = "http://127.0.0.1:8765"
VALID_TOKEN = "rf_test_token_" + "A" * 24

RESPONSE_05_KEYS = {"jobId", "status", "processedDocs", "failedDocs", "warningsCount"}
_UNSET = object()
RESPONSE_06_KEYS = {
    "comparisonId",
    "projectId",
    "status",
    "errorCode",
    "documentCount",
    "comparableCount",
    "partiallyComparableCount",
    "notComparableCount",
    "insufficientInformationCount",
    "pendingReviewCount",
    "matrixCount",
    "gapCount",
    "warningsCount",
    "warningCodes",
}


def load_workflow(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    return {node["name"]: node for node in workflow["nodes"]}


def run_js_cases(js_code: str, cases: list[dict], mode: str = "runOnceForAllItems") -> list:
    """Execute a Code node's real jsCode in Node.js with mocked n8n objects."""
    payload = {"jsCode": js_code, "cases": cases, "mode": mode}
    runner = r"""
const input = JSON.parse(process.argv[1]);
const fn = new Function('$input', '$', '$env', '$json', input.jsCode);
const results = [];
for (const testCase of input.cases) {
  let env;
  if (testCase.blockEnv) {
    env = new Proxy({}, { get() { throw new Error('env access blocked'); } });
  } else {
    env = testCase.env || {};
  }
  const inputItems = (testCase.items || []).map((json) => ({ json }));
  const firstItem = inputItems[0] || { json: {} };
  const mockInput = {
    first() { return firstItem; },
    all() { return inputItems; },
    item: firstItem,
  };
  const refs = testCase.refs || {};
  const mock$ = (name) => {
    if (!Object.prototype.hasOwnProperty.call(refs, name)) {
      throw new Error('unexpected node reference: ' + name);
    }
    const ref = refs[name];
    if (ref && Object.prototype.hasOwnProperty.call(ref, '__item')) {
      return {
        item: { json: ref.__item },
        first: () => ({ json: ref.__item }),
      };
    }
    return { first: () => ({ json: ref }) };
  };
  const output = fn(mockInput, mock$, env, firstItem.json);
  if (Array.isArray(output)) {
    results.push(output.map((item) => (item && item.json ? item.json : item)));
  } else {
    results.push(output && output.json ? output.json : output);
  }
}
process.stdout.write(JSON.stringify(results));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def assert_no_sentinel(testcase: unittest.TestCase, payload: object, sentinels: list[str]) -> None:
    serialized = json.dumps(payload, ensure_ascii=False)
    for sentinel in sentinels:
        testcase.assertNotIn(sentinel, serialized, f"Sensitive value leaked: {sentinel}")


class P3WorkflowStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.wf05 = load_workflow(WF05_PATH)
        self.wf06 = load_workflow(WF06_PATH)
        self.text05 = WF05_PATH.read_text(encoding="utf-8")
        self.text06 = WF06_PATH.read_text(encoding="utf-8")
        self.nodes05 = node_map(self.wf05)
        self.nodes06 = node_map(self.wf06)
        self.functional05 = [n for n in self.wf05["nodes"] if n["type"] != "n8n-nodes-base.stickyNote"]
        self.functional06 = [n for n in self.wf06["nodes"] if n["type"] != "n8n-nodes-base.stickyNote"]
        self.stickies05 = [n for n in self.wf05["nodes"] if n["type"] == "n8n-nodes-base.stickyNote"]
        self.stickies06 = [n for n in self.wf06["nodes"] if n["type"] == "n8n-nodes-base.stickyNote"]

    def test_json_valid_fixed_ids_unique_and_inactive(self) -> None:
        self.assertEqual(self.wf05["id"], "rfP3ExtractWf005")
        self.assertEqual(self.wf06["id"], "rfP3CompareWf006")
        self.assertFalse(self.wf05["active"])
        self.assertFalse(self.wf06["active"])
        self.assertEqual(self.wf05["pinData"], {})
        self.assertEqual(self.wf06["pinData"], {})
        self.assertEqual(self.wf05["settings"].get("executionOrder"), "v1")
        self.assertEqual(self.wf06["settings"].get("executionOrder"), "v1")
        self.assertEqual(self.wf05["tags"], [])
        self.assertEqual(self.wf06["tags"], [])
        self.assertTrue(CJK_RE.search(self.wf05["name"]))
        self.assertTrue(CJK_RE.search(self.wf06["name"]))
        uuid.UUID(self.wf05["versionId"])
        uuid.UUID(self.wf06["versionId"])

        workflow_ids: list[str] = []
        for path in sorted((ROOT / "workflows").glob("*.json")):
            workflow_id = load_workflow(path).get("id")
            if isinstance(workflow_id, str) and workflow_id:
                workflow_ids.append(workflow_id)
        self.assertEqual(len(workflow_ids), len(set(workflow_ids)), "Workflow IDs must be unique")
        self.assertIn("rfP3ExtractWf005", workflow_ids)
        self.assertIn("rfP3CompareWf006", workflow_ids)
        self.assertEqual(self.wf05["id"], "rfP3ExtractWf005")
        self.assertEqual(self.wf06["id"], "rfP3CompareWf006")

    def test_security_and_privacy_redlines(self) -> None:
        for path, raw in [(WF05_PATH, self.text05), (WF06_PATH, self.text06)]:
            lower = raw.lower()
            self.assertIsNone(SECRET_KEY_RE.search(raw), f"Found potential API key in {path.name}")
            self.assertIsNone(HEX32_LITERAL_RE.search(raw), f"Found hardcoded 32-hex literal in {path.name}")
            self.assertNotIn("/users/", lower)
            self.assertNotIn("/home/", lower)
            self.assertNotIn("sqlite", lower)
            for forbidden in [
                "pdfbase64",
                "base64",
                "textcontent",
                "filecontent",
                "apikey",
                "api_key",
                "fulltext",
                "full_text",
                "rawtext",
                "documenttext",
                "error_message",
            ]:
                self.assertNotIn(forbidden, lower, f"Sensitive field name in {path.name}: {forbidden}")
            self.assertNotRegex(
                raw,
                r"RESEARCHFLOW_WEBHOOK_TOKEN\s*[:=]\s*['\"](?!\$env)",
                f"Hardcoded webhook token in {path.name}",
            )
            for url in URL_RE.findall(raw):
                self.assertTrue(
                    url.startswith("http://127.0.0.1") or url.startswith("http://localhost"),
                    f"Non-loopback URL in {path.name}: {url}",
                )

    def test_http_nodes_hardening_and_id_only_payloads(self) -> None:
        for wf, text, nodes, functional in [
            ("05", self.text05, self.nodes05, self.functional05),
            ("06", self.text06, self.nodes06, self.functional06),
        ]:
            http_nodes = [n for n in functional if n["type"] == "n8n-nodes-base.httpRequest"]
            self.assertGreaterEqual(len(http_nodes), 2 if wf == "05" else 2)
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
                self.assertNotIn("RESEARCHFLOW_WEBHOOK_TOKEN=", text)
            for node in functional:
                self.assertIsNot(node.get("retryOnFail"), True, f"retryOnFail on node: {node['name']}")

        process = self.nodes05["调用单篇提取接口"]
        self.assertEqual(process["parameters"]["method"], "POST")
        process_url = process["parameters"]["url"]
        for token in ["backendUrl", "/api/extraction/jobs/", "$json.jobId", "/documents/", "$json.documentId", "/process"]:
            self.assertIn(token, process_url)
        self.assertNotIn("http://", process_url)
        self.assertEqual(process["parameters"]["jsonBody"], "={{ JSON.stringify({ projectId: $json.projectId }) }}")
        self.assertEqual(process["parameters"]["options"]["timeout"], 120000)

        read_task = self.nodes05["读取提取任务"]
        self.assertEqual(read_task["parameters"]["method"], "GET")
        read_url = read_task["parameters"]["url"]
        for token in ["backendUrl", "/api/extraction/jobs/", "$json.jobId", "projectId"]:
            self.assertIn(token, read_url)
        self.assertNotIn("http://", read_url)
        self.assertEqual(read_task["parameters"]["options"]["timeout"], 30000)

        context = self.nodes06["读取对比上下文"]
        self.assertEqual(context["parameters"]["method"], "GET")
        context_url = context["parameters"]["url"]
        for token in ["backendUrl", "/api/comparison/", "$json.comparisonId", "projectId"]:
            self.assertIn(token, context_url)
        self.assertNotIn("http://", context_url)
        self.assertEqual(context["parameters"]["options"]["timeout"], 30000)

        execute = self.nodes06["调用对比执行接口"]
        self.assertEqual(execute["parameters"]["method"], "POST")
        execute_url = execute["parameters"]["url"]
        for token in ["backendUrl", "/api/comparison/", "$json.comparisonId", "/execute"]:
            self.assertIn(token, execute_url)
        self.assertNotIn("http://", execute_url)
        execute_body = execute["parameters"]["jsonBody"]
        for token in ["projectId", "documentIds"]:
            self.assertIn(token, execute_body)
        for forbidden in ["textContent", "pdf", "fullText", "apiKey", "quote", "matrices"]:
            self.assertNotIn(forbidden, execute_body)
        self.assertEqual(execute["parameters"]["options"]["timeout"], 180000)

    def test_webhook_respond_cycle_and_stage_notes(self) -> None:
        wh05 = self.nodes05["Webhook 触发"]
        wh06 = self.nodes06["Webhook 触发"]
        self.assertEqual(wh05["parameters"]["httpMethod"], "POST")
        self.assertEqual(wh05["parameters"]["path"], "researchflow-extraction")
        self.assertEqual(wh05["parameters"]["responseMode"], "responseNode")
        uuid.UUID(wh05["webhookId"])
        self.assertEqual(wh06["parameters"]["httpMethod"], "POST")
        self.assertEqual(wh06["parameters"]["path"], "researchflow-comparison")
        self.assertEqual(wh06["parameters"]["responseMode"], "responseNode")
        uuid.UUID(wh06["webhookId"])

        err05 = self.nodes05["返回鉴权或参数错误"]
        err06 = self.nodes06["返回鉴权或参数错误"]
        for resp in [err05, err06]:
            self.assertEqual(resp["parameters"]["respondWith"], "json")
            self.assertIn("$json.statusCode", resp["parameters"]["options"]["responseCode"])
            for token in ["accepted", "errorCode", "reason"]:
                self.assertIn(token, resp["parameters"]["responseBody"])
            self.assertNotIn("RESEARCHFLOW_WEBHOOK_TOKEN", resp["parameters"]["responseBody"])

        ok_resp05 = self.nodes05["返回提取摘要响应"]
        self.assertEqual(ok_resp05["parameters"]["respondWith"], "json")
        self.assertIn("$json.response", ok_resp05["parameters"]["responseBody"])
        self.assertIn("$json.httpStatus", ok_resp05["parameters"]["options"]["responseCode"])
        ok_resp06 = self.nodes06["返回对比精简响应"]
        self.assertEqual(ok_resp06["parameters"]["respondWith"], "json")
        self.assertIn("$json.response", ok_resp06["parameters"]["responseBody"])
        self.assertIn("$json.httpStatus", ok_resp06["parameters"]["options"]["responseCode"])

        combined05 = " ".join(
            [self.text05] + [n.get("notes", "") for n in self.wf05["nodes"]]
        )
        for keyword in [
            "章节识别",
            "证据检索",
            "结构化提取",
            "Schema 校验",
            "引文核验",
            "引用核验",
            "数值单位校验",
            "人工复核门禁",
            "pending",
        ]:
            self.assertIn(keyword, combined05, f"Missing extraction stage keyword: {keyword}")

        combined06 = " ".join([self.text06] + [n.get("notes", "") for n in self.wf06["nodes"]])
        for keyword in [
            "指标标准化",
            "可比性",
            "四类对比矩阵",
            "三层研究空白",
            "不可比",
            "复核状态",
            "项目隔离",
        ]:
            self.assertIn(keyword, combined06, f"Missing comparison keyword: {keyword}")

    def test_node_names_versions_canvas_and_connections(self) -> None:
        expected05 = {
            "Webhook 触发": ("n8n-nodes-base.webhook", 2),
            "鉴权与参数校验": ("n8n-nodes-base.code", 2),
            "是否通过鉴权与校验": ("n8n-nodes-base.if", 2.2),
            "返回鉴权或参数错误": ("n8n-nodes-base.respondToWebhook", 1.5),
            "读取提取任务": ("n8n-nodes-base.httpRequest", 4.2),
            "解析任务状态与待提取论文": ("n8n-nodes-base.code", 2),
            "是否已取消": ("n8n-nodes-base.if", 2.2),
            "是否有待处理论文": ("n8n-nodes-base.if", 2.2),
            "拆分待提取论文ID": ("n8n-nodes-base.code", 2),
            "逐篇提取论文循环": ("n8n-nodes-base.splitInBatches", 3),
            "调用单篇提取接口": ("n8n-nodes-base.httpRequest", 4.2),
            "整理单篇提取结果": ("n8n-nodes-base.code", 2),
            "是否单篇提取成功": ("n8n-nodes-base.if", 2.2),
            "记录单篇成功": ("n8n-nodes-base.code", 2),
            "记录单篇失败": ("n8n-nodes-base.code", 2),
            "汇总提取任务结果": ("n8n-nodes-base.code", 2),
            "返回提取摘要响应": ("n8n-nodes-base.respondToWebhook", 1.5),
        }
        expected06 = {
            "Webhook 触发": ("n8n-nodes-base.webhook", 2),
            "鉴权与参数校验": ("n8n-nodes-base.code", 2),
            "是否通过鉴权与校验": ("n8n-nodes-base.if", 2.2),
            "返回鉴权或参数错误": ("n8n-nodes-base.respondToWebhook", 1.5),
            "读取对比上下文": ("n8n-nodes-base.httpRequest", 4.2),
            "解析待比较论文与复核状态": ("n8n-nodes-base.code", 2),
            "是否可执行对比": ("n8n-nodes-base.if", 2.2),
            "调用对比执行接口": ("n8n-nodes-base.httpRequest", 4.2),
            "解析对比执行结果": ("n8n-nodes-base.code", 2),
            "处理对比异常与失败回写": ("n8n-nodes-base.code", 2),
            "汇总对比精简响应": ("n8n-nodes-base.code", 2),
            "返回对比精简响应": ("n8n-nodes-base.respondToWebhook", 1.5),
        }
        for wf_name, wf, expected, functional, stickies in [
            ("05", self.wf05, expected05, self.functional05, self.stickies05),
            ("06", self.wf06, expected06, self.functional06, self.stickies06),
        ]:
            self.assertEqual(len(functional), len(expected), wf_name)
            self.assertGreaterEqual(len(stickies), 3, wf_name)
            seen_ids: set[str] = set()
            for node in wf["nodes"]:
                self.assertNotIn(node["id"], seen_ids, f"Duplicate node id in {wf_name}: {node['id']}")
                seen_ids.add(node["id"])
                uuid.UUID(node["id"])
                self.assertTrue(CJK_RE.search(node["name"]), f"Node name must be Chinese in {wf_name}: {node['name']}")
                if node["type"] != "n8n-nodes-base.stickyNote":
                    self.assertTrue(node.get("notes", "").strip(), f"Missing notes: {node['name']}")
                if node["type"] == "n8n-nodes-base.webhook":
                    uuid.UUID(node["webhookId"])
                if node["type"] == "n8n-nodes-base.code":
                    code = node["parameters"]["jsCode"]
                    for forbidden in ["require(", "fetch(", "console.", "eval(", "process."]:
                        self.assertNotIn(forbidden, code, f"Forbidden JS API in {node['name']}: {forbidden}")
                    self.assertNotIn(node["parameters"].get("mode"), [None, ""])
            for name, (node_type, version) in expected.items():
                self.assertIn(name, node_map(wf), f"Missing node in {wf_name}: {name}")
                self.assertEqual(node_map(wf)[name]["type"], node_type)
                self.assertEqual(node_map(wf)[name]["typeVersion"], version)

            # Canvas: no functional node overlap, stickies disjoint, ordered left-to-right.
            for i, a in enumerate(functional):
                ax, ay = a["position"]
                for b in functional[i + 1 :]:
                    bx, by = b["position"]
                    self.assertFalse(
                        abs(ax - bx) < 180 and abs(ay - by) < 110,
                        f"Functional nodes overlap in {wf_name}: {a['name']} / {b['name']}",
                    )
            for i, a in enumerate(stickies):
                ax, ay = a["position"]
                aw, ah = a["parameters"]["width"], a["parameters"]["height"]
                for b in stickies[i + 1 :]:
                    bx, by = b["position"]
                    bw, bh = b["parameters"]["width"], b["parameters"]["height"]
                    disjoint = ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay
                    self.assertTrue(disjoint, f"Sticky notes overlap in {wf_name}: {a['name']} / {b['name']}")

            conns = wf["connections"]
            names = set(node_map(wf))
            for source, outputs in conns.items():
                self.assertIn(source, names, f"Dangling source in {wf_name}: {source}")
                for output_list in outputs.get("main", []):
                    self.assertIsInstance(output_list, list)
                    for edge in output_list:
                        self.assertIn(edge["node"], names, f"Dangling target in {wf_name}: {edge['node']}")
                        self.assertEqual(edge["type"], "main")

            # Every functional node reachable from Webhook; sticky notes never wired.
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
            functional_names = {n["name"] for n in functional}
            self.assertEqual(reachable, functional_names, f"Unreachable/orphan nodes in {wf_name}")
            for sticky in stickies:
                self.assertNotIn(sticky["name"], conns, "Sticky note must not be wired")

        # 05 specific wiring: canceled/empty branches and loop-back failure isolation.
        def targets(wf: dict, name: str, index: int) -> list[str]:
            outputs = wf["connections"].get(name, {}).get("main", [])
            if index >= len(outputs):
                return []
            return [edge["node"] for edge in outputs[index]]

        self.assertEqual(targets(self.wf05, "是否通过鉴权与校验", 0), ["读取提取任务"])
        self.assertEqual(targets(self.wf05, "是否通过鉴权与校验", 1), ["返回鉴权或参数错误"])
        self.assertEqual(targets(self.wf05, "解析任务状态与待提取论文", 0), ["是否已取消"])
        self.assertEqual(targets(self.wf05, "是否已取消", 0), ["汇总提取任务结果"])
        self.assertEqual(targets(self.wf05, "是否已取消", 1), ["是否有待处理论文"])
        self.assertEqual(targets(self.wf05, "是否有待处理论文", 0), ["拆分待提取论文ID"])
        self.assertEqual(targets(self.wf05, "是否有待处理论文", 1), ["汇总提取任务结果"])
        self.assertEqual(targets(self.wf05, "拆分待提取论文ID", 0), ["逐篇提取论文循环"])
        self.assertEqual(targets(self.wf05, "逐篇提取论文循环", 0), ["汇总提取任务结果"])
        self.assertEqual(targets(self.wf05, "逐篇提取论文循环", 1), ["调用单篇提取接口"])
        self.assertEqual(targets(self.wf05, "调用单篇提取接口", 0), ["整理单篇提取结果"])
        self.assertEqual(targets(self.wf05, "整理单篇提取结果", 0), ["是否单篇提取成功"])
        self.assertEqual(targets(self.wf05, "是否单篇提取成功", 0), ["记录单篇成功"])
        self.assertEqual(targets(self.wf05, "是否单篇提取成功", 1), ["记录单篇失败"])
        self.assertEqual(targets(self.wf05, "记录单篇成功", 0), ["逐篇提取论文循环"])
        self.assertEqual(targets(self.wf05, "记录单篇失败", 0), ["逐篇提取论文循环"])
        self.assertEqual(targets(self.wf05, "汇总提取任务结果", 0), ["返回提取摘要响应"])

        # 06 specific wiring: exception branch and response convergence.
        self.assertEqual(targets(self.wf06, "是否通过鉴权与校验", 0), ["读取对比上下文"])
        self.assertEqual(targets(self.wf06, "是否通过鉴权与校验", 1), ["返回鉴权或参数错误"])
        self.assertEqual(targets(self.wf06, "读取对比上下文", 0), ["解析待比较论文与复核状态"])
        self.assertEqual(targets(self.wf06, "解析待比较论文与复核状态", 0), ["是否可执行对比"])
        self.assertEqual(targets(self.wf06, "是否可执行对比", 0), ["调用对比执行接口"])
        self.assertEqual(targets(self.wf06, "是否可执行对比", 1), ["处理对比异常与失败回写"])
        self.assertEqual(targets(self.wf06, "调用对比执行接口", 0), ["解析对比执行结果"])
        self.assertEqual(targets(self.wf06, "解析对比执行结果", 0), ["汇总对比精简响应"])
        self.assertEqual(targets(self.wf06, "处理对比异常与失败回写", 0), ["汇总对比精简响应"])
        self.assertEqual(targets(self.wf06, "汇总对比精简响应", 0), ["返回对比精简响应"])

        # Left-to-right ordering of the main chain on both canvases.
        ordered05 = [
            "Webhook 触发",
            "鉴权与参数校验",
            "是否通过鉴权与校验",
            "读取提取任务",
            "解析任务状态与待提取论文",
            "是否已取消",
            "是否有待处理论文",
            "拆分待提取论文ID",
            "逐篇提取论文循环",
            "调用单篇提取接口",
            "整理单篇提取结果",
            "是否单篇提取成功",
            "记录单篇成功",
        ]
        xs05 = [self.nodes05[name]["position"][0] for name in ordered05]
        self.assertEqual(xs05, sorted(xs05))
        self.assertEqual(len(xs05), len(set(xs05)))
        ordered06 = [
            "Webhook 触发",
            "鉴权与参数校验",
            "是否通过鉴权与校验",
            "读取对比上下文",
            "解析待比较论文与复核状态",
            "是否可执行对比",
            "调用对比执行接口",
            "解析对比执行结果",
            "汇总对比精简响应",
            "返回对比精简响应",
        ]
        xs06 = [self.nodes06[name]["position"][0] for name in ordered06]
        self.assertEqual(xs06, sorted(xs06))
        self.assertEqual(len(xs06), len(set(xs06)))
        self.assertGreater(self.nodes05["返回鉴权或参数错误"]["position"][1], self.nodes05["是否通过鉴权与校验"]["position"][1])
        self.assertGreater(self.nodes06["返回鉴权或参数错误"]["position"][1], self.nodes06["是否通过鉴权与校验"]["position"][1])
        self.assertGreater(self.nodes06["处理对比异常与失败回写"]["position"][1], self.nodes06["是否可执行对比"]["position"][1])

    def test_existing_p01_to_p04_workflows_unchanged(self) -> None:
        for relative_path, expected_hash in EXISTING_WORKFLOW_HASHES.items():
            path = ROOT / relative_path
            self.assertTrue(path.is_file(), f"Missing existing workflow: {relative_path}")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(actual, expected_hash, f"Existing workflow was modified: {relative_path}")


class ExtractionWorkflowLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.wf = load_workflow(WF05_PATH)
        self.nodes = node_map(self.wf)
        self.auth_js = self.nodes["鉴权与参数校验"]["parameters"]["jsCode"]
        self.parse_js = self.nodes["解析任务状态与待提取论文"]["parameters"]["jsCode"]
        self.split_js = self.nodes["拆分待提取论文ID"]["parameters"]["jsCode"]
        self.classify_js = self.nodes["整理单篇提取结果"]["parameters"]["jsCode"]
        self.record_ok_js = self.nodes["记录单篇成功"]["parameters"]["jsCode"]
        self.record_fail_js = self.nodes["记录单篇失败"]["parameters"]["jsCode"]
        self.summary_js = self.nodes["汇总提取任务结果"]["parameters"]["jsCode"]

    def _auth_case(
        self,
        *,
        body: object = _UNSET,
        headers: dict | None = None,
        env_token: str | None = VALID_TOKEN,
        env_backend: str | None = None,
        block_env: bool = False,
    ) -> dict:
        env: dict[str, str] = {}
        if env_token is not None:
            env["RESEARCHFLOW_WEBHOOK_TOKEN"] = env_token
        if env_backend is not None:
            env["RESEARCHFLOW_BACKEND_URL"] = env_backend
        default_body = {"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID}
        return {
            "env": env,
            "blockEnv": block_env,
            "items": [{"headers": headers if headers is not None else {"X-ResearchFlow-Token": VALID_TOKEN}, "body": default_body if body is _UNSET else body}],
        }

    def _auth(self, cases: list[dict]) -> list[dict]:
        return [case[0] for case in run_js_cases(self.auth_js, cases)]

    def test_auth_accepts_valid_request_defaults_and_drops_unknown_fields(self) -> None:
        cases = [
            self._auth_case(),
            self._auth_case(
                headers={"x-researchflow-token": VALID_TOKEN},
                body={
                    "jobId": VALID_JOB_ID,
                    "projectId": VALID_PROJECT_ID,
                    "documentIds": [DOC_A, DOC_B, DOC_A],
                    "pdfBase64": "SECRET_FULLTEXT_A",
                    "apiKey": "SECRET_API_KEY",
                    "textContent": "SECRET_FULLTEXT_B",
                    "unknownNested": {"secret": "SECRET_NESTED"},
                },
            ),
            self._auth_case(
                body={"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "workbenchUrl": "http://localhost:8765"},
            ),
        ]
        out = self._auth(cases)
        self.assertEqual(
            out[0],
            {
                "allowed": True,
                "statusCode": 200,
                "errorCode": "",
                "reason": "ok",
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "backendUrl": VALID_URL,
                "documentIds": [],
            },
        )
        self.assertEqual(out[1]["documentIds"], [DOC_A, DOC_B])
        self.assertEqual(out[2]["backendUrl"], "http://localhost:8765")
        self.assertEqual(set(out[0]), set(out[1]))
        assert_no_sentinel(
            self,
            out,
            ["SECRET_FULLTEXT_A", "SECRET_FULLTEXT_B", "SECRET_API_KEY", "SECRET_NESTED", VALID_TOKEN],
        )

    def test_auth_backend_env_precedence_and_loopback_validation(self) -> None:
        cases = [
            self._auth_case(env_backend="http://127.0.0.1:9999", body={"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "workbenchUrl": "http://localhost:8765"}),
            self._auth_case(env_backend="http://127.0.0.1:9999/", body={"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID}),
            self._auth_case(env_backend="https://evil.example.com", body={"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID}),
        ]
        out = self._auth(cases)
        self.assertEqual(out[0]["backendUrl"], "http://127.0.0.1:9999")
        self.assertEqual(out[1]["backendUrl"], "http://127.0.0.1:9999")
        self.assertEqual(out[2]["backendUrl"], VALID_URL)
        self.assertTrue(all(p["allowed"] for p in out))

        for header in ["X-ResearchFlow-Token", "x-researchflow-token", "X-RESEARCHFLOW-TOKEN"]:
            out = self._auth([self._auth_case(headers={header: VALID_TOKEN})])
            self.assertTrue(out[0]["allowed"], header)

        bad_urls = [
            "http://example.com:8765",
            "https://127.0.0.1:8765",
            "http://127.0.0.1:8765/",
            "http://127.0.0.1:8765/api",
            "http://127.0.0.1:8765?x=1",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://user:pass@127.0.0.1:8765",
            "http://[::1]:8765",
            "file:///etc/passwd",
            "",
        ]
        cases = [
            self._auth_case(body={"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "workbenchUrl": url})
            for url in bad_urls
        ]
        out = self._auth(cases)
        for payload, url in zip(out, bad_urls):
            self.assertFalse(payload["allowed"], f"Bad URL accepted: {url!r}")
            if url != "":
                self.assertEqual(payload["statusCode"], 400)
                self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
                self.assertEqual(payload["reason"], "invalid_workbench_url")

        valid_urls = ["http://127.0.0.1:1", "http://localhost:65535", "http://localhost:8765"]
        out = self._auth([
            self._auth_case(body={"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "workbenchUrl": url})
            for url in valid_urls
        ])
        for payload, url in zip(out, valid_urls):
            self.assertTrue(payload["allowed"], url)
            self.assertEqual(payload["backendUrl"], url)

    def test_auth_rejects_bad_tokens_with_401_without_leak(self) -> None:
        cases = [
            self._auth_case(env_token=None),
            self._auth_case(env_token=""),
            self._auth_case(env_token="   "),
            self._auth_case(headers={}),
            self._auth_case(headers={"x-researchflow-token": ""}),
            self._auth_case(headers={"x-researchflow-token": [VALID_TOKEN]}),
            self._auth_case(headers={"x-researchflow-token": "rf_test_token_" + "B" * 24}),
            self._auth_case(headers={"x-researchflow-token": VALID_TOKEN.lower()}),
            self._auth_case(headers={"x-researchflow-token": VALID_TOKEN + "x"}),
            self._auth_case(block_env=True),
        ]
        expected_reasons = [
            "missing_server_token",
            "missing_server_token",
            "missing_server_token",
            "missing_request_token",
            "missing_request_token",
            "missing_request_token",
            "invalid_token",
            "invalid_token",
            "invalid_token",
            "env_access_blocked",
        ]
        out = self._auth(cases)
        for payload, reason in zip(out, expected_reasons):
            self.assertFalse(payload["allowed"], reason)
            self.assertEqual(payload["statusCode"], 401)
            self.assertEqual(payload["errorCode"], "UNAUTHORIZED")
            self.assertEqual(payload["reason"], reason)
            self.assertEqual(payload["jobId"], "")
            self.assertEqual(payload["backendUrl"], "")
            assert_no_sentinel(self, payload, [VALID_TOKEN, "rf_test_token_"])

    def test_auth_rejects_invalid_ids_and_document_lists_with_400(self) -> None:
        bad_bodies = [
            ({"jobId": "A" * 32, "projectId": VALID_PROJECT_ID}, "invalid_job_id"),
            ({"jobId": "a" * 31, "projectId": VALID_PROJECT_ID}, "invalid_job_id"),
            ({"jobId": VALID_JOB_ID, "projectId": "g" * 32}, "invalid_project_id"),
            ({"jobId": VALID_JOB_ID}, "invalid_project_id"),
            ({"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "documentIds": []}, "invalid_document_ids"),
            ({"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "documentIds": "not-array"}, "invalid_document_ids"),
            ({"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, "bad"]}, "invalid_document_ids"),
            ({"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, DOC_A, "E" * 32]}, "invalid_document_ids"),
        ]
        out = self._auth([self._auth_case(body=body) for body, _ in bad_bodies])
        for payload, (_, reason) in zip(out, bad_bodies):
            self.assertFalse(payload["allowed"])
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], reason)

        for body in [None, [], "body", 12]:
            payload = self._auth([self._auth_case(body=body, headers={"X-ResearchFlow-Token": VALID_TOKEN})])[0]
            self.assertFalse(payload["allowed"])
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["reason"], "invalid_job_id")

    def _parse_case(
        self,
        task_response: object,
        *,
        auth_document_ids: list[str] | None = None,
    ) -> dict:
        return {
            "items": [task_response],
            "refs": {
                "鉴权与参数校验": {
                    "allowed": True,
                    "jobId": VALID_JOB_ID,
                    "projectId": VALID_PROJECT_ID,
                    "backendUrl": VALID_URL,
                    "documentIds": auth_document_ids or [],
                }
            },
        }

    def test_parse_pending_documents_cancel_and_read_failures(self) -> None:
        cases = [
            self._parse_case({
                "status": "running",
                "documents": [
                    {"documentId": DOC_A, "status": "completed"},
                    {"documentId": DOC_B, "status": "pending"},
                    {"documentId": DOC_C, "status": "queued"},
                    {"documentId": "d" * 32, "status": "pending_review"},
                ],
                "warningsCount": 2,
            }),
            self._parse_case({
                "status": "running",
                "pendingDocumentIds": [DOC_C, DOC_C, DOC_A],
            }),
            self._parse_case({"status": "canceled", "documents": [{"documentId": DOC_A, "status": "pending"}]}),
            self._parse_case({"error": "SECRET_SERVER_TRACE", "code": "NOT_FOUND"}),
            self._parse_case({"statusCode": 404, "error": "SECRET_SERVER_TRACE", "code": "NOT_FOUND"}),
            self._parse_case({"status": "completed", "processedDocs": 2, "warningsCount": 3}),
            self._parse_case({"status": "completed", "documents": []}, auth_document_ids=[DOC_A, DOC_B]),
            self._parse_case({"status": "completed", "textContent": "SECRET_FULLTEXT", "apiKey": "SECRET_API_KEY", "documents": []}),
        ]
        out = [case[0] for case in run_js_cases(self.parse_js, cases)]
        self.assertEqual(out[0]["pendingDocumentIds"], [DOC_B, DOC_C])
        self.assertEqual(out[0]["existingProcessedDocs"], 2)
        self.assertEqual(out[0]["taskWarningsCount"], 2)
        self.assertTrue(out[0]["hasPending"])

        self.assertEqual(out[1]["pendingDocumentIds"], [DOC_C, DOC_A])

        self.assertTrue(out[2]["canceled"])
        self.assertEqual(out[2]["pendingDocumentIds"], [])
        self.assertFalse(out[2]["hasPending"])

        self.assertTrue(out[3]["readFailed"])
        self.assertEqual(out[3]["errorCode"], "NOT_FOUND")
        self.assertEqual(out[3]["pendingDocumentIds"], [])
        self.assertFalse(out[3]["hasPending"])

        self.assertTrue(out[4]["readFailed"])
        self.assertEqual(out[4]["errorCode"], "NOT_FOUND")

        self.assertEqual(out[5]["existingProcessedDocs"], 2)
        self.assertEqual(out[5]["taskWarningsCount"], 3)

        self.assertEqual(out[6]["pendingDocumentIds"], [DOC_A, DOC_B])

        assert_no_sentinel(self, out, ["SECRET_SERVER_TRACE", "SECRET_FULLTEXT", "SECRET_API_KEY"])

    def test_split_only_outputs_id_only_items(self) -> None:
        cases = [
            {
                "items": [{}],
                "refs": {
                    "解析任务状态与待提取论文": {
                        "jobId": VALID_JOB_ID,
                        "projectId": VALID_PROJECT_ID,
                        "pendingDocumentIds": [DOC_A, DOC_B, "bad"],
                        "secret": "SECRET",
                    }
                },
            }
        ]
        out = run_js_cases(self.split_js, cases)[0]
        self.assertEqual(
            out,
            [
                {"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "documentId": DOC_A},
                {"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "documentId": DOC_B},
            ],
        )
        for item in out:
            self.assertEqual(set(item), {"jobId", "projectId", "documentId"})

    def _classify(self, response: dict) -> dict:
        case = {
            "items": [response],
            "refs": {
                "拆分待提取论文ID": {
                    "__item": {
                        "jobId": VALID_JOB_ID,
                        "projectId": VALID_PROJECT_ID,
                        "documentId": DOC_A,
                    }
                }
            },
        }
        return run_js_cases(self.classify_js, [case], mode="runOnceForEachItem")[0]

    def test_classify_single_document_success_failure_and_privacy(self) -> None:
        ok = self._classify({
            "documentId": DOC_A,
            "status": "pending_review",
            "verificationStatus": "pending",
            "warningsCount": 2,
            "textContent": "SECRET_FULLTEXT",
        })
        self.assertTrue(ok["succeeded"])
        self.assertEqual(ok["errorCode"], "")
        self.assertEqual(ok["warningsCount"], 2)
        self.assertEqual(ok["verificationStatus"], "pending")
        self.assertFalse(ok["retryable"])

        ok2 = self._classify({"ok": True, "documentId": DOC_A, "warnings": ["w1", "w2", "w3"]})
        self.assertTrue(ok2["succeeded"])
        self.assertEqual(ok2["warningsCount"], 3)

        ok3 = self._classify({"status": "extracted", "extractionId": "e" * 32})
        self.assertTrue(ok3["succeeded"])

        failed = self._classify({"status": "failed", "errorCode": "EXTRACTION_TIMEOUT", "error": "SECRET_SERVER_TRACE"})
        self.assertFalse(failed["succeeded"])
        self.assertEqual(failed["errorCode"], "EXTRACTION_TIMEOUT")
        self.assertTrue(failed["retryable"])
        assert_no_sentinel(self, failed, ["SECRET_SERVER_TRACE"])

        error_item = self._classify({"error": "SECRET_NETWORK_TRACE", "code": "TEMPORARY_ERROR"})
        self.assertFalse(error_item["succeeded"])
        self.assertEqual(error_item["errorCode"], "TEMPORARY_ERROR")
        assert_no_sentinel(self, error_item, ["SECRET_NETWORK_TRACE"])

        cancelled = self._classify({"status": "cancelled"})
        self.assertFalse(cancelled["succeeded"])
        self.assertEqual(cancelled["errorCode"], "EXTRACTION_CANCELLED")

        invalid = self._classify({"status": "unknown_state"})
        self.assertFalse(invalid["succeeded"])
        self.assertEqual(invalid["errorCode"], "EXTRACTION_REQUEST_FAILED")

    def test_record_success_and_failure_keep_only_whitelisted_fields(self) -> None:
        success_case = {
            "items": [{
                "documentId": DOC_A,
                "succeeded": True,
                "verificationStatus": "pending",
                "warningsCount": 1,
                "textContent": "SECRET_FULLTEXT",
            }]
        }
        success = run_js_cases(self.record_ok_js, [success_case], mode="runOnceForEachItem")[0]
        self.assertEqual(
            success,
            {
                "documentId": DOC_A,
                "outcome": "processed",
                "errorCode": "",
                "warningsCount": 1,
                "verificationStatus": "pending",
            },
        )
        assert_no_sentinel(self, success, ["SECRET_FULLTEXT"])

        fail_case = {
            "items": [{
                "documentId": DOC_A,
                "succeeded": False,
                "errorCode": "bad code;DROP TABLE",
                "retryable": True,
                "warningsCount": 0,
                "error": "SECRET_SERVER_TRACE",
            }]
        }
        failure = run_js_cases(self.record_fail_js, [fail_case], mode="runOnceForEachItem")[0]
        self.assertEqual(
            failure,
            {
                "documentId": DOC_A,
                "outcome": "failed",
                "errorCode": "EXTRACTION_FAILED",
                "retryable": True,
                "warningsCount": 0,
            },
        )
        assert_no_sentinel(self, failure, ["SECRET_SERVER_TRACE", "bad code"])

    def _summary_case(
        self,
        *,
        parse: dict,
        rows: list[dict],
    ) -> dict:
        default_parse = {
            "jobId": VALID_JOB_ID,
            "projectId": VALID_PROJECT_ID,
            "backendUrl": VALID_URL,
            "jobStatus": "running",
            "canceled": False,
            "readFailed": False,
            "errorCode": "",
            "pendingDocumentIds": [DOC_A, DOC_B],
            "pendingCount": 2,
            "hasPending": True,
            "existingProcessedDocs": 0,
            "taskWarningsCount": 0,
        }
        default_parse.update(parse)
        return {
            "items": rows if rows else [{"jobId": VALID_JOB_ID}],
            "refs": {"解析任务状态与待提取论文": default_parse},
        }

    def test_summary_compact_response_and_partial_failure_status(self) -> None:
        cases = [
            self._summary_case(
                parse={},
                rows=[
                    {"documentId": DOC_A, "outcome": "processed", "errorCode": "", "warningsCount": 1},
                    {"documentId": DOC_B, "outcome": "processed", "errorCode": "", "warningsCount": 2},
                ],
            ),
            self._summary_case(
                parse={"existingProcessedDocs": 1, "taskWarningsCount": 1},
                rows=[
                    {"documentId": DOC_A, "outcome": "processed", "warningsCount": 1, "textContent": "SECRET_FULLTEXT"},
                    {"documentId": DOC_B, "outcome": "failed", "errorCode": "EXTRACTION_FAILED", "warningsCount": 0, "error": "SECRET_TRACE"},
                ],
            ),
            self._summary_case(
                parse={},
                rows=[
                    {"documentId": DOC_A, "outcome": "failed", "errorCode": "EXTRACTION_FAILED", "warningsCount": 0},
                ],
            ),
            self._summary_case(parse={"canceled": True, "pendingDocumentIds": [], "pendingCount": 0, "hasPending": False, "existingProcessedDocs": 1, "taskWarningsCount": 2}, rows=[]),
            self._summary_case(parse={"jobStatus": "completed", "pendingDocumentIds": [], "pendingCount": 0, "hasPending": False, "existingProcessedDocs": 3}, rows=[]),
            self._summary_case(parse={"jobStatus": "failed", "pendingDocumentIds": [], "pendingCount": 0, "hasPending": False}, rows=[]),
            self._summary_case(parse={"readFailed": True, "errorCode": "EXTRACTION_JOB_READ_FAILED", "pendingDocumentIds": [], "pendingCount": 0, "hasPending": False}, rows=[]),
        ]
        out = [case[0] for case in run_js_cases(self.summary_js, cases)]

        self.assertEqual(out[0]["httpStatus"], 200)
        self.assertEqual(out[0]["response"], {
            "jobId": VALID_JOB_ID,
            "status": "completed",
            "processedDocs": 2,
            "failedDocs": 0,
            "warningsCount": 3,
        })

        self.assertEqual(out[1]["httpStatus"], 200)
        self.assertEqual(out[1]["response"], {
            "jobId": VALID_JOB_ID,
            "status": "partial",
            "processedDocs": 2,
            "failedDocs": 1,
            "warningsCount": 2,
        })

        self.assertEqual(out[2]["httpStatus"], 502)
        self.assertEqual(out[2]["response"], {
            "jobId": VALID_JOB_ID,
            "status": "failed",
            "processedDocs": 0,
            "failedDocs": 1,
            "warningsCount": 0,
        })

        self.assertEqual(out[3]["httpStatus"], 200)
        self.assertEqual(out[3]["response"], {
            "jobId": VALID_JOB_ID,
            "status": "cancelled",
            "processedDocs": 1,
            "failedDocs": 0,
            "warningsCount": 2,
        })

        self.assertEqual(out[4]["httpStatus"], 200)
        self.assertEqual(out[4]["response"]["status"], "completed")
        self.assertEqual(out[4]["response"]["processedDocs"], 3)

        self.assertEqual(out[5]["httpStatus"], 502)
        self.assertEqual(out[5]["response"]["status"], "failed")

        self.assertEqual(out[6]["httpStatus"], 502)
        self.assertEqual(out[6]["response"]["status"], "failed")

        for payload in out:
            self.assertEqual(set(payload), {"httpStatus", "response"})
            self.assertEqual(set(payload["response"]), RESPONSE_05_KEYS)
            assert_no_sentinel(self, payload, ["SECRET_FULLTEXT", "SECRET_TRACE", VALID_TOKEN])


class ComparisonWorkflowLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.wf = load_workflow(WF06_PATH)
        self.nodes = node_map(self.wf)
        self.auth_js = self.nodes["鉴权与参数校验"]["parameters"]["jsCode"]
        self.parse_js = self.nodes["解析待比较论文与复核状态"]["parameters"]["jsCode"]
        self.exception_js = self.nodes["处理对比异常与失败回写"]["parameters"]["jsCode"]
        self.exec_js = self.nodes["解析对比执行结果"]["parameters"]["jsCode"]
        self.summary_js = self.nodes["汇总对比精简响应"]["parameters"]["jsCode"]

    def _auth_case(
        self,
        *,
        body: object = _UNSET,
        headers: dict | None = None,
        env_token: str | None = VALID_TOKEN,
        env_backend: str | None = None,
        block_env: bool = False,
    ) -> dict:
        env: dict[str, str] = {}
        if env_token is not None:
            env["RESEARCHFLOW_WEBHOOK_TOKEN"] = env_token
        if env_backend is not None:
            env["RESEARCHFLOW_BACKEND_URL"] = env_backend
        default_body = {
            "comparisonId": VALID_COMPARISON_ID,
            "projectId": VALID_PROJECT_ID,
            "documentIds": [DOC_A, DOC_B],
        }
        return {
            "env": env,
            "blockEnv": block_env,
            "items": [{"headers": headers if headers is not None else {"X-ResearchFlow-Token": VALID_TOKEN}, "body": default_body if body is _UNSET else body}],
        }

    def _auth(self, cases: list[dict]) -> list[dict]:
        return [case[0] for case in run_js_cases(self.auth_js, cases)]

    def test_auth_valid_id_only_and_drops_unknown_fields(self) -> None:
        cases = [
            self._auth_case(),
            self._auth_case(
                headers={"x-researchflow-token": VALID_TOKEN},
                body={
                    "comparisonId": VALID_COMPARISON_ID,
                    "projectId": VALID_PROJECT_ID,
                    "documentIds": [DOC_A, DOC_B, DOC_A],
                    "pdfBase64": "SECRET_FULLTEXT_A",
                    "apiKey": "SECRET_API_KEY",
                    "textContent": "SECRET_FULLTEXT_B",
                },
            ),
            self._auth_case(env_backend="http://127.0.0.1:9999", body={"comparisonId": VALID_COMPARISON_ID, "projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, DOC_B], "workbenchUrl": "http://localhost:8765"}),
        ]
        out = self._auth(cases)
        self.assertEqual(
            out[0],
            {
                "allowed": True,
                "statusCode": 200,
                "errorCode": "",
                "reason": "ok",
                "comparisonId": VALID_COMPARISON_ID,
                "projectId": VALID_PROJECT_ID,
                "backendUrl": VALID_URL,
                "documentIds": [DOC_A, DOC_B],
                "documentCount": 2,
            },
        )
        self.assertEqual(out[1]["documentIds"], [DOC_A, DOC_B])
        self.assertEqual(out[2]["backendUrl"], "http://127.0.0.1:9999")
        assert_no_sentinel(
            self,
            out,
            ["SECRET_FULLTEXT_A", "SECRET_FULLTEXT_B", "SECRET_API_KEY", VALID_TOKEN],
        )

    def test_auth_rejects_bad_token_ids_and_urls(self) -> None:
        auth_cases = [
            self._auth_case(env_token=None),
            self._auth_case(env_token=""),
            self._auth_case(headers={}),
            self._auth_case(headers={"x-researchflow-token": "rf_test_token_" + "B" * 24}),
            self._auth_case(block_env=True),
        ]
        out = self._auth(auth_cases)
        for payload, reason in zip(out, ["missing_server_token", "missing_server_token", "missing_request_token", "invalid_token", "env_access_blocked"]):
            self.assertFalse(payload["allowed"])
            self.assertEqual(payload["statusCode"], 401)
            self.assertEqual(payload["errorCode"], "UNAUTHORIZED")
            self.assertEqual(payload["reason"], reason)
            assert_no_sentinel(self, payload, [VALID_TOKEN, "rf_test_token_"])

        bad_bodies = [
            ({"projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, DOC_B]}, "invalid_comparison_id"),
            ({"comparisonId": "C" * 32, "projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, DOC_B]}, "invalid_comparison_id"),
            ({"comparisonId": VALID_COMPARISON_ID, "projectId": "bad", "documentIds": [DOC_A, DOC_B]}, "invalid_project_id"),
            ({"comparisonId": VALID_COMPARISON_ID, "projectId": VALID_PROJECT_ID}, "invalid_document_ids"),
            ({"comparisonId": VALID_COMPARISON_ID, "projectId": VALID_PROJECT_ID, "documentIds": []}, "invalid_document_ids"),
            ({"comparisonId": VALID_COMPARISON_ID, "projectId": VALID_PROJECT_ID, "documentIds": "x"}, "invalid_document_ids"),
            ({"comparisonId": VALID_COMPARISON_ID, "projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, "bad"]}, "invalid_document_ids"),
            ({"comparisonId": VALID_COMPARISON_ID, "projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, DOC_B], "workbenchUrl": "https://evil.example.com"}, "invalid_workbench_url"),
            ({"comparisonId": VALID_COMPARISON_ID, "projectId": VALID_PROJECT_ID, "documentIds": [DOC_A, DOC_B], "workbenchUrl": "http://127.0.0.1:8765/path"}, "invalid_workbench_url"),
        ]
        out = self._auth([self._auth_case(body=body) for body, _ in bad_bodies])
        for payload, (_, reason) in zip(out, bad_bodies):
            self.assertFalse(payload["allowed"])
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], reason)

    def _parse_case(self, context_response: object, document_ids: list[str] | None = None) -> dict:
        return {
            "items": [context_response],
            "refs": {
                "鉴权与参数校验": {
                    "allowed": True,
                    "comparisonId": VALID_COMPARISON_ID,
                    "projectId": VALID_PROJECT_ID,
                    "backendUrl": VALID_URL,
                    "documentIds": document_ids if document_ids is not None else [DOC_A, DOC_B],
                    "documentCount": 2,
                }
            },
        }

    def test_parse_context_review_gate_cancel_and_warnings(self) -> None:
        cases = [
            self._parse_case({
                "status": "queued",
                "documents": [
                    {"documentId": DOC_A, "verificationStatus": "pending"},
                    {"documentId": DOC_B, "verificationStatus": "verified"},
                ],
            }),
            self._parse_case({"error": "SECRET_SERVER_TRACE", "code": "NOT_FOUND"}),
            self._parse_case({"status": "queued", "documents": [{"documentId": DOC_A}, {"documentId": DOC_B}]}),
            self._parse_case({"status": "canceled", "documents": [{"documentId": DOC_A}]}),
            self._parse_case({"status": "queued", "documentIds": [DOC_A]}),
            self._parse_case({"status": "queued", "pendingReviewCount": 2}),
            self._parse_case({
                "status": "queued",
                "title": "SECRET_PAPER_TITLE",
                "textContent": "SECRET_FULLTEXT",
                "documents": [{"documentId": DOC_A, "verificationStatus": "pending", "quote": "SECRET_QUOTE"}],
            }),
        ]
        out = [case[0] for case in run_js_cases(self.parse_js, cases)]

        self.assertTrue(out[0]["contextAvailable"])
        self.assertTrue(out[0]["reviewChecked"])
        self.assertEqual(out[0]["reviewedCount"], 1)
        self.assertEqual(out[0]["pendingReviewCount"], 1)
        self.assertIn("PENDING_MANUAL_REVIEW", out[0]["warningCodes"])
        self.assertEqual(out[0]["documentIds"], [DOC_A, DOC_B])
        self.assertTrue(out[0]["readyToExecute"])

        self.assertFalse(out[1]["contextAvailable"])
        self.assertIn("CONTEXT_UNAVAILABLE", out[1]["warningCodes"])
        self.assertIn("REVIEW_STATUS_UNVERIFIED", out[1]["warningCodes"])
        self.assertTrue(out[1]["readyToExecute"])

        self.assertIn("REVIEW_STATUS_UNVERIFIED", out[2]["warningCodes"])
        self.assertTrue(out[2]["contextAvailable"])

        self.assertTrue(out[3]["canceled"])
        self.assertFalse(out[3]["readyToExecute"])
        self.assertIn("COMPARISON_CANCELLED", out[3]["warningCodes"])

        self.assertIn("DOCUMENT_SCOPE_MISMATCH", out[4]["warningCodes"])
        self.assertEqual(out[5]["pendingReviewCount"], 2)
        self.assertIn("PENDING_MANUAL_REVIEW", out[5]["warningCodes"])

        assert_no_sentinel(self, out, ["SECRET_SERVER_TRACE", "SECRET_PAPER_TITLE", "SECRET_FULLTEXT", "SECRET_QUOTE"])

    def _exception(self, parse_row: dict) -> dict:
        return run_js_cases(self.exception_js, [{"items": [parse_row]}])[0][0]

    def test_exception_branch_handles_cancel_and_failure_writeback(self) -> None:
        cancelled = self._exception({
            "comparisonId": VALID_COMPARISON_ID,
            "projectId": VALID_PROJECT_ID,
            "canceled": True,
            "documentCount": 2,
            "pendingReviewCount": 1,
            "warningCodes": ["COMPARISON_CANCELLED", "PENDING_MANUAL_REVIEW"],
            "warningsCount": 2,
            "error": "SECRET_TRACE",
        })
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["errorCode"], "")
        self.assertEqual(cancelled["httpStatus"], 200)
        self.assertIn("COMPARISON_CANCELLED", cancelled["warningCodes"])
        self.assertNotIn("COMPARISON_NOT_READY", cancelled["warningCodes"])
        assert_no_sentinel(self, cancelled, ["SECRET_TRACE"])

        failed = self._exception({
            "comparisonId": VALID_COMPARISON_ID,
            "projectId": VALID_PROJECT_ID,
            "canceled": False,
            "documentCount": 2,
            "pendingReviewCount": 1,
            "warningCodes": ["PENDING_MANUAL_REVIEW"],
            "warningsCount": 1,
            "textContent": "SECRET_FULLTEXT",
        })
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["errorCode"], "COMPARISON_NOT_READY")
        self.assertEqual(failed["httpStatus"], 400)
        self.assertIn("COMPARISON_NOT_READY", failed["warningCodes"])
        self.assertEqual(failed["matrixCount"], 0)
        self.assertEqual(failed["gapCount"], 0)
        assert_no_sentinel(self, failed, ["SECRET_FULLTEXT"])

    def _exec(self, response: object, context: dict | None = None) -> dict:
        default_context = {
            "comparisonId": VALID_COMPARISON_ID,
            "projectId": VALID_PROJECT_ID,
            "backendUrl": VALID_URL,
            "documentIds": [DOC_A, DOC_B],
            "documentCount": 2,
            "pendingReviewCount": 0,
            "warningCodes": [],
            "warningsCount": 0,
        }
        if context:
            default_context.update(context)
        return run_js_cases(
            self.exec_js,
            [{"items": [response], "refs": {"解析待比较论文与复核状态": default_context}}],
        )[0][0]

    def test_parse_execute_success_warning_codes_and_counts(self) -> None:
        success = self._exec({
            "ok": True,
            "status": "completed",
            "comparabilityCounts": {
                "comparable": 1,
                "partially_comparable": 1,
                "not_comparable": 1,
                "insufficient_information": 0,
            },
            "matrices": {"metric": [], "method": [], "outcome": [], "design": []},
            "gapAnalysis": {"evidence": [{"id": "g1"}], "method": [{"id": "g2"}], "outcome": []},
            "warnings": ["UNIT_NOT_CONVERTIBLE", {"code": "FS_RANGE_MISSING", "message": "SECRET_WARNING_TEXT"}],
            "warningsCount": 2,
            "matricesText": "SECRET_MATRIX_FULLTEXT",
            "papers": [{"title": "SECRET_TITLE", "quote": "SECRET_QUOTE"}],
        })
        self.assertEqual(success["status"], "completed")
        self.assertEqual(success["httpStatus"], 200)
        self.assertEqual(success["comparableCount"], 1)
        self.assertEqual(success["partiallyComparableCount"], 1)
        self.assertEqual(success["notComparableCount"], 1)
        self.assertEqual(success["insufficientInformationCount"], 0)
        self.assertEqual(success["matrixCount"], 4)
        self.assertEqual(success["gapCount"], 2)
        self.assertEqual(success["warningsCount"], 4)
        self.assertIn("NON_COMPARABLE_PRESENT", success["warningCodes"])
        self.assertIn("PARTIALLY_COMPARABLE_PRESENT", success["warningCodes"])
        self.assertIn("UNIT_NOT_CONVERTIBLE", success["warningCodes"])
        self.assertIn("FS_RANGE_MISSING", success["warningCodes"])
        assert_no_sentinel(
            self,
            success,
            ["SECRET_MATRIX_FULLTEXT", "SECRET_TITLE", "SECRET_QUOTE", "SECRET_WARNING_TEXT"],
        )

        from_docs = self._exec({
            "status": "completed",
            "documents": [
                {"documentId": DOC_A, "comparability": "comparable"},
                {"documentId": DOC_B, "comparability": "not_comparable"},
            ],
            "fourMatrices": [{"rows": []}, {"rows": []}, {"rows": []}, {"rows": []}],
            "researchGaps": [{"level": 1}, {"level": 2}, {"level": 3}],
            "extraFreeText": "SECRET_FULLTEXT",
        })
        self.assertEqual(from_docs["comparableCount"], 1)
        self.assertEqual(from_docs["notComparableCount"], 1)
        self.assertEqual(from_docs["matrixCount"], 4)
        self.assertEqual(from_docs["gapCount"], 3)
        self.assertIn("NON_COMPARABLE_PRESENT", from_docs["warningCodes"])
        assert_no_sentinel(self, from_docs, ["SECRET_FULLTEXT"])

        partial = self._exec({"ok": True, "status": "partial", "comparableCount": 1})
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["httpStatus"], 200)

        with_review = self._exec(
            {"ok": True, "status": "completed", "comparableCount": 2},
            context={"pendingReviewCount": 1},
        )
        self.assertIn("PENDING_MANUAL_REVIEW", with_review["warningCodes"])

        free_text_warning = self._exec({
            "ok": True,
            "status": "completed",
            "warnings": ["SECRET WARNING TEXT WITH SPACES"],
            "comparability": "not_comparable",
        })
        self.assertIn("NON_COMPARABLE_PRESENT", free_text_warning["warningCodes"])
        assert_no_sentinel(self, free_text_warning, ["SECRET WARNING TEXT"])

    def test_parse_execute_failure_branches(self) -> None:
        network_failure = self._exec(
            {"error": "SECRET_SERVER_TRACE", "code": "SERVICE_UNAVAILABLE"},
            context={"pendingReviewCount": 1, "warningCodes": ["PENDING_MANUAL_REVIEW"]},
        )
        self.assertEqual(network_failure["status"], "failed")
        self.assertEqual(network_failure["errorCode"], "SERVICE_UNAVAILABLE")
        self.assertEqual(network_failure["httpStatus"], 502)
        self.assertIn("PENDING_MANUAL_REVIEW", network_failure["warningCodes"])
        assert_no_sentinel(self, network_failure, ["SECRET_SERVER_TRACE"])

        http_failure = self._exec({"statusCode": 500, "error": "SECRET_SERVER_TRACE"})
        self.assertEqual(http_failure["status"], "failed")
        self.assertEqual(http_failure["errorCode"], "COMPARISON_EXECUTE_FAILED")
        self.assertEqual(http_failure["httpStatus"], 502)
        assert_no_sentinel(self, http_failure, ["SECRET_SERVER_TRACE"])

        business_failure = self._exec({"ok": False, "status": "failed", "errorCode": "INSUFFICIENT_DOCUMENTS", "error": "SECRET"})
        self.assertEqual(business_failure["status"], "failed")
        self.assertEqual(business_failure["errorCode"], "INSUFFICIENT_DOCUMENTS")
        self.assertEqual(business_failure["httpStatus"], 502)
        assert_no_sentinel(self, business_failure, ["SECRET"])

        bad_code = self._exec({"ok": False, "error": "bad text", "code": "bad code!"})
        self.assertEqual(bad_code["errorCode"], "COMPARISON_EXECUTE_FAILED")

    def _summary(self, row: dict) -> dict:
        return run_js_cases(self.summary_js, [{"items": [row]}])[0][0]

    def test_summary_whitelists_compact_response_and_http_status(self) -> None:
        base = {
            "comparisonId": VALID_COMPARISON_ID,
            "projectId": VALID_PROJECT_ID,
            "status": "completed",
            "errorCode": "",
            "documentCount": 2,
            "comparableCount": 1,
            "partiallyComparableCount": 1,
            "notComparableCount": 0,
            "insufficientInformationCount": 0,
            "pendingReviewCount": 1,
            "matrixCount": 4,
            "gapCount": 3,
            "warningsCount": 2,
            "warningCodes": ["PENDING_MANUAL_REVIEW", "PENDING_MANUAL_REVIEW", "bad code with spaces"],
            "httpStatus": 200,
        }
        out = self._summary({
            **base,
            "matrices": [{"text": "SECRET_MATRIX"}],
            "textContent": "SECRET_FULLTEXT",
            "apiKey": "SECRET_API_KEY",
        })
        self.assertEqual(out["httpStatus"], 200)
        self.assertEqual(set(out["response"]), RESPONSE_06_KEYS)
        self.assertEqual(out["response"]["comparisonId"], VALID_COMPARISON_ID)
        self.assertEqual(out["response"]["projectId"], VALID_PROJECT_ID)
        self.assertEqual(out["response"]["status"], "completed")
        self.assertEqual(out["response"]["warningCodes"], ["PENDING_MANUAL_REVIEW"])
        self.assertEqual(out["response"]["warningsCount"], 2)
        self.assertEqual(out["response"]["matrixCount"], 4)
        self.assertEqual(out["response"]["gapCount"], 3)
        assert_no_sentinel(self, out, ["SECRET_MATRIX", "SECRET_FULLTEXT", "SECRET_API_KEY", "bad code"])

        failed = self._summary({**base, "status": "failed", "errorCode": "comparison_execute_failed", "httpStatus": 502})
        self.assertEqual(failed["httpStatus"], 502)
        self.assertEqual(failed["response"]["status"], "failed")
        self.assertEqual(failed["response"]["errorCode"], "COMPARISON_EXECUTE_FAILED")

        cancelled = self._summary({**base, "status": "cancelled", "errorCode": "", "httpStatus": 200})
        self.assertEqual(cancelled["response"]["status"], "cancelled")

        bad_status = self._summary({**base, "status": "weird", "errorCode": "bad code!", "httpStatus": 999})
        self.assertEqual(bad_status["response"]["status"], "failed")
        self.assertEqual(bad_status["response"]["errorCode"], "")
        self.assertEqual(bad_status["httpStatus"], 502)

        empty = self._summary({})
        self.assertEqual(set(empty["response"]), RESPONSE_06_KEYS)
        self.assertEqual(empty["response"]["status"], "failed")
        self.assertEqual(empty["httpStatus"], 502)
        self.assertEqual(empty["response"]["warningCodes"], [])


class N8nImportIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(N8N_BIN.exists(), "Local .n8n-runtime binary not installed")
    def test_real_n8n_import_both_p3_workflows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rf-n8n-p3-import-") as tmpdir:
            env = os.environ.copy()
            env.update(
                {
                    "N8N_USER_FOLDER": tmpdir,
                    "N8N_DIAGNOSTICS_ENABLED": "false",
                    "N8N_PERSONALIZATION_ENABLED": "false",
                    "N8N_VERSION_NOTIFICATIONS_ENABLED": "false",
                }
            )
            for workflow_path in [WF05_PATH, WF06_PATH]:
                proc = subprocess.run(
                    [str(N8N_BIN), "import:workflow", f"--input={workflow_path}"],
                    cwd=str(ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"n8n import:workflow failed for {workflow_path.name} (rc={proc.returncode}):\n"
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
            self.assertIn("rfP3ExtractWf005", listing.stdout)
            self.assertIn("rfP3CompareWf006", listing.stdout)


if __name__ == "__main__":
    unittest.main()
