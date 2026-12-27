"""Validation, Node.js auth execution, and real n8n import tests for workflows/01b-screening-webhook.json."""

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
WORKFLOW_PATH = ROOT / "workflows" / "01b-screening-webhook.json"
MANUAL_WORKFLOW_PATH = ROOT / "workflows" / "01-screening.json"
N8N_BIN = ROOT / ".n8n-runtime" / "node_modules" / ".bin" / "n8n"

MANUAL_WORKFLOW_SHA256 = "e4bac2ce1acc688f842879bb1a5ea399336e749e150814f562f69dbedb4fdfa7"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HEX32_RE = re.compile(r"\b[0-9a-f]{32}\b")
URL_RE = re.compile(r"https?://[^\s'\"`)]+")
SECRET_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")


def load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    return {node["name"]: node for node in workflow["nodes"]}


def run_auth_node_js(js_code: str, *, env_token: str | None, headers: dict | None, body: dict | None, block_env: bool = False) -> list[dict]:
    """Execute the real jsCode of 「校验令牌与本机参数」 in Node.js."""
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


def run_split_node_js(js_code: str, *, auth: dict, task: dict) -> list[dict]:
    """Execute the real jsCode of 「拆分任务条目」 in Node.js."""
    payload = {"jsCode": js_code, "auth": auth, "task": task}
    runner = r"""
const input = JSON.parse(process.argv[1]);
const mockInput = {
  first() {
    return { json: input.task };
  },
};
const mockRef = (name) => {
  if (name !== '校验令牌与本机参数') {
    throw new Error('unexpected node ref: ' + name);
  }
  return {
    first() {
      return { json: input.auth };
    },
  };
};
const fn = new Function('$input', '$', input.jsCode);
const result = fn(mockInput, mockRef);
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


class WebhookWorkflowStaticTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.workflow = load_workflow()
        self.nodes = node_map(self.workflow)

    def test_manual_workflow_untouched(self) -> None:
        digest = hashlib.sha256(MANUAL_WORKFLOW_PATH.read_bytes()).hexdigest()
        self.assertEqual(digest, MANUAL_WORKFLOW_SHA256)

    def test_top_level_structure(self) -> None:
        self.assertFalse(self.workflow["active"])
        self.assertEqual(self.workflow["pinData"], {})
        self.assertEqual(self.workflow["settings"].get("executionOrder"), "v1")
        self.assertIsInstance(self.workflow["nodes"], list)
        self.assertIsInstance(self.workflow["connections"], dict)
        self.assertTrue(CJK_RE.search(self.workflow["name"]))
        uuid.UUID(self.workflow["versionId"])

    def test_security_redlines(self) -> None:
        lower = self.raw_text.lower()
        self.assertIsNone(HEX32_RE.search(self.raw_text), "Found hardcoded 32-char hex ID")
        self.assertIsNone(SECRET_KEY_RE.search(self.raw_text), "Found potential API key")
        self.assertNotIn("/users/", lower)
        self.assertNotIn("/home/", lower)
        self.assertNotIn("sqlite", lower)
        self.assertNotIn("/api/projects", lower)
        self.assertNotIn("/review", lower)

        for url in URL_RE.findall(self.raw_text):
            if url == "http://(127.0.0.1|localhost":
                continue
            self.assertTrue(
                url.startswith("http://127.0.0.1") or url.startswith("http://localhost"),
                f"Unexpected non-loopback URL in workflow: {url}",
            )

    def test_required_nodes_versions_and_notes(self) -> None:
        expected_functional = {
            "Webhook 触发": ("n8n-nodes-base.webhook", 2),
            "校验令牌与本机参数": ("n8n-nodes-base.code", 2),
            "是否通过鉴权": ("n8n-nodes-base.if", 2.2),
            "读取任务条目": ("n8n-nodes-base.httpRequest", 4.2),
            "检查是否有待初筛项": ("n8n-nodes-base.if", 2.2),
            "拆分任务条目": ("n8n-nodes-base.code", 2),
            "仅保留排队中的初筛项": ("n8n-nodes-base.filter", 2.2),
            "逐篇循环": ("n8n-nodes-base.splitInBatches", 3),
            "调用单篇初筛": ("n8n-nodes-base.httpRequest", 4.2),
            "汇总查询任务": ("n8n-nodes-base.httpRequest", 4.2),
        }
        functional = [n for n in self.workflow["nodes"] if n["type"] != "n8n-nodes-base.stickyNote"]
        stickies = [n for n in self.workflow["nodes"] if n["type"] == "n8n-nodes-base.stickyNote"]

        self.assertEqual(len(functional), 10)
        self.assertGreaterEqual(len(stickies), 2)

        seen_ids: set[str] = set()
        for node in self.workflow["nodes"]:
            self.assertNotIn(node["id"], seen_ids)
            seen_ids.add(node["id"])
            self.assertTrue(CJK_RE.search(node["name"]), f"Node name not Chinese: {node['name']}")
            if node["type"] != "n8n-nodes-base.stickyNote":
                self.assertTrue(node.get("notes", "").strip(), f"Missing notes on {node['name']}")

        for name, (ntype, version) in expected_functional.items():
            self.assertIn(name, self.nodes)
            self.assertEqual(self.nodes[name]["type"], ntype)
            self.assertEqual(self.nodes[name]["typeVersion"], version)

    def test_canvas_no_overlap(self) -> None:
        functional = [n for n in self.workflow["nodes"] if n["type"] != "n8n-nodes-base.stickyNote"]
        for i, a in enumerate(functional):
            ax, ay = a["position"]
            for b in functional[i + 1 :]:
                bx, by = b["position"]
                overlap_x = abs(ax - bx) < 180
                overlap_y = abs(ay - by) < 110
                self.assertFalse(overlap_x and overlap_y, f"Nodes overlap: {a['name']} and {b['name']}")

        ordered = [
            "Webhook 触发",
            "校验令牌与本机参数",
            "是否通过鉴权",
            "读取任务条目",
            "检查是否有待初筛项",
            "拆分任务条目",
            "仅保留排队中的初筛项",
            "逐篇循环",
            "汇总查询任务",
        ]
        xs = [self.nodes[name]["position"][0] for name in ordered]
        self.assertEqual(xs, sorted(xs))
        self.assertEqual(len(xs), len(set(xs)))

        stickies = [n for n in self.workflow["nodes"] if n["type"] == "n8n-nodes-base.stickyNote"]
        for i, a in enumerate(stickies):
            ax, ay = a["position"]
            aw, ah = a["parameters"]["width"], a["parameters"]["height"]
            for b in stickies[i + 1 :]:
                bx, by = b["position"]
                bw, bh = b["parameters"]["width"], b["parameters"]["height"]
                disjoint = ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay
                self.assertTrue(disjoint, f"Sticky notes overlap: {a['name']} and {b['name']}")

    def test_webhook_and_http_node_contracts(self) -> None:
        wh = self.nodes["Webhook 触发"]
        self.assertEqual(wh["parameters"]["httpMethod"], "POST")
        self.assertEqual(wh["parameters"]["path"], "researchflow-screen")
        self.assertEqual(wh["parameters"]["responseMode"], "onReceived")
        uuid.UUID(wh["webhookId"])

        read_task = self.nodes["读取任务条目"]
        self.assertEqual(read_task["parameters"]["method"], "GET")
        self.assertIn("$json.callbackBaseUrl", read_task["parameters"]["url"])
        self.assertIn("/api/tasks/", read_task["parameters"]["url"])
        self.assertIn("$json.taskId", read_task["parameters"]["url"])

        check_if = self.nodes["检查是否有待初筛项"]
        expr = check_if["parameters"]["conditions"]["conditions"][0]["leftValue"]
        self.assertIn("route === 'screen'", expr)
        self.assertIn("status === 'queued'", expr)

        flt = self.nodes["仅保留排队中的初筛项"]
        conds = flt["parameters"]["conditions"]["conditions"]
        self.assertEqual(flt["parameters"]["conditions"]["combinator"], "and")
        pairs = {(c["leftValue"], c["operator"]["operation"], c["rightValue"]) for c in conds}
        self.assertEqual(
            pairs,
            {
                ("={{ $json.route }}", "equals", "screen"),
                ("={{ $json.status }}", "equals", "queued"),
            },
        )

        loop = self.nodes["逐篇循环"]
        self.assertEqual(loop["parameters"]["batchSize"], 1)

        proc = self.nodes["调用单篇初筛"]
        self.assertEqual(proc["parameters"]["method"], "POST")
        self.assertEqual(proc["parameters"]["jsonBody"], "{}")
        self.assertIn("/api/tasks/", proc["parameters"]["url"])
        self.assertIn("/items/", proc["parameters"]["url"])
        self.assertIn("/process", proc["parameters"]["url"])
        self.assertEqual(proc["onError"], "continueRegularOutput")
        self.assertIs(proc["retryOnFail"], False)
        self.assertEqual(proc["parameters"]["options"]["timeout"], 120000)

        summary = self.nodes["汇总查询任务"]
        self.assertEqual(summary["parameters"]["method"], "GET")
        self.assertIn("$('校验令牌与本机参数').first().json.callbackBaseUrl", summary["parameters"]["url"])
        self.assertIn("$('校验令牌与本机参数').first().json.taskId", summary["parameters"]["url"])
        self.assertIs(summary["executeOnce"], True)

    def test_connections_and_split_in_batches_wiring(self) -> None:
        conns = self.workflow["connections"]

        def targets(name: str, idx: int) -> list[str]:
            outputs = conns.get(name, {}).get("main", [])
            if idx >= len(outputs):
                return []
            return [edge["node"] for edge in outputs[idx]]

        self.assertEqual(targets("Webhook 触发", 0), ["校验令牌与本机参数"])
        self.assertEqual(targets("校验令牌与本机参数", 0), ["是否通过鉴权"])
        self.assertEqual(targets("是否通过鉴权", 0), ["读取任务条目"])
        self.assertEqual(targets("是否通过鉴权", 1), [])
        self.assertEqual(targets("读取任务条目", 0), ["检查是否有待初筛项"])
        self.assertEqual(targets("检查是否有待初筛项", 0), ["拆分任务条目"])
        self.assertEqual(targets("检查是否有待初筛项", 1), ["汇总查询任务"])
        self.assertEqual(targets("拆分任务条目", 0), ["仅保留排队中的初筛项"])
        self.assertEqual(targets("仅保留排队中的初筛项", 0), ["逐篇循环"])
        # SplitInBatches v3: main[0] is done, main[1] is loop
        self.assertEqual(targets("逐篇循环", 0), ["汇总查询任务"])
        self.assertEqual(targets("逐篇循环", 1), ["调用单篇初筛"])
        self.assertEqual(targets("调用单篇初筛", 0), ["逐篇循环"])

    def test_auth_node_js_constant_time_implementation(self) -> None:
        js = self.nodes["校验令牌与本机参数"]["parameters"]["jsCode"]
        self.assertIn("$env", js)
        self.assertIn("RESEARCHFLOW_WEBHOOK_TOKEN", js)
        self.assertIn("charCodeAt", js)
        self.assertIn("^", js)
        self.assertIn("|=", js)
        self.assertIn("x-researchflow-token", js)
        self.assertNotIn("require(", js)


class WebhookNodeRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        wf = load_workflow()
        self.nodes = node_map(wf)
        self.auth_js = self.nodes["校验令牌与本机参数"]["parameters"]["jsCode"]
        self.split_js = self.nodes["拆分任务条目"]["parameters"]["jsCode"]
        self.valid_token = "tok_" + "X" * 32
        self.valid_task_id = "a" * 32
        self.valid_project_id = "b" * 32
        self.valid_url = "http://127.0.0.1:8765"

    def _body(self, **overrides) -> dict:
        data = {
            "taskId": self.valid_task_id,
            "projectId": self.valid_project_id,
            "callbackBaseUrl": self.valid_url,
        }
        data.update(overrides)
        return data

    def test_auth_valid_token_and_case_insensitive_header(self) -> None:
        out = run_auth_node_js(
            self.auth_js,
            env_token=self.valid_token,
            headers={"X-ResearchFlow-Token": self.valid_token},
            body=self._body(callbackBaseUrl="http://localhost:8765"),
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(
            out[0]["json"],
            {
                "authorized": True,
                "reason": "ok",
                "taskId": self.valid_task_id,
                "projectId": self.valid_project_id,
                "callbackBaseUrl": "http://localhost:8765",
            },
        )

    def test_auth_rejects_wrong_token_without_leak(self) -> None:
        for bad_token in ["tok_" + "Y" * 32, "short", ""]:
            out = run_auth_node_js(
                self.auth_js,
                env_token=self.valid_token,
                headers={"x-researchflow-token": bad_token},
                body=self._body(),
            )
            payload = out[0]["json"]
            self.assertFalse(payload["authorized"])
            self.assertNotIn(self.valid_token, json.dumps(payload))
            self.assertEqual(payload["taskId"], "")
            self.assertEqual(payload["callbackBaseUrl"], "")

    def test_auth_rejects_missing_or_blocked_env(self) -> None:
        for env_token in [None, "", "   "]:
            out = run_auth_node_js(
                self.auth_js,
                env_token=env_token,
                headers={"x-researchflow-token": self.valid_token},
                body=self._body(),
            )
            self.assertFalse(out[0]["json"]["authorized"])
            self.assertEqual(out[0]["json"]["reason"], "missing_server_token")

        out_blocked = run_auth_node_js(
            self.auth_js,
            env_token=self.valid_token,
            headers={"x-researchflow-token": self.valid_token},
            body=self._body(),
            block_env=True,
        )
        self.assertFalse(out_blocked[0]["json"]["authorized"])
        self.assertEqual(out_blocked[0]["json"]["reason"], "env_access_blocked")

    def test_auth_rejects_non_string_header(self) -> None:
        out = run_auth_node_js(
            self.auth_js,
            env_token=self.valid_token,
            headers={"x-researchflow-token": [self.valid_token]},
            body=self._body(),
        )
        self.assertFalse(out[0]["json"]["authorized"])
        self.assertEqual(out[0]["json"]["reason"], "missing_request_token")

    def test_auth_rejects_ssrf_callback_urls(self) -> None:
        bad_urls = [
            "http://example.com:8765",
            "https://127.0.0.1:8765",
            "http://127.0.0.1:8765/",
            "http://127.0.0.1:8765/api",
            "http://127.0.0.1:8765?x=1",
            "http://127.0.0.1@example.com:8765",
            "http://127.0.0.1.example.com:8765",
            "http://[::1]:8765",
            "http://127.0.0.1",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:00",
        ]
        for url in bad_urls:
            out = run_auth_node_js(
                self.auth_js,
                env_token=self.valid_token,
                headers={"x-researchflow-token": self.valid_token},
                body=self._body(callbackBaseUrl=url),
            )
            self.assertFalse(out[0]["json"]["authorized"], f"SSRF URL should be rejected: {url}")
            self.assertEqual(out[0]["json"]["reason"], "invalid_callback_base_url")

    def test_auth_rejects_invalid_task_and_project_ids(self) -> None:
        bad_ids = ["A" * 32, "a" * 31, "a" * 33, str(uuid.uuid4()), "a" * 30 + "/x", ""]
        for bad in bad_ids:
            out_task = run_auth_node_js(
                self.auth_js,
                env_token=self.valid_token,
                headers={"x-researchflow-token": self.valid_token},
                body=self._body(taskId=bad),
            )
            self.assertFalse(out_task[0]["json"]["authorized"])
            self.assertEqual(out_task[0]["json"]["reason"], "invalid_task_id")

            out_proj = run_auth_node_js(
                self.auth_js,
                env_token=self.valid_token,
                headers={"x-researchflow-token": self.valid_token},
                body=self._body(projectId=bad),
            )
            self.assertFalse(out_proj[0]["json"]["authorized"])
            self.assertEqual(out_proj[0]["json"]["reason"], "invalid_project_id")

    def test_split_node_passthrough(self) -> None:
        auth = {"callbackBaseUrl": self.valid_url, "taskId": self.valid_task_id}
        task = {
            "items": [
                {
                    "itemId": "i1",
                    "recordId": "r1",
                    "reportId": "REP-1",
                    "route": "screen",
                    "status": "queued",
                },
                {
                    "itemId": "i2",
                    "recordId": "r2",
                    "reportId": "REP-2",
                    "route": "needs_abstract",
                    "status": "skipped",
                },
            ]
        }
        out = run_split_node_js(self.split_js, auth=auth, task=task)
        self.assertEqual(
            out,
            [
                {
                    "json": {
                        "callbackBaseUrl": self.valid_url,
                        "taskId": self.valid_task_id,
                        "itemId": "i1",
                        "recordId": "r1",
                        "reportId": "REP-1",
                        "route": "screen",
                        "status": "queued",
                    }
                },
                {
                    "json": {
                        "callbackBaseUrl": self.valid_url,
                        "taskId": self.valid_task_id,
                        "itemId": "i2",
                        "recordId": "r2",
                        "reportId": "REP-2",
                        "route": "needs_abstract",
                        "status": "skipped",
                    }
                },
            ],
        )


class N8nImportIntegrationTest(unittest.TestCase):
    @unittest.skipUnless(N8N_BIN.exists(), "Local .n8n-runtime binary not installed")
    def test_real_n8n_import_workflow(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rf-n8n-import-") as tmpdir:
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
