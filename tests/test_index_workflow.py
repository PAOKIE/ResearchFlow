"""Validation, Node.js offline logic tests, and real n8n import tests for workflows/03-index.json."""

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
WORKFLOW_PATH = ROOT / "workflows" / "03-index.json"
N8N_BIN = ROOT / ".n8n-runtime" / "node_modules" / ".bin" / "n8n"

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HEX32_RE = re.compile(r"\b[0-9a-f]{32}\b")
URL_RE = re.compile(r"https?://[^\s'\"`)]+")
SECRET_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")

VALID_JOB_ID = "a" * 32
VALID_PROJECT_ID = "b" * 32
DOC_A = "c" * 32
DOC_B = "d" * 32
DOC_C = "e" * 32
DOC_D = "f" * 32
VALID_URL = "http://127.0.0.1:8765"


def load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    return {node["name"]: node for node in workflow["nodes"]}


def run_auth_node_js(
    js_code: str,
    *,
    env_token: str | None,
    headers: dict | None,
    body: object,
    block_env: bool = False,
) -> list[dict]:
    """Execute the real jsCode of 「校验令牌与索引参数」 in Node.js."""
    payload = {
        "jsCode": js_code,
        "envToken": env_token,
        "headers": headers,
        "body": body,
        "blockEnv": block_env,
    }
    runner = r"""
const input = JSON.parse(process.argv[1]);
const mockEnv = input.blockEnv
  ? new Proxy({}, {
      get() {
        throw new Error('access to env vars denied');
      },
    })
  : (input.envToken === null ? {} : { RESEARCHFLOW_WEBHOOK_TOKEN: input.envToken });
const mockInput = {
  first() {
    return { json: { headers: input.headers, body: input.body } };
  },
};
const fn = new Function('$env', '$input', input.jsCode);
const result = fn(mockEnv, mockInput);
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def run_split_node_js(js_code: str, *, auth: dict) -> list[dict]:
    """Execute the real jsCode of 「拆分待索引文档ID」 in Node.js."""
    payload = {"jsCode": js_code, "auth": auth}
    runner = r"""
const input = JSON.parse(process.argv[1]);
const mockInput = {
  first() {
    return { json: input.auth };
  },
};
const fn = new Function('$input', input.jsCode);
const result = fn(mockInput);
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def run_classify_node_js(
    js_code: str,
    *,
    response: object,
    origin: dict | None,
    auth: dict,
    origin_error: bool = False,
) -> dict:
    """Execute the real jsCode of 「异常与重试判断」 (runOnceForEachItem) in Node.js."""
    payload = {
        "jsCode": js_code,
        "response": response,
        "origin": origin if origin is not None else {},
        "auth": auth,
        "originError": origin_error,
    }
    runner = r"""
const input = JSON.parse(process.argv[1]);
const mock$ = (name) => {
  if (name === '拆分待索引文档ID') {
    if (input.originError) {
      throw new Error('missing paired item');
    }
    return { item: { json: input.origin } };
  }
  if (name === '校验令牌与索引参数') {
    return { first: () => ({ json: input.auth }) };
  }
  throw new Error('unexpected node ref: ' + name);
};
const fn = new Function('$json', '$', input.jsCode);
const result = fn(input.response, mock$);
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    data = json.loads(proc.stdout)
    if isinstance(data, dict) and isinstance(data.get("json"), dict):
        return data["json"]
    return data


def run_summary_node_js(js_code: str, *, rows: list[dict], auth: dict | None = None) -> dict:
    """Execute the real jsCode of 「汇总索引任务结果」 in Node.js."""
    payload = {"jsCode": js_code, "items": rows, "auth": auth if auth is not None else {}}
    runner = r"""
const input = JSON.parse(process.argv[1]);
const mockInput = {
  all() {
    return input.items.map((json) => ({ json }));
  },
};
const mock$ = (name) => {
  if (name === '校验令牌与索引参数') {
    return { first: () => ({ json: input.auth }) };
  }
  throw new Error('unexpected node ref: ' + name);
};
const fn = new Function('$input', '$', input.jsCode);
const result = fn(mockInput, mock$);
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", runner, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    data = json.loads(proc.stdout)
    if isinstance(data, list) and data and isinstance(data[0], dict) and isinstance(data[0].get("json"), dict):
        return data[0]["json"]
    return data


class IndexWorkflowStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.workflow = load_workflow()
        self.nodes = node_map(self.workflow)
        self.functional = [n for n in self.workflow["nodes"] if n["type"] != "n8n-nodes-base.stickyNote"]
        self.stickies = [n for n in self.workflow["nodes"] if n["type"] == "n8n-nodes-base.stickyNote"]

    def test_json_structure_and_fixed_id(self) -> None:
        self.assertEqual(self.workflow["id"], "rfP2IndexWf0003")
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
        self.assertNotIn("/api/projects", lower)
        self.assertNotIn("/review", lower)
        for forbidden in [
            "pdfbase64",
            "textcontent",
            "filecontent",
            "base64",
            "apikey",
            "api_key",
            "error_message",
        ]:
            self.assertNotIn(forbidden, lower, f"Workflow JSON must not carry sensitive field: {forbidden}")

        for url in URL_RE.findall(self.raw_text):
            if url in {"http://(127.0.0.1|localhost", "http://(127.0.0.1|localhost)"}:
                continue
            self.assertTrue(
                url.startswith("http://127.0.0.1") or url.startswith("http://localhost"),
                f"Unexpected non-loopback URL in workflow: {url}",
            )

        # 工作流里只能出现环境变量引用，绝不能出现真实令牌赋值
        self.assertNotRegex(self.raw_text, r"RESEARCHFLOW_WEBHOOK_TOKEN\s*[:=]\s*['\"](?!\$env)")

    def test_required_nodes_versions_chinese_names_and_notes(self) -> None:
        expected_functional = {
            "Webhook 触发": ("n8n-nodes-base.webhook", 2),
            "校验令牌与索引参数": ("n8n-nodes-base.code", 2),
            "是否通过鉴权与校验": ("n8n-nodes-base.if", 2.2),
            "返回鉴权或参数错误": ("n8n-nodes-base.respondToWebhook", 1.5),
            "返回 202 已接收": ("n8n-nodes-base.respondToWebhook", 1.5),
            "拆分待索引文档ID": ("n8n-nodes-base.code", 2),
            "逐篇索引循环": ("n8n-nodes-base.splitInBatches", 3),
            "调用单篇索引接口": ("n8n-nodes-base.httpRequest", 4.2),
            "异常与重试判断": ("n8n-nodes-base.code", 2),
            "汇总索引任务结果": ("n8n-nodes-base.code", 2),
            "查询索引任务状态": ("n8n-nodes-base.httpRequest", 4.2),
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
                uuid.UUID(node["webhookId"]) if node["type"] == "n8n-nodes-base.webhook" else None

        for name, (ntype, version) in expected_functional.items():
            self.assertIn(name, self.nodes)
            self.assertEqual(self.nodes[name]["type"], ntype)
            self.assertEqual(self.nodes[name]["typeVersion"], version)

        self.assertEqual(self.nodes["校验令牌与索引参数"]["parameters"].get("mode"), "runOnceForAllItems")
        self.assertEqual(self.nodes["拆分待索引文档ID"]["parameters"].get("mode"), "runOnceForAllItems")
        self.assertEqual(self.nodes["异常与重试判断"]["parameters"].get("mode"), "runOnceForEachItem")
        self.assertEqual(self.nodes["汇总索引任务结果"]["parameters"].get("mode"), "runOnceForAllItems")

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
            "校验令牌与索引参数",
            "是否通过鉴权与校验",
            "返回 202 已接收",
            "拆分待索引文档ID",
            "逐篇索引循环",
            "汇总索引任务结果",
            "查询索引任务状态",
        ]
        xs = [self.nodes[name]["position"][0] for name in ordered]
        self.assertEqual(xs, sorted(xs))
        self.assertEqual(len(xs), len(set(xs)))
        self.assertGreater(self.nodes["调用单篇索引接口"]["position"][0], self.nodes["逐篇索引循环"]["position"][0])
        self.assertGreater(self.nodes["异常与重试判断"]["position"][0], self.nodes["调用单篇索引接口"]["position"][0])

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
        self.assertEqual(wh["parameters"]["path"], "researchflow-index")
        self.assertEqual(wh["parameters"]["responseMode"], "responseNode")
        uuid.UUID(wh["webhookId"])

        ok_resp = self.nodes["返回 202 已接收"]
        self.assertEqual(ok_resp["parameters"]["respondWith"], "json")
        self.assertEqual(ok_resp["parameters"]["options"]["responseCode"], 202)
        ok_body = ok_resp["parameters"]["responseBody"]
        for token in ["accepted", "jobId", "projectId", "documentCount"]:
            self.assertIn(token, ok_body)
        self.assertNotIn("documentIds", ok_body)

        err_resp = self.nodes["返回鉴权或参数错误"]
        self.assertEqual(err_resp["parameters"]["respondWith"], "json")
        self.assertIn("$json.statusCode", err_resp["parameters"]["options"]["responseCode"])
        err_body = err_resp["parameters"]["responseBody"]
        for token in ["accepted", "errorCode", "reason"]:
            self.assertIn(token, err_body)
        self.assertNotIn("$json.providedToken", err_body)

        if_node = self.nodes["是否通过鉴权与校验"]
        conds = if_node["parameters"]["conditions"]["conditions"]
        self.assertEqual(len(conds), 1)
        self.assertEqual(conds[0]["leftValue"], "={{ $json.allowed }}")
        self.assertIs(conds[0]["rightValue"], True)

        loop = self.nodes["逐篇索引循环"]
        self.assertEqual(loop["parameters"]["batchSize"], 1)

        process = self.nodes["调用单篇索引接口"]
        self.assertEqual(process["parameters"]["method"], "POST")
        url = process["parameters"]["url"]
        for token in [
            "$json.workbenchUrl",
            "/api/knowledge/jobs/",
            "$json.jobId",
            "/items/",
            "$json.documentId",
            "/process",
        ]:
            self.assertIn(token, url)
        self.assertNotIn("http://", url)
        self.assertEqual(process["parameters"]["sendBody"], True)
        self.assertEqual(process["parameters"]["specifyBody"], "json")
        self.assertEqual(process["parameters"]["jsonBody"], "{}")
        self.assertNotIn("pdf", process["parameters"]["jsonBody"].lower())
        self.assertNotIn("text", process["parameters"]["jsonBody"].lower())
        self.assertEqual(process["onError"], "continueRegularOutput")
        self.assertIs(process["retryOnFail"], False)
        self.assertEqual(process["parameters"]["options"]["timeout"], 120000)
        process_headers = {
            p.get("name"): p.get("value")
            for p in process["parameters"]["headerParameters"]["parameters"]
        }
        self.assertEqual(
            process_headers,
            {"X-ResearchFlow-Token": "={{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}"},
        )

        status = self.nodes["查询索引任务状态"]
        self.assertEqual(status["parameters"]["method"], "GET")
        status_url = status["parameters"]["url"]
        for token in [
            "$json.workbenchUrl",
            "/api/knowledge/jobs/",
            "$json.jobId",
            "?projectId=",
            "$json.projectId",
        ]:
            self.assertIn(token, status_url)
        self.assertEqual(status["onError"], "continueRegularOutput")
        self.assertIs(status["retryOnFail"], False)
        self.assertEqual(status["parameters"]["options"]["timeout"], 30000)
        status_headers = {
            p.get("name"): p.get("value")
            for p in status["parameters"]["headerParameters"]["parameters"]
        }
        self.assertEqual(
            status_headers,
            {"X-ResearchFlow-Token": "={{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}"},
        )

        for node in self.workflow["nodes"]:
            self.assertFalse(node.get("retryOnFail", False), f"retryOnFail must not be enabled: {node['name']}")
        for name in ["调用单篇索引接口", "查询索引任务状态"]:
            self.assertIs(self.nodes[name]["retryOnFail"], False)
            self.assertEqual(self.nodes[name]["onError"], "continueRegularOutput")

        auth_js = self.nodes["校验令牌与索引参数"]["parameters"]["jsCode"]
        for token in [
            "$env",
            "RESEARCHFLOW_WEBHOOK_TOKEN",
            "charCodeAt",
            "^",
            "|=",
            "x-researchflow-token",
            "constantTimeEqual",
            "loopbackUrlRe",
        ]:
            self.assertIn(token, auth_js)
        self.assertNotIn("require(", auth_js)
        self.assertNotIn("console.", auth_js)
        self.assertNotIn("fetch(", auth_js)

        classify_js = self.nodes["异常与重试判断"]["parameters"]["jsCode"]
        self.assertNotIn("error_message", classify_js)
        self.assertNotIn("textContent", classify_js)
        self.assertNotIn("pdfBase64", classify_js)
        self.assertNotIn("require(", classify_js)
        self.assertNotIn("fetch(", classify_js)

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

        self.assertEqual(targets("Webhook 触发", 0), ["校验令牌与索引参数"])
        self.assertEqual(targets("校验令牌与索引参数", 0), ["是否通过鉴权与校验"])
        self.assertEqual(targets("是否通过鉴权与校验", 0), ["返回 202 已接收"])
        self.assertEqual(targets("是否通过鉴权与校验", 1), ["返回鉴权或参数错误"])
        self.assertEqual(targets("返回 202 已接收", 0), ["拆分待索引文档ID"])
        self.assertEqual(targets("拆分待索引文档ID", 0), ["逐篇索引循环"])
        # SplitInBatches v3: main[0] is done, main[1] is loop
        self.assertEqual(targets("逐篇索引循环", 0), ["汇总索引任务结果"])
        self.assertEqual(targets("逐篇索引循环", 1), ["调用单篇索引接口"])
        self.assertEqual(targets("调用单篇索引接口", 0), ["异常与重试判断"])
        self.assertEqual(targets("异常与重试判断", 0), ["逐篇索引循环"])
        self.assertEqual(targets("汇总索引任务结果", 0), ["查询索引任务状态"])
        self.assertEqual(targets("查询索引任务状态", 0), [])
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


class IndexNodeRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        wf = load_workflow()
        self.nodes = node_map(wf)
        self.auth_js = self.nodes["校验令牌与索引参数"]["parameters"]["jsCode"]
        self.split_js = self.nodes["拆分待索引文档ID"]["parameters"]["jsCode"]
        self.classify_js = self.nodes["异常与重试判断"]["parameters"]["jsCode"]
        self.summary_js = self.nodes["汇总索引任务结果"]["parameters"]["jsCode"]
        self.valid_token = "rf_test_token_" + "A" * 24

    def _body(self, **overrides) -> dict:
        data = {
            "jobId": VALID_JOB_ID,
            "projectId": VALID_PROJECT_ID,
            "documentIds": [DOC_A, DOC_B],
            "workbenchUrl": VALID_URL,
        }
        data.update(overrides)
        return data

    _DEFAULT_BODY = object()

    def _auth_json(self, body: object = _DEFAULT_BODY, headers: dict | None = None) -> dict:
        out = run_auth_node_js(
            self.auth_js,
            env_token=self.valid_token,
            headers=headers if headers is not None else {"X-ResearchFlow-Token": self.valid_token},
            body=self._body() if body is self._DEFAULT_BODY else body,
        )
        return out[0]["json"]

    def test_auth_valid_payload_dedupes_and_drops_unknown_fields(self) -> None:
        token = self.valid_token
        body = self._body(
            documentIds=[DOC_A, DOC_B, DOC_A],
            pdfBase64="JVBERi0xLjQK",
            textContent="SECRET FULLTEXT",
            apiKey="SECRET_KEY_VALUE",
            error="SECRET ERROR",
        )
        out = run_auth_node_js(
            self.auth_js,
            env_token=token,
            headers={"x-researchflow-token": token},
            body=body,
        )
        self.assertEqual(len(out), 1)
        payload = out[0]["json"]
        self.assertEqual(
            payload,
            {
                "allowed": True,
                "statusCode": 202,
                "errorCode": "",
                "reason": "ok",
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "documentIds": [DOC_A, DOC_B],
                "documentCount": 2,
            },
        )
        serialized = json.dumps(payload, ensure_ascii=False)
        for forbidden in ["JVBERi0xLjQK", "SECRET FULLTEXT", "SECRET_KEY_VALUE", "SECRET ERROR", token]:
            self.assertNotIn(forbidden, serialized)

    def test_auth_case_insensitive_header_and_loopback_forms(self) -> None:
        for header_name in ["x-researchflow-token", "X-ResearchFlow-Token", "X-RESEARCHFLOW-TOKEN"]:
            for url in ["http://127.0.0.1:8765", "http://localhost:8765", "http://127.0.0.1:65535"]:
                payload = self._auth_json(headers={header_name: self.valid_token}, body=self._body(workbenchUrl=url))
                self.assertTrue(payload["allowed"], f"Should accept header={header_name}, url={url}")
                self.assertEqual(payload["statusCode"], 202)
                self.assertEqual(payload["workbenchUrl"], url)

    def test_auth_rejects_bad_or_missing_tokens_with_401_without_leak(self) -> None:
        cases = [
            ({"env_token": None, "headers": {"x-researchflow-token": self.valid_token}}, "missing_server_token"),
            ({"env_token": "", "headers": {"x-researchflow-token": self.valid_token}}, "missing_server_token"),
            ({"env_token": "   ", "headers": {"x-researchflow-token": self.valid_token}}, "missing_server_token"),
            ({"env_token": self.valid_token, "headers": {}}, "missing_request_token"),
            ({"env_token": self.valid_token, "headers": {"x-researchflow-token": ""}}, "missing_request_token"),
            ({"env_token": self.valid_token, "headers": {"x-researchflow-token": [self.valid_token]}}, "missing_request_token"),
            ({"env_token": self.valid_token, "headers": {"x-researchflow-token": "rf_test_token_" + "B" * 24}}, "invalid_token"),
            ({"env_token": self.valid_token, "headers": {"x-researchflow-token": self.valid_token.lower()}}, "invalid_token"),
            ({"env_token": self.valid_token, "headers": {"x-researchflow-token": self.valid_token + "x"}}, "invalid_token"),
        ]
        for kwargs, expected_reason in cases:
            out = run_auth_node_js(self.auth_js, body=self._body(), **kwargs)
            payload = out[0]["json"]
            self.assertFalse(payload["allowed"], expected_reason)
            self.assertEqual(payload["statusCode"], 401)
            self.assertEqual(payload["errorCode"], "UNAUTHORIZED")
            self.assertEqual(payload["reason"], expected_reason)
            self.assertEqual(payload["jobId"], "")
            self.assertEqual(payload["projectId"], "")
            self.assertEqual(payload["workbenchUrl"], "")
            self.assertEqual(payload["documentIds"], [])
            self.assertEqual(payload["documentCount"], 0)
            serialized = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(self.valid_token, serialized)
            self.assertNotIn("rf_test_token_", serialized)

        blocked = run_auth_node_js(
            self.auth_js,
            env_token=self.valid_token,
            headers={"x-researchflow-token": self.valid_token},
            body=self._body(),
            block_env=True,
        )
        self.assertFalse(blocked[0]["json"]["allowed"])
        self.assertEqual(blocked[0]["json"]["statusCode"], 401)
        self.assertEqual(blocked[0]["json"]["reason"], "env_access_blocked")

    def test_auth_rejects_invalid_ids_with_400(self) -> None:
        bad_ids = [
            "A" * 32,
            "a" * 31,
            "a" * 33,
            str(uuid.uuid4()),
            "a" * 30 + "/x",
            "a" * 30 + " ",
            "",
        ]
        for bad in bad_ids:
            payload = self._auth_json(body=self._body(jobId=bad))
            self.assertFalse(payload["allowed"], f"Bad jobId accepted: {bad!r}")
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], "invalid_job_id")

            payload = self._auth_json(body=self._body(projectId=bad))
            self.assertFalse(payload["allowed"], f"Bad projectId accepted: {bad!r}")
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], "invalid_project_id")

        bad_document_ids = [
            None,
            [],
            "c" * 32,
            [123],
            ["C" * 32],
            ["c" * 31],
            ["c" * 32, "bad"],
            ["c" * 32, None],
        ]
        for bad_docs in bad_document_ids:
            payload = self._auth_json(body=self._body(documentIds=bad_docs))
            self.assertFalse(payload["allowed"], f"Bad documentIds accepted: {bad_docs!r}")
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], "invalid_document_ids")

        payload = self._auth_json(body=None)
        self.assertFalse(payload["allowed"])
        self.assertEqual(payload["statusCode"], 400)
        self.assertEqual(payload["reason"], "invalid_job_id")

        # non-object body / array body treated as empty body
        for body in [None, [], "body", 12]:
            payload = self._auth_json(body=body)
            self.assertFalse(payload["allowed"])
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")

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
        for url in bad_urls:
            payload = self._auth_json(body=self._body(workbenchUrl=url))
            self.assertFalse(payload["allowed"], f"SSRF URL should be rejected: {url!r}")
            self.assertEqual(payload["statusCode"], 400)
            self.assertEqual(payload["errorCode"], "INVALID_REQUEST")
            self.assertEqual(payload["reason"], "invalid_workbench_url")

        for url in ["http://127.0.0.1:1", "http://localhost:65535", "http://localhost:8765"]:
            payload = self._auth_json(body=self._body(workbenchUrl=url))
            self.assertTrue(payload["allowed"], f"Loopback URL should be accepted: {url!r}")

    def test_split_node_only_outputs_whitelisted_fields(self) -> None:
        auth = self._auth_json()
        auth["pdfBase64"] = "JVBERi0xLjQK"
        auth["textContent"] = "SECRET FULLTEXT"
        auth["apiKey"] = "SECRET_KEY_VALUE"
        out = run_split_node_js(self.split_js, auth=auth)
        self.assertEqual(
            out,
            [
                {"json": {"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "workbenchUrl": VALID_URL, "documentId": DOC_A}},
                {"json": {"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "workbenchUrl": VALID_URL, "documentId": DOC_B}},
            ],
        )
        for item in out:
            self.assertEqual(set(item["json"]), {"jobId", "projectId", "workbenchUrl", "documentId"})
        serialized = json.dumps(out, ensure_ascii=False)
        for forbidden in ["JVBERi0xLjQK", "SECRET FULLTEXT", "SECRET_KEY_VALUE"]:
            self.assertNotIn(forbidden, serialized)

        self.assertEqual(run_split_node_js(self.split_js, auth=self._auth_json(body=self._body(documentIds=[DOC_A])))[0]["json"]["documentId"], DOC_A)
        self.assertEqual(run_split_node_js(self.split_js, auth={"documentIds": []}), [])

    def _origin(self, document_id: str = DOC_A) -> dict:
        return {
            "jobId": VALID_JOB_ID,
            "projectId": VALID_PROJECT_ID,
            "workbenchUrl": VALID_URL,
            "documentId": document_id,
        }

    def _auth_meta(self) -> dict:
        return {
            "jobId": VALID_JOB_ID,
            "projectId": VALID_PROJECT_ID,
            "workbenchUrl": VALID_URL,
        }

    def _assert_safe_classification(self, result: dict) -> None:
        self.assertEqual(
            set(result),
            {"jobId", "projectId", "workbenchUrl", "documentId", "status", "chunksIndexed", "errorCode", "retryable"},
        )

    def test_classify_completed_and_skipped_documents(self) -> None:
        origin = self._origin(DOC_A)
        completed = run_classify_node_js(
            self.classify_js,
            response={
                "documentId": DOC_A,
                "status": "completed",
                "skipped": False,
                "chunksIndexed": 5,
                "vectorMode": "keyword",
                "errorCode": None,
                "error": None,
                "textContent": "SECRET FULLTEXT",
                "pdfBase64": "JVBERi0xLjQK",
                "apiKey": "SECRET_KEY_VALUE",
            },
            origin=origin,
            auth=self._auth_meta(),
        )
        self._assert_safe_classification(completed)
        self.assertEqual(
            completed,
            {
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "documentId": DOC_A,
                "status": "completed",
                "chunksIndexed": 5,
                "errorCode": "",
                "retryable": False,
            },
        )
        serialized = json.dumps(completed, ensure_ascii=False)
        for forbidden in ["SECRET FULLTEXT", "JVBERi0xLjQK", "SECRET_KEY_VALUE", "keyword"]:
            self.assertNotIn(forbidden, serialized)

        skipped = run_classify_node_js(
            self.classify_js,
            response={
                "documentId": DOC_B,
                "status": "skipped",
                "skipped": True,
                "chunksIndexed": 9,
                "errorCode": None,
                "error": None,
            },
            origin=self._origin(DOC_B),
            auth=self._auth_meta(),
        )
        self._assert_safe_classification(skipped)
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(skipped["chunksIndexed"], 0)
        self.assertEqual(skipped["errorCode"], "")
        self.assertFalse(skipped["retryable"])

        skipped_flag_only = run_classify_node_js(
            self.classify_js,
            response={"documentId": DOC_B, "skipped": True, "chunksIndexed": 4},
            origin=self._origin(DOC_B),
            auth=self._auth_meta(),
        )
        self.assertEqual(skipped_flag_only["status"], "skipped")
        self.assertEqual(skipped_flag_only["chunksIndexed"], 0)

    def test_classify_failures_extracts_only_sanitized_error_code(self) -> None:
        origin = self._origin(DOC_A)
        temp_failed = run_classify_node_js(
            self.classify_js,
            response={
                "documentId": DOC_A,
                "status": "failed",
                "errorCode": "TEMPORARY_ERROR",
                "error": "SENSITIVE_FULLTEXT_AND_PATH /secret/path",
                "chunksIndexed": 7,
            },
            origin=origin,
            auth=self._auth_meta(),
        )
        self._assert_safe_classification(temp_failed)
        self.assertEqual(temp_failed["status"], "failed")
        self.assertEqual(temp_failed["errorCode"], "TEMPORARY_ERROR")
        self.assertTrue(temp_failed["retryable"])
        self.assertEqual(temp_failed["chunksIndexed"], 0)
        self.assertNotIn("SENSITIVE_FULLTEXT", json.dumps(temp_failed))

        permanent = run_classify_node_js(
            self.classify_js,
            response={"documentId": DOC_A, "status": "failed", "errorCode": "PDF_CORRUPT", "error": "SECRET"},
            origin=origin,
            auth=self._auth_meta(),
        )
        self.assertEqual(permanent["errorCode"], "PDF_CORRUPT")
        self.assertFalse(permanent["retryable"])

        # HTTP Request v4.2 onError continueRegularOutput returns { error: message }
        http_error = run_classify_node_js(
            self.classify_js,
            response={"error": "connect ECONNREFUSED 127.0.0.1:8765 SECRET"},
            origin=origin,
            auth=self._auth_meta(),
        )
        self.assertEqual(http_error["status"], "failed")
        self.assertEqual(http_error["errorCode"], "INDEX_REQUEST_FAILED")
        self.assertTrue(http_error["retryable"])
        self.assertEqual(http_error["documentId"], DOC_A)
        self.assertNotIn("ECONNREFUSED", json.dumps(http_error, ensure_ascii=False))

        # 非白名单 errorCode 必须回退为固定错误码，不能透传任意文本
        dirty_code = run_classify_node_js(
            self.classify_js,
            response={"documentId": DOC_A, "status": "failed", "errorCode": "<script>alert(1)</script>"},
            origin=origin,
            auth=self._auth_meta(),
        )
        self.assertEqual(dirty_code["errorCode"], "INDEX_FAILED")
        self.assertFalse(dirty_code["retryable"])
        self.assertNotIn("script", json.dumps(dirty_code, ensure_ascii=False))

        malformed = run_classify_node_js(
            self.classify_js,
            response={},
            origin=origin,
            auth=self._auth_meta(),
        )
        self.assertEqual(malformed["status"], "failed")
        self.assertEqual(malformed["errorCode"], "INVALID_RESPONSE")
        self.assertFalse(malformed["retryable"])

    def test_classify_metadata_fallback_and_document_id_validation(self) -> None:
        result = run_classify_node_js(
            self.classify_js,
            response={"documentId": DOC_B, "status": "completed", "chunksIndexed": 2},
            origin={},
            auth=self._auth_meta(),
        )
        self._assert_safe_classification(result)
        self.assertEqual(result["jobId"], VALID_JOB_ID)
        self.assertEqual(result["projectId"], VALID_PROJECT_ID)
        self.assertEqual(result["workbenchUrl"], VALID_URL)
        self.assertEqual(result["documentId"], DOC_B)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["chunksIndexed"], 2)

        paired_error = run_classify_node_js(
            self.classify_js,
            response={"documentId": DOC_B, "status": "indexed", "chunksIndexed": "4"},
            origin={},
            auth=self._auth_meta(),
            origin_error=True,
        )
        self.assertEqual(paired_error["documentId"], DOC_B)
        self.assertEqual(paired_error["status"], "completed")
        self.assertEqual(paired_error["chunksIndexed"], 4)

        invalid_response_doc = run_classify_node_js(
            self.classify_js,
            response={"documentId": "not-a-hex-id", "status": "completed", "chunksIndexed": -2},
            origin=self._origin(DOC_A),
            auth=self._auth_meta(),
        )
        self.assertEqual(invalid_response_doc["documentId"], DOC_A)
        self.assertEqual(invalid_response_doc["chunksIndexed"], 0)

    def test_summary_counts_partial_and_sanitizes_output(self) -> None:
        rows = [
            {
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "documentId": DOC_A,
                "status": "completed",
                "chunksIndexed": 3,
                "errorCode": "",
                "retryable": False,
                "textContent": "SECRET FULLTEXT",
                "pdfBase64": "JVBERi0xLjQK",
            },
            {
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "documentId": DOC_B,
                "status": "completed",
                "chunksIndexed": 4,
                "errorCode": "",
                "retryable": False,
            },
            {
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "documentId": DOC_C,
                "status": "skipped",
                "chunksIndexed": 9,
                "errorCode": "",
                "retryable": False,
            },
            {
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "documentId": DOC_D,
                "status": "failed",
                "chunksIndexed": 5,
                "errorCode": "TEMPORARY_ERROR",
                "retryable": True,
                "error": "SECRET ERROR TEXT",
            },
        ]
        result = run_summary_node_js(self.summary_js, rows=rows)
        self.assertEqual(
            set(result),
            {
                "jobId",
                "projectId",
                "workbenchUrl",
                "total",
                "completed",
                "skipped",
                "failed",
                "chunksIndexedTotal",
                "status",
                "failedDocs",
            },
        )
        self.assertEqual(
            result,
            {
                "jobId": VALID_JOB_ID,
                "projectId": VALID_PROJECT_ID,
                "workbenchUrl": VALID_URL,
                "total": 4,
                "completed": 2,
                "skipped": 1,
                "failed": 1,
                "chunksIndexedTotal": 7,
                "status": "partial",
                "failedDocs": [
                    {"documentId": DOC_D, "errorCode": "TEMPORARY_ERROR", "retryable": True}
                ],
            },
        )
        serialized = json.dumps(result, ensure_ascii=False)
        for forbidden in ["SECRET FULLTEXT", "JVBERi0xLjQK", "SECRET ERROR TEXT", "textContent", "pdfBase64"]:
            self.assertNotIn(forbidden, serialized)

    def test_summary_completed_failed_empty_and_malformed_rows(self) -> None:
        base = {
            "jobId": VALID_JOB_ID,
            "projectId": VALID_PROJECT_ID,
            "workbenchUrl": VALID_URL,
            "errorCode": "",
            "retryable": False,
        }
        all_done = run_summary_node_js(
            self.summary_js,
            rows=[
                {**base, "documentId": DOC_A, "status": "completed", "chunksIndexed": 1},
                {**base, "documentId": DOC_B, "status": "indexed", "chunksIndexed": 6},
            ],
        )
        self.assertEqual(all_done["total"], 2)
        self.assertEqual(all_done["completed"], 2)
        self.assertEqual(all_done["failed"], 0)
        self.assertEqual(all_done["chunksIndexedTotal"], 7)
        self.assertEqual(all_done["status"], "completed")
        self.assertEqual(all_done["failedDocs"], [])

        all_failed = run_summary_node_js(
            self.summary_js,
            rows=[
                {**base, "documentId": DOC_A, "status": "failed", "chunksIndexed": 8, "errorCode": "PDF_CORRUPT", "retryable": False},
                {**base, "documentId": DOC_B, "status": "failed", "chunksIndexed": 2, "errorCode": "", "retryable": False},
                {**base, "documentId": DOC_C, "status": "failed", "errorCode": "not-valid code!", "retryable": True},
            ],
        )
        self.assertEqual(all_failed["total"], 3)
        self.assertEqual(all_failed["completed"], 0)
        self.assertEqual(all_failed["failed"], 3)
        self.assertEqual(all_failed["chunksIndexedTotal"], 0)
        self.assertEqual(all_failed["status"], "failed")
        self.assertEqual(
            all_failed["failedDocs"],
            [
                {"documentId": DOC_A, "errorCode": "PDF_CORRUPT", "retryable": False},
                {"documentId": DOC_B, "errorCode": "INDEX_FAILED", "retryable": False},
                {"documentId": DOC_C, "errorCode": "INDEX_FAILED", "retryable": True},
            ],
        )

        empty = run_summary_node_js(
            self.summary_js,
            rows=[],
            auth={"jobId": VALID_JOB_ID, "projectId": VALID_PROJECT_ID, "workbenchUrl": VALID_URL},
        )
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["completed"], 0)
        self.assertEqual(empty["skipped"], 0)
        self.assertEqual(empty["failed"], 0)
        self.assertEqual(empty["chunksIndexedTotal"], 0)
        self.assertEqual(empty["status"], "completed")
        self.assertEqual(empty["failedDocs"], [])
        self.assertEqual(empty["jobId"], VALID_JOB_ID)
        self.assertEqual(empty["projectId"], VALID_PROJECT_ID)
        self.assertEqual(empty["workbenchUrl"], VALID_URL)

        # completed 但 chunksIndexed 非法时按 0 计，且 skipped/failed 不累加 chunks
        weird = run_summary_node_js(
            self.summary_js,
            rows=[
                {**base, "documentId": DOC_A, "status": "completed", "chunksIndexed": -5},
                {**base, "documentId": DOC_B, "status": "completed", "chunksIndexed": "x"},
                {**base, "documentId": DOC_C, "status": "completed", "chunksIndexed": 2.5},
            ],
        )
        self.assertEqual(weird["chunksIndexedTotal"], 0)
        self.assertEqual(weird["completed"], 3)
        self.assertEqual(weird["status"], "completed")


class N8nImportIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(N8N_BIN.exists(), "Local .n8n-runtime binary not installed")
    def test_real_n8n_import_workflow(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rf-n8n-index-import-") as tmpdir:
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
                timeout=60,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"n8n import:workflow failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("Successfully imported 1 workflow", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
