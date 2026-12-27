"""Validation, Node.js offline logic tests, and real n8n import tests for workflows/04-rag-query.json."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = ROOT / "workflows" / "04-rag-query.json"
N8N_BIN = ROOT / ".n8n-runtime" / "node_modules" / ".bin" / "n8n"

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HEX32_RE = re.compile(r"\b[0-9a-f]{32}\b")
URL_RE = re.compile(r"https?://[^\s'\"`)]+")
SECRET_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")

VALID_PROJECT_ID = "b" * 32
CHUNK_A = "c" * 32
CHUNK_B = "d" * 32
CHUNK_C = "e" * 32
DOC_A = "1" * 32
REPORT_A = "2" * 32
VALID_URL = "http://127.0.0.1:8765"
VALID_REQUEST_ID = "req_abc-123"
VALID_QUERY = "MEMS 压阻式压力传感器温度补偿方法有哪些？"
VALID_TOKEN = "rf_test_token_" + "A" * 24


def load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    return {node["name"]: node for node in workflow["nodes"]}


def run_auth_cases(js_code: str, cases: list[dict]) -> list[dict]:
    """Execute the real jsCode of 「鉴权与参数校验」 for a batch of cases in Node.js."""
    payload = {"jsCode": js_code, "cases": cases}
    runner = r"""
const input = JSON.parse(process.argv[1]);
const fn = new Function('$env', '$input', input.jsCode);
const results = [];
for (const item of input.cases) {
  const mockEnv = item.blockEnv
    ? new Proxy({}, {
        get() {
          throw new Error('access to env vars denied');
        },
      })
    : (item.envToken === null ? {} : { RESEARCHFLOW_WEBHOOK_TOKEN: item.envToken });
  const mockInput = {
    first() {
      return { json: { headers: item.headers, body: item.body } };
    },
  };
  const output = fn(mockEnv, mockInput);
  results.push(output[0] && output[0].json ? output[0].json : output);
}
process.stdout.write(JSON.stringify(results));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(proc.stdout)


def run_summary_cases(js_code: str, cases: list[dict]) -> list[dict]:
    """Execute the real jsCode of 「汇总候选ID与证据充分性判断」 for a batch of cases."""
    payload = {"jsCode": js_code, "cases": cases}
    runner = r"""
const input = JSON.parse(process.argv[1]);
const fn = new Function('$input', '$', input.jsCode);
const results = [];
for (const item of input.cases) {
  const mock$ = (name) => {
    if (name === '鉴权与参数校验') {
      if (item.authError) {
        throw new Error('missing auth');
      }
      return { first: () => ({ json: item.auth }) };
    }
    if (name === '调用查询分析') {
      if (item.qaError) {
        throw new Error('missing query analysis');
      }
      return { first: () => ({ json: item.queryAnalysis }) };
    }
    throw new Error('unexpected node ref: ' + name);
  };
  const mockInput = {
    first() {
      return { json: item.search };
    },
  };
  const output = fn(mockInput, mock$);
  results.push(output[0] && output[0].json ? output[0].json : output);
}
process.stdout.write(JSON.stringify(results));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(proc.stdout)


def run_aggregate_cases(js_code: str, cases: list[dict]) -> list[dict]:
    """Execute the real jsCode of 「脱敏汇总与返回响应」 for a batch of cases."""
    payload = {"jsCode": js_code, "cases": cases}
    runner = r"""
const input = JSON.parse(process.argv[1]);
const fn = new Function('$input', '$', input.jsCode);
const results = [];
for (const item of input.cases) {
  const mock$ = (name) => {
    if (name === '汇总候选ID与证据充分性判断') {
      return { first: () => ({ json: item.summary }) };
    }
    if (name === '鉴权与参数校验') {
      if (item.authError) {
        throw new Error('missing auth');
      }
      return { first: () => ({ json: item.auth || {} }) };
    }
    throw new Error('unexpected node ref: ' + name);
  };
  const mockInput = {
    first() {
      return { json: item.current };
    },
  };
  const output = fn(mockInput, mock$);
  results.push(output[0] && output[0].json ? output[0].json : output);
}
process.stdout.write(JSON.stringify(results));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return json.loads(proc.stdout)


class RagWorkflowStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.workflow = load_workflow()
        self.nodes = node_map(self.workflow)
        self.functional = [n for n in self.workflow["nodes"] if n["type"] != "n8n-nodes-base.stickyNote"]
        self.stickies = [n for n in self.workflow["nodes"] if n["type"] == "n8n-nodes-base.stickyNote"]

    def test_json_structure_and_fixed_id(self) -> None:
        self.assertEqual(self.workflow["id"], "rfP25RagQuery004")
        self.assertFalse(self.workflow["active"])
        self.assertEqual(self.workflow["pinData"], {})
        self.assertEqual(self.workflow["settings"].get("executionOrder"), "v1")
        self.assertEqual(self.workflow["tags"], [])
        self.assertTrue(CJK_RE.search(self.workflow["name"]))
        uuid.UUID(self.workflow["versionId"])

    def test_security_and_privacy_redlines(self) -> None:
        lower = self.raw_text.lower()
        self.assertIsNone(HEX32_RE.search(self.raw_text), "Found hardcoded 32-char hex literal")
        self.assertIsNone(SECRET_KEY_RE.search(self.raw_text), "Found potential API key")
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
            "error_message",
        ]:
            self.assertNotIn(forbidden, lower, f"Workflow JSON must not carry sensitive field: {forbidden}")

        for url in URL_RE.findall(self.raw_text):
            self.assertTrue(
                url.startswith("http://127.0.0.1") or url.startswith("http://localhost"),
                f"Unexpected non-loopback URL in workflow: {url}",
            )

        # 工作流里只能出现环境变量引用，绝不能出现真实令牌赋值
        self.assertNotRegex(self.raw_text, r"RESEARCHFLOW_WEBHOOK_TOKEN\s*[:=]\s*['\"](?!\$env)")

        # 所有 HTTP Request 节点必须从环境变量读取令牌，不得硬编码
        for node in self.functional:
            if node["type"] != "n8n-nodes-base.httpRequest":
                continue
            headers = {
                p.get("name"): p.get("value")
                for p in node["parameters"].get("headerParameters", {}).get("parameters", [])
            }
            self.assertEqual(
                headers,
                {"X-ResearchFlow-Token": "={{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}"},
                f"HTTP node must read token from env only: {node['name']}",
            )

    def test_required_nodes_versions_chinese_names_and_notes(self) -> None:
        expected_functional = {
            "Webhook 触发": ("n8n-nodes-base.webhook", 2),
            "鉴权与参数校验": ("n8n-nodes-base.code", 2),
            "是否通过校验": ("n8n-nodes-base.if", 2.2),
            "返回鉴权或参数错误": ("n8n-nodes-base.respondToWebhook", 1.5),
            "调用查询分析": ("n8n-nodes-base.httpRequest", 4.2),
            "调用检索与重排序": ("n8n-nodes-base.httpRequest", 4.2),
            "汇总候选ID与证据充分性判断": ("n8n-nodes-base.code", 2),
            "是否调用回答生成": ("n8n-nodes-base.if", 2.2),
            "调用 RAG 回答与引用核验": ("n8n-nodes-base.httpRequest", 4.2),
            "脱敏汇总与返回响应": ("n8n-nodes-base.code", 2),
            "返回 RAG 查询响应": ("n8n-nodes-base.respondToWebhook", 1.5),
        }
        self.assertEqual(len(self.functional), len(expected_functional))
        self.assertGreaterEqual(len(self.stickies), 2)

        seen_ids: set[str] = set()
        for node in self.workflow["nodes"]:
            self.assertNotIn(node["id"], seen_ids)
            seen_ids.add(node["id"])
            uuid.UUID(node["id"])
            self.assertTrue(CJK_RE.search(node["name"]), f"Node name not Chinese: {node['name']}")
            if node["type"] != "n8n-nodes-base.stickyNote":
                self.assertTrue(node.get("notes", "").strip(), f"Missing notes on {node['name']}")
                if node["type"] == "n8n-nodes-base.webhook":
                    uuid.UUID(node["webhookId"])

        for name, (ntype, version) in expected_functional.items():
            self.assertIn(name, self.nodes)
            self.assertEqual(self.nodes[name]["type"], ntype)
            self.assertEqual(self.nodes[name]["typeVersion"], version)

        for name in ["鉴权与参数校验", "汇总候选ID与证据充分性判断", "脱敏汇总与返回响应"]:
            self.assertEqual(self.nodes[name]["parameters"].get("mode"), "runOnceForAllItems")

    def test_canvas_layout_no_overlap_and_ordered(self) -> None:
        for i, a in enumerate(self.functional):
            ax, ay = a["position"]
            for b in self.functional[i + 1 :]:
                bx, by = b["position"]
                overlap_x = abs(ax - bx) < 180
                overlap_y = abs(ay - by) < 110
                self.assertFalse(overlap_x and overlap_y, f"Nodes overlap: {a['name']} and {b['name']}")

        ordered = [
            "Webhook 触发",
            "鉴权与参数校验",
            "是否通过校验",
            "调用查询分析",
            "调用检索与重排序",
            "汇总候选ID与证据充分性判断",
            "是否调用回答生成",
            "调用 RAG 回答与引用核验",
            "脱敏汇总与返回响应",
            "返回 RAG 查询响应",
        ]
        xs = [self.nodes[name]["position"][0] for name in ordered]
        self.assertEqual(xs, sorted(xs))
        self.assertEqual(len(xs), len(set(xs)))
        self.assertGreater(self.nodes["返回鉴权或参数错误"]["position"][1], self.nodes["是否通过校验"]["position"][1])

        for i, a in enumerate(self.stickies):
            ax, ay = a["position"]
            aw, ah = a["parameters"]["width"], a["parameters"]["height"]
            for b in self.stickies[i + 1 :]:
                bx, by = b["position"]
                bw, bh = b["parameters"]["width"], b["parameters"]["height"]
                disjoint = ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay
                self.assertTrue(disjoint, f"Sticky notes overlap: {a['name']} and {b['name']}")

    def test_webhook_respond_and_http_contracts(self) -> None:
        wh = self.nodes["Webhook 触发"]
        self.assertEqual(wh["parameters"]["httpMethod"], "POST")
        self.assertEqual(wh["parameters"]["path"], "researchflow-rag-query")
        self.assertEqual(wh["parameters"]["responseMode"], "responseNode")
        uuid.UUID(wh["webhookId"])

        err_resp = self.nodes["返回鉴权或参数错误"]
        self.assertEqual(err_resp["parameters"]["respondWith"], "json")
        self.assertIn("$json.statusCode", err_resp["parameters"]["options"]["responseCode"])
        err_body = err_resp["parameters"]["responseBody"]
        for token in ["accepted", "errorCode", "reason"]:
            self.assertIn(token, err_body)
        self.assertNotIn("providedToken", err_body)
        self.assertNotIn("RESEARCHFLOW_WEBHOOK_TOKEN", err_body)

        ok_resp = self.nodes["返回 RAG 查询响应"]
        self.assertEqual(ok_resp["parameters"]["respondWith"], "json")
        self.assertIn("$json.httpStatus", ok_resp["parameters"]["options"]["responseCode"])
        self.assertIn("$json.response", ok_resp["parameters"]["responseBody"])

        auth_if = self.nodes["是否通过校验"]
        conds = auth_if["parameters"]["conditions"]["conditions"]
        self.assertEqual(len(conds), 1)
        self.assertEqual(conds[0]["leftValue"], "={{ $json.allowed }}")
        self.assertIs(conds[0]["rightValue"], True)

        ask_if = self.nodes["是否调用回答生成"]
        conds = ask_if["parameters"]["conditions"]["conditions"]
        self.assertEqual(len(conds), 1)
        self.assertEqual(conds[0]["leftValue"], "={{ $json.shouldAsk }}")
        self.assertIs(conds[0]["rightValue"], True)

        analyze = self.nodes["调用查询分析"]
        self.assertEqual(analyze["parameters"]["method"], "POST")
        analyze_url = analyze["parameters"]["url"]
        for token in ["$json.workbenchUrl", "/api/projects/", "$json.projectId", "/knowledge/query-analyze"]:
            self.assertIn(token, analyze_url)
        self.assertNotIn("http://", analyze_url)
        analyze_body = analyze["parameters"]["jsonBody"]
        for token in ["query", "requestId", "useExpansion"]:
            self.assertIn(token, analyze_body)
        self.assertEqual(analyze["onError"], "continueRegularOutput")
        self.assertIs(analyze["retryOnFail"], False)
        self.assertEqual(analyze["parameters"]["options"]["timeout"], 30000)

        search = self.nodes["调用检索与重排序"]
        self.assertEqual(search["parameters"]["method"], "POST")
        search_url = search["parameters"]["url"]
        for token in ["workbenchUrl", "/api/projects/", "projectId", "/knowledge/search"]:
            self.assertIn(token, search_url)
        self.assertNotIn("http://", search_url)
        search_body = search["parameters"]["jsonBody"]
        for token in ["query", "topK", "searchMode", "rerankerMode", "useExpansion", "candidateK"]:
            self.assertIn(token, search_body)
        self.assertEqual(search["onError"], "continueRegularOutput")
        self.assertIs(search["retryOnFail"], False)
        self.assertEqual(search["parameters"]["options"]["timeout"], 60000)

        ask = self.nodes["调用 RAG 回答与引用核验"]
        self.assertEqual(ask["parameters"]["method"], "POST")
        ask_url = ask["parameters"]["url"]
        for token in ["$json.workbenchUrl", "/api/projects/", "$json.projectId", "/knowledge/ask"]:
            self.assertIn(token, ask_url)
        self.assertNotIn("http://", ask_url)
        ask_body = ask["parameters"]["jsonBody"]
        for token in [
            "query",
            "topK",
            "searchMode",
            "rerankerMode",
            "useExpansion",
            "candidateK",
            "answerMode",
            "confirmedLive",
            "responseStyle",
        ]:
            self.assertIn(token, ask_body)
        self.assertEqual(ask["onError"], "continueRegularOutput")
        self.assertIs(ask["retryOnFail"], False)
        self.assertEqual(ask["parameters"]["options"]["timeout"], 120000)

        for node in self.workflow["nodes"]:
            self.assertFalse(node.get("retryOnFail", False), f"retryOnFail must not be enabled: {node['name']}")
        for name in ["调用查询分析", "调用检索与重排序", "调用 RAG 回答与引用核验"]:
            self.assertIs(self.nodes[name]["retryOnFail"], False)
            self.assertEqual(self.nodes[name]["onError"], "continueRegularOutput")

        auth_js = self.nodes["鉴权与参数校验"]["parameters"]["jsCode"]
        for token in [
            "$env",
            "RESEARCHFLOW_WEBHOOK_TOKEN",
            "charCodeAt",
            "^",
            "|=",
            "x-researchflow-token",
            "constantTimeEqual",
            "loopbackUrlRe",
            "confirmedLive",
            "live_confirmation_required",
        ]:
            self.assertIn(token, auth_js)
        self.assertNotIn("require(", auth_js)
        self.assertNotIn("console.", auth_js)
        self.assertNotIn("fetch(", auth_js)

        summary_js = self.nodes["汇总候选ID与证据充分性判断"]["parameters"]["jsCode"]
        for token in ["evidenceCount", "chunkIds", "topScore", "insufficientHint", "shouldAsk"]:
            self.assertIn(token, summary_js)
        self.assertNotIn("require(", summary_js)
        self.assertNotIn("fetch(", summary_js)

        aggregate_js = self.nodes["脱敏汇总与返回响应"]["parameters"]["jsCode"]
        for token in [
            "insufficientEvidence",
            "citationCount",
            "rejectedCitations",
            "cacheHit",
            "stages",
            "timingsMs",
            "httpStatus",
            "response",
        ]:
            self.assertIn(token, aggregate_js)
        self.assertNotIn("require(", aggregate_js)
        self.assertNotIn("fetch(", aggregate_js)

    def test_connections_no_dangling_and_all_reachable(self) -> None:
        names = set(self.nodes)
        conns = self.workflow["connections"]
        for source, outputs in conns.items():
            self.assertIn(source, names, f"Connection source missing node: {source}")
            for output_list in outputs.get("main", []):
                self.assertIsInstance(output_list, list)
                for edge in output_list:
                    self.assertIn(edge["node"], names, f"Dangling edge target: {edge['node']}")
                    self.assertEqual(edge["type"], "main")

        def targets(name: str, idx: int) -> list[str]:
            outputs = conns.get(name, {}).get("main", [])
            if idx >= len(outputs):
                return []
            return [edge["node"] for edge in outputs[idx]]

        self.assertEqual(targets("Webhook 触发", 0), ["鉴权与参数校验"])
        self.assertEqual(targets("鉴权与参数校验", 0), ["是否通过校验"])
        self.assertEqual(targets("是否通过校验", 0), ["调用查询分析"])
        self.assertEqual(targets("是否通过校验", 1), ["返回鉴权或参数错误"])
        self.assertEqual(targets("调用查询分析", 0), ["调用检索与重排序"])
        self.assertEqual(targets("调用检索与重排序", 0), ["汇总候选ID与证据充分性判断"])
        self.assertEqual(targets("汇总候选ID与证据充分性判断", 0), ["是否调用回答生成"])
        self.assertEqual(targets("是否调用回答生成", 0), ["调用 RAG 回答与引用核验"])
        self.assertEqual(targets("是否调用回答生成", 1), ["脱敏汇总与返回响应"])
        self.assertEqual(targets("调用 RAG 回答与引用核验", 0), ["脱敏汇总与返回响应"])
        self.assertEqual(targets("脱敏汇总与返回响应", 0), ["返回 RAG 查询响应"])
        self.assertEqual(targets("返回 RAG 查询响应", 0), [])
        self.assertEqual(targets("返回鉴权或参数错误", 0), [])

        # Every functional node must be reachable from the Webhook (no orphan nodes)
        reachable: set[str] = set()
        stack = ["Webhook 触发"]
        while stack:
            current = stack.pop()
            if current in reachable:
                continue
            reachable.add(current)
            for output_list in conns.get(current, {}).get("main", []):
                for edge in output_list:
                    stack.append(edge["node"])
        functional_names = {n["name"] for n in self.functional}
        self.assertEqual(reachable, functional_names)
        for sticky in self.stickies:
            self.assertNotIn(sticky["name"], conns, "Sticky notes must not be wired")


class RagAuthNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        wf = load_workflow()
        self.nodes = node_map(wf)
        self.auth_js = self.nodes["鉴权与参数校验"]["parameters"]["jsCode"]

    def _body(self, **overrides) -> dict:
        data = {
            "projectId": VALID_PROJECT_ID,
            "requestId": VALID_REQUEST_ID,
            "query": VALID_QUERY,
            "workbenchUrl": VALID_URL,
        }
        data.update(overrides)
        return data

    def _case(
        self,
        *,
        body: object = None,
        headers: dict | None = None,
        env_token: str | None = VALID_TOKEN,
        block_env: bool = False,
        use_default_body: bool = True,
    ) -> dict:
        return {
            "envToken": env_token,
            "headers": headers if headers is not None else {"X-ResearchFlow-Token": VALID_TOKEN},
            "body": self._body() if use_default_body and body is None else body,
            "blockEnv": block_env,
        }

    def _run(self, cases: list[dict]) -> list[dict]:
        return run_auth_cases(self.auth_js, cases)

    def test_auth_valid_payload_defaults_and_drops_unknown_fields(self) -> None:
        cases = [
            self._case(),
            self._case(
                body=self._body(
                    topK=8,
                    searchMode="vector",
                    rerankerMode="cross_encoder",
                    useExpansion=False,
                    candidateK=30,
                    answerMode="live",
                    confirmedLive=True,
                    responseStyle="synthesis",
                    apiKey="SECRET_API_KEY_VALUE",
                    token="SECRET_TOKEN_VALUE",
                    textContent="SECRET FULLTEXT",
                    unknownNested={"secret": "SECRET_NESTED"},
                )
            ),
            self._case(body=self._body(query="  " + VALID_QUERY + "  ")),
        ]
        out = self._run(cases)
        self.assertEqual(
            out[0],
            {
                "allowed": True,
                "statusCode": 200,
                "errorCode": "",
                "reason": "ok",
                "requestId": VALID_REQUEST_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "query": VALID_QUERY,
                "topK": 5,
                "searchMode": "hybrid",
                "rerankerMode": "heuristic",
                "useExpansion": True,
                "candidateK": 20,
                "answerMode": "extractive",
                "confirmedLive": False,
                "responseStyle": "evidence",
            },
        )
        self.assertEqual(out[1]["topK"], 8)
        self.assertEqual(out[1]["searchMode"], "vector")
        self.assertEqual(out[1]["rerankerMode"], "cross_encoder")
        self.assertIs(out[1]["useExpansion"], False)
        self.assertEqual(out[1]["candidateK"], 30)
        self.assertEqual(out[1]["answerMode"], "live")
        self.assertIs(out[1]["confirmedLive"], True)
        self.assertEqual(out[1]["responseStyle"], "synthesis")
        serialized = json.dumps(out, ensure_ascii=False)
        for forbidden in [
            "SECRET_API_KEY_VALUE",
            "SECRET_TOKEN_VALUE",
            "SECRET FULLTEXT",
            "SECRET_NESTED",
            VALID_TOKEN,
        ]:
            self.assertNotIn(forbidden, serialized)
        self.assertEqual(out[2]["query"], VALID_QUERY)
        self.assertEqual(set(out[0]), set(out[1]))
        self.assertNotIn("apiKey", out[1])

    def test_auth_case_insensitive_header_and_loopback_forms(self) -> None:
        cases = []
        expected_urls = []
        for header_name in ["x-researchflow-token", "X-ResearchFlow-Token", "X-RESEARCHFLOW-TOKEN"]:
            for url in [
                "http://127.0.0.1:8765",
                "http://localhost:8765",
                "http://127.0.0.1:1",
                "http://localhost:65535",
            ]:
                expected_urls.append(url)
                cases.append(self._case(headers={header_name: VALID_TOKEN}, body=self._body(workbenchUrl=url)))
        out = self._run(cases)
        for payload, url in zip(out, expected_urls):
            self.assertTrue(payload["allowed"], f"Should accept loopback url={url}")
            self.assertEqual(payload["statusCode"], 200)
            self.assertEqual(payload["workbenchUrl"], url)

    def test_auth_rejects_bad_or_missing_tokens_with_401_without_leak(self) -> None:
        cases = [
            (self._case(env_token=None), "missing_server_token"),
            (self._case(env_token=""), "missing_server_token"),
            (self._case(env_token="   "), "missing_server_token"),
            (self._case(headers={}), "missing_request_token"),
            (self._case(headers={"x-researchflow-token": ""}), "missing_request_token"),
            (self._case(headers={"x-researchflow-token": [VALID_TOKEN]}), "missing_request_token"),
            (self._case(headers={"x-researchflow-token": "rf_test_token_" + "B" * 24}), "invalid_token"),
            (self._case(headers={"x-researchflow-token": VALID_TOKEN.lower()}), "invalid_token"),
            (self._case(headers={"x-researchflow-token": VALID_TOKEN + "x"}), "invalid_token"),
            (self._case(headers={"x-researchflow-token": VALID_TOKEN[:-1]}), "invalid_token"),
            (self._case(block_env=True), "env_access_blocked"),
        ]
        out = self._run([c for c, _ in cases])
        for payload, (_, expected_reason) in zip(out, cases):
            self.assertFalse(payload["allowed"], expected_reason)
            self.assertEqual(payload["statusCode"], 401)
            self.assertEqual(payload["errorCode"], "UNAUTHORIZED")
            self.assertEqual(payload["reason"], expected_reason)
            self.assertEqual(payload["projectId"], "")
            self.assertEqual(payload["workbenchUrl"], "")
            self.assertEqual(payload["query"], "")
            serialized = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(VALID_TOKEN, serialized)
            self.assertNotIn("rf_test_token_", serialized)

    def test_auth_rejects_invalid_ids_and_queries_with_400(self) -> None:
        cases = []
        expected = []
        bad_project_ids = [
            "A" * 32,
            "a" * 31,
            "a" * 33,
            str(uuid.uuid4()),
            "a" * 30 + "/x",
            "a" * 30 + " ",
            "",
            None,
            123,
        ]
        for bad in bad_project_ids:
            cases.append(self._case(body=self._body(projectId=bad)))
            expected.append("invalid_project_id")

        bad_request_ids = [
            "",
            None,
            "a" * 65,
            "../evil",
            "req with space",
            "<script>",
            "中文请求",
            "req/1",
            "req?x=1",
        ]
        for bad in bad_request_ids:
            cases.append(self._case(body=self._body(requestId=bad)))
            expected.append("invalid_request_id")

        for good_request_id in ["a", "A-z_09", "r" * 64]:
            cases.append(self._case(body=self._body(requestId=good_request_id)))
            expected.append("ok")

        bad_queries = [None, "", "   ", "x" * 1001, 123, ["query"]]
        for bad in bad_queries:
            cases.append(self._case(body=self._body(query=bad)))
            expected.append("invalid_query")

        for good_query in ["x" * 1000, "a" * 999]:
            cases.append(self._case(body=self._body(query=good_query)))
            expected.append("ok")

        out = self._run(cases)
        for payload, reason in zip(out, expected):
            if reason == "ok":
                self.assertTrue(payload["allowed"], f"Should accept valid case: {payload}")
                self.assertEqual(payload["statusCode"], 200)
            else:
                self.assertFalse(payload["allowed"], reason)
                self.assertEqual(payload["statusCode"], 400)
                self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
                self.assertEqual(payload["reason"], reason)

    def test_auth_rejects_invalid_ranges_and_modes_with_400(self) -> None:
        cases = []
        expected = []
        for bad in [0, 21, -1, 1.5, "5", True, [5]]:
            cases.append(self._case(body=self._body(topK=bad)))
            expected.append("invalid_top_k")
        for good in [1, 20]:
            cases.append(self._case(body=self._body(topK=good)))
            expected.append("ok")

        for bad in ["bm25", "hybrid2", "", 1]:
            cases.append(self._case(body=self._body(searchMode=bad)))
            expected.append("invalid_search_mode")
        for good in ["hybrid", "vector", "keyword"]:
            cases.append(self._case(body=self._body(searchMode=good)))
            expected.append("ok")

        for bad in ["cross-encoder", "llm", "", 1]:
            cases.append(self._case(body=self._body(rerankerMode=bad)))
            expected.append("invalid_reranker_mode")
        for good in ["heuristic", "none", "cross_encoder"]:
            cases.append(self._case(body=self._body(rerankerMode=good)))
            expected.append("ok")

        for bad in ["extractive2", "live_", "", 1]:
            cases.append(self._case(body=self._body(answerMode=bad)))
            expected.append("invalid_answer_mode")
        for good in ["extractive", "mock"]:
            cases.append(self._case(body=self._body(answerMode=good)))
            expected.append("ok")

        cases.append(self._case(body=self._body(answerMode="live")))
        expected.append("live_confirmation_required")
        cases.append(self._case(body=self._body(answerMode="live", confirmedLive=False)))
        expected.append("live_confirmation_required")
        cases.append(self._case(body=self._body(answerMode="live", confirmedLive="true")))
        expected.append("live_confirmation_required")
        cases.append(self._case(body=self._body(answerMode="live", confirmedLive=1)))
        expected.append("live_confirmation_required")
        cases.append(self._case(body=self._body(answerMode="live", confirmedLive=True)))
        expected.append("ok")

        for bad in ["true", 1, 0, {}, []]:
            cases.append(self._case(body=self._body(useExpansion=bad)))
            expected.append("invalid_use_expansion")
        cases.append(self._case(body=self._body(useExpansion=False)))
        expected.append("ok")

        for bad in [4, 51, 10.5, "20", True, [20]]:
            cases.append(self._case(body=self._body(candidateK=bad)))
            expected.append("invalid_candidate_k")
        for good in [5, 50]:
            cases.append(self._case(body=self._body(candidateK=good)))
            expected.append("ok")

        for bad in ["detailed", "concise", "", 1]:
            cases.append(self._case(body=self._body(responseStyle=bad)))
            expected.append("invalid_response_style")
        for good in ["quick", "evidence", "synthesis"]:
            cases.append(self._case(body=self._body(responseStyle=good)))
            expected.append("ok")

        out = self._run(cases)
        for payload, reason in zip(out, expected):
            if reason == "ok":
                self.assertTrue(payload["allowed"], f"Should accept valid case: {payload}")
            else:
                self.assertFalse(payload["allowed"], reason)
                self.assertEqual(payload["statusCode"], 400)
                self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
                self.assertEqual(payload["reason"], reason)

        live_ok = [p for p in out if p.get("answerMode") == "live" and p.get("allowed")]
        self.assertTrue(live_ok)
        self.assertTrue(all(p["confirmedLive"] is True for p in live_ok))
        extractive_ok = [
            p for p in out if p.get("allowed") and p.get("answerMode") == "extractive"
        ]
        self.assertTrue(all(p["confirmedLive"] is False for p in extractive_ok))

    def test_auth_ssrf_rejects_non_loopback_workbench_urls(self) -> None:
        bad_urls = [
            "http://example.com:8765",
            "https://127.0.0.1:8765",
            "https://localhost:8765",
            "http://127.0.0.1:8765/",
            "http://127.0.0.1:8765/api",
            "http://127.0.0.1:8765?x=1",
            "http://127.0.0.1:8765#frag",
            "http://127.0.0.1@example.com:8765",
            "http://127.0.0.1.example.com:8765",
            "http://[::1]:8765",
            "http://127.0.0.2:8765",
            "http://0.0.0.0:8765",
            "http://10.0.0.1:8765",
            "http://127.0.0.1",
            "http://127.0.0.1:",
            "http://127.0.0.1:0",
            "http://127.0.0.1:00",
            "http://127.0.0.1:01",
            "http://127.0.0.1:65536",
            "http://127.0.0.1:99999",
            "http://localhost",
            "http://localhost:",
            "http://localhost:0",
            "http://localhost:70000",
            "file:///etc/passwd",
            "file://127.0.0.1:8765",
            "127.0.0.1:8765",
            "http://127.0.0.1:8765 ",
            " http://127.0.0.1:8765",
            "http://user:pass@127.0.0.1:8765",
            "",
        ]
        cases = [self._case(body=self._body(workbenchUrl=url)) for url in bad_urls]
        for url in ["http://127.0.0.1:1", "http://localhost:65535", "http://localhost:8765"]:
            cases.append(self._case(body=self._body(workbenchUrl=url)))
        out = self._run(cases)
        for payload, url in zip(out[: len(bad_urls)], bad_urls):
            self.assertFalse(payload["allowed"], f"SSRF URL should be rejected: {url!r}")
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], "invalid_workbench_url")
        for payload in out[len(bad_urls) :]:
            self.assertTrue(payload["allowed"])

    def test_auth_missing_or_malformed_body(self) -> None:
        cases = [
            self._case(body=None, use_default_body=False),
            self._case(body=[], use_default_body=False),
            self._case(body="body", use_default_body=False),
            self._case(body=12, use_default_body=False),
        ]
        out = self._run(cases)
        for payload in out:
            self.assertFalse(payload["allowed"])
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], "invalid_project_id")


class RagSummaryNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        wf = load_workflow()
        self.nodes = node_map(wf)
        self.summary_js = self.nodes["汇总候选ID与证据充分性判断"]["parameters"]["jsCode"]
        self.auth = {
            "allowed": True,
            "requestId": VALID_REQUEST_ID,
            "projectId": VALID_PROJECT_ID,
            "workbenchUrl": VALID_URL,
            "query": VALID_QUERY,
        }

    def _case(
        self,
        search: object,
        *,
        query_analysis: object | None = None,
        auth: dict | None = None,
        auth_error: bool = False,
        qa_error: bool = False,
    ) -> dict:
        return {
            "search": search,
            "auth": self.auth if auth is None else auth,
            "queryAnalysis": query_analysis if query_analysis is not None else {},
            "authError": auth_error,
            "qaError": qa_error,
        }

    def _run(self, cases: list[dict]) -> list[dict]:
        return run_summary_cases(self.summary_js, cases)

    def test_summary_extracts_only_safe_fields_and_drops_original_text(self) -> None:
        search = {
            "projectId": VALID_PROJECT_ID,
            "query": VALID_QUERY,
            "chunks": [
                {
                    "chunkId": CHUNK_A,
                    "textContent": "SECRET ORIGINAL FULLTEXT A",
                    "quote": "SECRET QUOTE",
                    "score": 0.2,
                    "rerankScore": 0.85,
                    "evidenceId": "E01",
                    "apiKey": "SECRET_API_KEY",
                },
                {
                    "chunkId": CHUNK_B,
                    "textContent": "SECRET ORIGINAL FULLTEXT B",
                    "score": 0.4,
                    "rerankScore": 0.3,
                },
                {
                    "chunkId": CHUNK_A,
                    "textContent": "SECRET DUPLICATE",
                    "score": 0.9,
                    "rerankScore": 0.1,
                },
                {
                    "chunkId": "not-a-valid-chunk-id",
                    "textContent": "SECRET INVALID CHUNK",
                    "score": 0.99,
                    "rerankScore": 0.99,
                },
            ],
            "timingsMs": {
                "retrieval": 12.4,
                "reranking": 5.5,
                "total": 30,
                "generation": 99,
                "bogus": 777,
                "negative": -1,
                "text": "SECRET TIMING",
            },
            "insufficientHint": False,
            "error": "",
            "apiKey": "SECRET_ROOT_KEY",
            "textContent": "SECRET ROOT TEXT",
        }
        qa = {
            "originalQuery": VALID_QUERY,
            "language": "zh",
            "intents": ["numeric_query", "factual", "BAD INTENT", 123],
            "abbreviations": ["SVR", "MAE"],
            "numericTokens": ["0.09 kPa"],
            "expandedTerms": ["temperature compensation", "finite element simulation"],
            "mentionedFiles": ["secret_file.pdf"],
            "expandedQuery": "SECRET EXPANDED QUERY",
            "coreConcepts": [{"canonical": "SECRET CONCEPT"}],
        }
        out = self._run([self._case(search, query_analysis=qa)])[0]
        self.assertEqual(
            set(out),
            {
                "requestId",
                "projectId",
                "workbenchUrl",
                "evidenceCount",
                "chunkIds",
                "topScore",
                "insufficientHint",
                "searchFailed",
                "searchErrorCode",
                "searchTimingsMs",
                "queryAnalysis",
                "queryAnalysisFailed",
                "shouldAsk",
            },
        )
        self.assertTrue(out["shouldAsk"])
        self.assertEqual(out["requestId"], VALID_REQUEST_ID)
        self.assertEqual(out["projectId"], VALID_PROJECT_ID)
        self.assertEqual(out["workbenchUrl"], VALID_URL)
        self.assertEqual(out["evidenceCount"], 2)
        self.assertEqual(out["chunkIds"], [CHUNK_A, CHUNK_B])
        self.assertAlmostEqual(out["topScore"], 0.85)
        self.assertFalse(out["insufficientHint"])
        self.assertFalse(out["searchFailed"])
        self.assertEqual(out["searchErrorCode"], "")
        self.assertEqual(
            out["searchTimingsMs"],
            {"retrieval": 12, "reranking": 6, "generation": 99, "total": 30},
        )
        self.assertEqual(
            out["queryAnalysis"],
            {
                "available": True,
                "language": "zh",
                "intents": ["numeric_query", "factual"],
                "abbreviationCount": 2,
                "numericTokenCount": 1,
                "expandedTermCount": 2,
                "mentionedFileCount": 1,
            },
        )
        self.assertFalse(out["queryAnalysisFailed"])
        serialized = json.dumps(out, ensure_ascii=False)
        for forbidden in [
            "SECRET",
            "temperature compensation",
            "finite element simulation",
            "secret_file.pdf",
            "SVR",
            "0.09 kPa",
            "textContent",
            "apiKey",
            "chunks",
            "originalQuery",
        ]:
            self.assertNotIn(forbidden, serialized)

    def test_summary_no_evidence_and_search_failures(self) -> None:
        cases = [
            self._case({"chunks": [], "timingsMs": {"retrieval": 3}}),
            self._case({"chunks": [], "insufficientHint": True}),
            self._case({"error": "connect ECONNREFUSED 127.0.0.1:8765 SECRET", "code": "db_busy"}),
            self._case({"error": "Request failed SECRET"}),
            self._case({"projectId": VALID_PROJECT_ID, "chunks": None}),
        ]
        out = self._run(cases)

        empty = out[0]
        self.assertEqual(empty["evidenceCount"], 0)
        self.assertEqual(empty["chunkIds"], [])
        self.assertEqual(empty["topScore"], 0)
        self.assertTrue(empty["insufficientHint"])
        self.assertFalse(empty["searchFailed"])
        self.assertFalse(empty["shouldAsk"])
        self.assertEqual(empty["searchTimingsMs"], {"retrieval": 3})

        flagged = out[1]
        self.assertTrue(flagged["insufficientHint"])
        self.assertFalse(flagged["shouldAsk"])

        coded_error = out[2]
        self.assertTrue(coded_error["searchFailed"])
        self.assertEqual(coded_error["searchErrorCode"], "DB_BUSY")
        self.assertTrue(coded_error["insufficientHint"])
        self.assertFalse(coded_error["shouldAsk"])
        self.assertEqual(coded_error["evidenceCount"], 0)
        self.assertEqual(coded_error["chunkIds"], [])
        serialized = json.dumps(coded_error, ensure_ascii=False)
        self.assertNotIn("ECONNREFUSED", serialized)
        self.assertNotIn("SECRET", serialized)

        plain_error = out[3]
        self.assertTrue(plain_error["searchFailed"])
        self.assertEqual(plain_error["searchErrorCode"], "SEARCH_REQUEST_FAILED")
        self.assertFalse(plain_error["shouldAsk"])

        malformed = out[4]
        self.assertEqual(malformed["evidenceCount"], 0)
        self.assertTrue(malformed["insufficientHint"])
        self.assertFalse(malformed["shouldAsk"])

    def test_summary_query_analysis_failure_and_auth_gate(self) -> None:
        good_search = {
            "chunks": [{"chunkId": CHUNK_A, "score": 0.5, "textContent": "SECRET"}],
        }
        cases = [
            self._case(good_search, query_analysis={"error": "SECRET QA FAILURE"}, qa_error=False),
            self._case(good_search, qa_error=True),
            self._case(good_search, auth={**self.auth, "allowed": False}),
            self._case(good_search, auth_error=True),
        ]
        out = self._run(cases)

        qa_failed = out[0]
        self.assertTrue(qa_failed["shouldAsk"])
        self.assertTrue(qa_failed["queryAnalysisFailed"])
        self.assertFalse(qa_failed["queryAnalysis"]["available"])
        self.assertEqual(qa_failed["queryAnalysis"]["language"], "")
        self.assertNotIn("SECRET", json.dumps(qa_failed, ensure_ascii=False))

        qa_missing = out[1]
        self.assertFalse(qa_missing["queryAnalysis"]["available"])
        self.assertTrue(qa_missing["shouldAsk"])

        not_allowed = out[2]
        self.assertFalse(not_allowed["shouldAsk"])
        self.assertEqual(not_allowed["chunkIds"], [CHUNK_A])

        auth_missing = out[3]
        self.assertFalse(auth_missing["shouldAsk"])
        self.assertEqual(auth_missing["projectId"], "")
        self.assertEqual(auth_missing["workbenchUrl"], "")

    def test_summary_caps_and_dedupes_chunk_ids_and_scores(self) -> None:
        chunks = [
            {"chunkId": f"{i:032x}", "score": 0.01 * i}
            for i in range(1, 61)
        ]
        chunks.append({"chunkId": chunks[0]["chunkId"], "score": 0.9})
        search = {"chunks": chunks, "topScore": 0.9999999}
        out = self._run([self._case(search)])[0]
        self.assertEqual(len(out["chunkIds"]), 50)
        self.assertEqual(out["chunkIds"][0], f"{1:032x}")
        self.assertEqual(out["evidenceCount"], 60)
        self.assertAlmostEqual(out["topScore"], 1.0, places=6)

        fallback = self._run([self._case({"chunks": [{"chunkId": CHUNK_A, "score": "bad"}]})])[0]
        self.assertEqual(fallback["topScore"], 0)
        self.assertEqual(fallback["chunkIds"], [CHUNK_A])


class RagAggregateNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        wf = load_workflow()
        self.nodes = node_map(wf)
        self.aggregate_js = self.nodes["脱敏汇总与返回响应"]["parameters"]["jsCode"]
        self.auth = {
            "allowed": True,
            "requestId": VALID_REQUEST_ID,
            "projectId": VALID_PROJECT_ID,
            "workbenchUrl": VALID_URL,
            "query": VALID_QUERY,
            "topK": 5,
            "searchMode": "hybrid",
            "rerankerMode": "heuristic",
            "useExpansion": True,
            "candidateK": 20,
            "answerMode": "extractive",
            "confirmedLive": False,
            "responseStyle": "evidence",
        }
        self.summary = {
            "requestId": VALID_REQUEST_ID,
            "projectId": VALID_PROJECT_ID,
            "workbenchUrl": VALID_URL,
            "evidenceCount": 2,
            "chunkIds": [CHUNK_A, CHUNK_B],
            "topScore": 0.85,
            "insufficientHint": False,
            "searchFailed": False,
            "searchErrorCode": "",
            "searchTimingsMs": {"retrieval": 12, "reranking": 5, "total": 30},
            "queryAnalysis": {
                "available": True,
                "language": "zh",
                "intents": ["factual"],
                "abbreviationCount": 1,
                "numericTokenCount": 0,
                "expandedTermCount": 2,
                "mentionedFileCount": 0,
            },
            "queryAnalysisFailed": False,
            "shouldAsk": True,
        }

    def _case(self, current: object, *, summary: dict | None = None, auth: dict | None = None) -> dict:
        data = {
            "current": current,
            "summary": self.summary if summary is None else summary,
            "auth": self.auth if auth is None else auth,
        }
        return data

    def _run(self, cases: list[dict]) -> list[dict]:
        return run_aggregate_cases(self.aggregate_js, cases)

    def test_aggregate_success_sanitizes_and_reports_counts(self) -> None:
        ask_response = {
            "projectId": VALID_PROJECT_ID,
            "query": VALID_QUERY,
            "searchModeRequested": "hybrid",
            "searchModeActual": "vector+keyword",
            "rerankerModeActual": "cross_encoder",
            "rerankFallbackReason": "model_missing",
            "answerModeActual": "extractive",
            "responseStyle": "evidence",
            "promptVersion": "rag_answer_v1",
            "insufficientEvidence": False,
            "answer": "根据文献，MAE = 0.09 kPa。",
            "claims": [
                {
                    "text": "该传感器 MAE 为 0.09 kPa。",
                    "evidenceIds": ["E01", "E02", "BAD", 3],
                    "supported": True,
                    "numericVerified": True,
                    "unverifiedValues": [],
                    "secret": "SECRET_CLAIM_FIELD",
                },
                {"text": "", "evidenceIds": ["E01"]},
                {"text": "第二条声明", "evidenceIds": ["E03"], "supported": False},
            ],
            "citations": [
                {
                    "evidenceId": "E01",
                    "chunkId": CHUNK_A,
                    "documentId": DOC_A,
                    "reportId": REPORT_A,
                    "title": "Paper A",
                    "filename": "paper_a.pdf",
                    "pageNumber": 3,
                    "doi": "10.1000/test",
                    "openUrl": "https://example.org/paper-a",
                    "quote": "SECRET ORIGINAL QUOTE",
                    "textContent": "SECRET CITATION TEXT",
                    "snippet": "SECRET SNIPPET",
                    "supported": True,
                    "quoteLocatable": True,
                    "claimSupported": True,
                    "numericVerified": True,
                    "unverifiedValues": ["0.10 kPa"],
                    "apiKey": "SECRET_CITATION_KEY",
                },
                {
                    "evidenceId": "E02",
                    "chunkId": "invalid-chunk",
                    "reportId": REPORT_A,
                    "title": "Paper B",
                    "pageNumber": 5,
                    "openUrl": "javascript:alert(1)",
                    "supported": False,
                },
            ],
            "comparisonTable": [
                {"metric": "MAE", "paperA": "0.09 kPa", "quote": "SECRET TABLE QUOTE"}
            ],
            "limitations": ["样本量有限", 123, ""],
            "missingEvidence": ["缺少温度漂移数据"],
            "citationCount": 99,
            "rejectedCitations": 3,
            "cacheHit": True,
            "stages": [
                {"stage": "query_understanding", "durationMs": 3},
                {"name": "retrieval", "ms": 12.6},
                {"stage": "generation", "durationMs": "oops"},
                {"stage": "BAD STAGE", "durationMs": 5},
            ],
            "timingsMs": {
                "query_understanding": 3,
                "retrieval": 12.4,
                "reranking": 4,
                "sufficiency_check": 1,
                "generation": 200.2,
                "citation_verification": 2,
                "total": 222,
                "bogus": 99,
                "negative": -5,
            },
            "apiKey": "SECRET_TOP_KEY",
            "token": "SECRET_TOKEN",
            "env": {"RESEARCHFLOW_WEBHOOK_TOKEN": VALID_TOKEN},
            "textContent": "SECRET_TOP_TEXT",
        }
        out = self._run([self._case(ask_response)])[0]
        self.assertEqual(out["httpStatus"], 200)
        response = out["response"]
        self.assertEqual(response["ok"], True)
        self.assertEqual(response["status"], "ok")
        self.assertEqual(response["errorCode"], "")
        self.assertEqual(response["requestId"], VALID_REQUEST_ID)
        self.assertEqual(response["projectId"], VALID_PROJECT_ID)
        self.assertEqual(response["answer"], "根据文献，MAE = 0.09 kPa。")
        self.assertIs(response["insufficientEvidence"], False)
        self.assertEqual(response["citationCount"], 2)
        self.assertEqual(response["rejectedCitations"], 3)
        self.assertIs(response["cacheHit"], True)
        self.assertEqual(response["limitations"], ["样本量有限"])
        self.assertEqual(response["missingEvidence"], ["缺少温度漂移数据"])
        self.assertEqual(response["rerankerModeActual"], "cross_encoder")
        self.assertEqual(response["rerankFallbackReason"], "model_missing")
        self.assertEqual(response["answerModeActual"], "extractive")
        self.assertEqual(response["promptVersion"], "rag_answer_v1")
        self.assertEqual(response["searchModeActual"], "vector+keyword")
        self.assertEqual(response["queryAnalysis"]["language"], "zh")

        self.assertEqual(len(response["claims"]), 2)
        self.assertEqual(response["claims"][0]["text"], "该传感器 MAE 为 0.09 kPa。")
        self.assertEqual(response["claims"][0]["evidenceIds"], ["E01", "E02"])
        self.assertIs(response["claims"][0]["supported"], True)
        self.assertEqual(response["claims"][1]["supported"], False)

        self.assertEqual(len(response["citations"]), 2)
        self.assertEqual(
            set(response["citations"][0]),
            {
                "evidenceId",
                "chunkId",
                "documentId",
                "reportId",
                "title",
                "filename",
                "pageNumber",
                "doi",
                "openUrl",
                "supported",
                "quoteLocatable",
                "claimSupported",
                "numericVerified",
                "unverifiedValues",
            },
        )
        self.assertEqual(response["citations"][0]["chunkId"], CHUNK_A)
        self.assertEqual(response["citations"][1]["chunkId"], "")
        self.assertEqual(response["citations"][1]["openUrl"], "")

        self.assertEqual(
            response["timingsMs"],
            {
                "query_understanding": 3,
                "retrieval": 12,
                "reranking": 4,
                "sufficiency_check": 1,
                "generation": 200,
                "citation_verification": 2,
                "total": 222,
            },
        )
        self.assertEqual(
            response["stages"],
            [
                {"stage": "query_understanding", "durationMs": 3},
                {"stage": "retrieval", "durationMs": 13},
            ],
        )
        self.assertEqual(response["comparisonTable"], [{"metric": "MAE", "paperA": "0.09 kPa"}])

        serialized = json.dumps(out, ensure_ascii=False)
        for forbidden in [
            "SECRET",
            '"quote"',
            "textContent",
            "snippet",
            "apiKey",
            "token",
            "RESEARCHFLOW_WEBHOOK_TOKEN",
            VALID_TOKEN,
            "javascript:",
            "BAD",
        ]:
            self.assertNotIn(forbidden, serialized)

    def test_aggregate_ask_refusal_and_no_evidence_paths(self) -> None:
        summary = {
            **self.summary,
            "evidenceCount": 0,
            "chunkIds": [],
            "insufficientHint": True,
            "shouldAsk": False,
        }
        refusal_case = self._case(summary, summary=summary)
        ask_refusal = {
            "ok": True,
            "insufficientEvidence": True,
            "answer": "当前项目已索引的原文中未找到足够依据回答该问题。",
            "claims": [],
            "citations": [],
            "rejectedCitations": 0,
            "cacheHit": False,
            "stages": [{"stage": "sufficiency_check", "durationMs": 2}],
            "timingsMs": {"sufficiency_check": 2, "total": 7},
        }
        ask_refusal_case = self._case(ask_refusal)
        out = self._run([refusal_case, ask_refusal_case])

        skipped = out[0]
        self.assertEqual(skipped["httpStatus"], 200)
        self.assertTrue(skipped["response"]["ok"])
        self.assertTrue(skipped["response"]["insufficientEvidence"])
        self.assertIn("未找到足够依据", skipped["response"]["answer"])
        self.assertEqual(skipped["response"]["claims"], [])
        self.assertEqual(skipped["response"]["citations"], [])
        self.assertEqual(skipped["response"]["citationCount"], 0)
        self.assertEqual(skipped["response"]["rejectedCitations"], 0)
        self.assertIs(skipped["response"]["cacheHit"], False)
        self.assertEqual(skipped["response"]["timingsMs"], {"retrieval": 12, "reranking": 5, "total": 30})
        self.assertEqual(
            skipped["response"]["stages"],
            [
                {"stage": "retrieval", "durationMs": 12},
                {"stage": "reranking", "durationMs": 5},
                {"stage": "total", "durationMs": 30},
            ],
        )
        self.assertEqual(skipped["response"]["searchModeRequested"], "hybrid")
        self.assertEqual(skipped["response"]["answerModeRequested"], "extractive")

        refused = out[1]
        self.assertEqual(refused["httpStatus"], 200)
        self.assertTrue(refused["response"]["ok"])
        self.assertTrue(refused["response"]["insufficientEvidence"])
        self.assertIn("未找到足够依据", refused["response"]["answer"])
        self.assertEqual(refused["response"]["citationCount"], 0)
        self.assertEqual(refused["response"]["timingsMs"], {"sufficiency_check": 2, "total": 7})
        self.assertEqual(refused["response"]["stages"], [{"stage": "sufficiency_check", "durationMs": 2}])

    def test_aggregate_error_paths_return_502_without_leaking_raw_errors(self) -> None:
        search_failed_summary = {
            **self.summary,
            "searchFailed": True,
            "searchErrorCode": "DB_BUSY",
            "evidenceCount": 0,
            "chunkIds": [],
            "shouldAsk": False,
        }
        dirty_code_summary = {
            **search_failed_summary,
            "searchErrorCode": "dirty code!",
        }
        cases = [
            self._case(
                {"error": "connect ECONNREFUSED 127.0.0.1:8765 SECRET", "token": "SECRET_TOKEN"},
            ),
            self._case(
                {
                    "error": "使用真实模型回答前必须显式确认。SECRET",
                    "code": "LIVE_CONFIRMATION_REQUIRED",
                }
            ),
            self._case({}),
            self._case(search_failed_summary, summary=search_failed_summary),
            self._case(dirty_code_summary, summary=dirty_code_summary),
        ]
        out = self._run(cases)

        network = out[0]
        self.assertEqual(network["httpStatus"], 502)
        self.assertFalse(network["response"]["ok"])
        self.assertEqual(network["response"]["status"], "error")
        self.assertEqual(network["response"]["errorCode"], "ASK_REQUEST_FAILED")
        self.assertEqual(network["response"]["citations"], [])
        self.assertNotIn("SECRET", json.dumps(network, ensure_ascii=False))
        self.assertNotIn("ECONNREFUSED", json.dumps(network, ensure_ascii=False))

        api_error = out[1]
        self.assertEqual(api_error["httpStatus"], 502)
        self.assertEqual(api_error["response"]["errorCode"], "LIVE_CONFIRMATION_REQUIRED")
        self.assertNotIn("SECRET", json.dumps(api_error, ensure_ascii=False))

        malformed = out[2]
        self.assertEqual(malformed["httpStatus"], 502)
        self.assertEqual(malformed["response"]["errorCode"], "INVALID_ASK_RESPONSE")

        search_failed = out[3]
        self.assertEqual(search_failed["httpStatus"], 502)
        self.assertEqual(search_failed["response"]["errorCode"], "DB_BUSY")
        self.assertFalse(search_failed["response"]["ok"])

        dirty = out[4]
        self.assertEqual(dirty["httpStatus"], 502)
        self.assertEqual(dirty["response"]["errorCode"], "SEARCH_REQUEST_FAILED")
        self.assertEqual(dirty["response"]["citationCount"], 0)
        self.assertEqual(dirty["response"]["cacheHit"], False)


class N8nImportIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(N8N_BIN.exists(), "Local .n8n-runtime binary not installed")
    def test_real_n8n_import_workflow(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rf-n8n-rag-import-") as tmpdir:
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
                timeout=90,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"n8n import:workflow failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("Successfully imported 1 workflow", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
