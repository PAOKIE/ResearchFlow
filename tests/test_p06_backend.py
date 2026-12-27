"""P0.6 backend & async webhook orchestration tests (local-only, zero external API calls)."""

from collections import deque
from contextlib import closing
import csv
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from tests.test_tasks import PairServer, PLAN, record, request, response, review_body
from workbench.server import Handler, ProjectStore, WorkbenchServer
from workbench.services import orchestrator as orch
from workbench.services.orchestrator import OrchestratorError, WorkflowOrchestrator
from workbench.services.tasks import CSV_COLUMNS, TaskService


WEBHOOK_TOKEN = "synthetic-webhook-secret-9981"
MODEL = "mock-deterministic-v1"
VERSION = "screening_v1"
WORKFLOW_STEP_IDS = ["plan", "check", "route", "screen", "verify", "review", "summary"]


def wait_until(predicate, timeout=2.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class FakeN8nHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.received.append(("GET", self.path, self.headers, None))
        status, body = self.server.health_reply
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if status == 302:
            self.send_header("Location", "http://127.0.0.1:9/evil")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        payload = json.loads(raw.decode("utf-8")) if raw else None
        self.server.received.append(("POST", self.path, self.headers, payload))
        status, body = (
            self.server.webhook_replies.popleft()
            if self.server.webhook_replies
            else (200, b'{"accepted": true}')
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if status == 302:
            self.send_header("Location", "http://127.0.0.1:9/evil")
        self.end_headers()
        self.wfile.write(body)


class OrchestratorUnitTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "N8N_BASE_URL": "http://127.0.0.1:5678",
            "N8N_WEBHOOK_URL": "http://127.0.0.1:5678/webhook/researchflow-screen",
            "RESEARCHFLOW_WEBHOOK_TOKEN": WEBHOOK_TOKEN,
            "N8N_WORKFLOW_TIMEOUT": "2",
            "no_proxy": "*",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_validate_loopback_url(self):
        for good in (
            "http://127.0.0.1:5678/healthz",
            "http://localhost:8765",
            "https://[::1]:5678/webhook/researchflow-screen",
        ):
            with self.subTest(good=good):
                orch.validate_loopback_url(good)

        for bad in (
            "",
            "http://example.com/webhook",
            "https://8.8.8.8:5678/webhook",
            "http://192.168.1.10:5678/webhook",
            "file:///etc/passwd",
            "ftp://127.0.0.1:5678/webhook",
            "http://user:pass@127.0.0.1:5678/webhook",
            "http://127.0.0.1:0/webhook",
            "http://127.0.0.1:5678/webhook#frag",
            "http://127.0.0.1:5678/webhook\nX-Inject: 1",
            "http://127.0.0.1\\@evil.com/webhook",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(OrchestratorError) as caught:
                    orch.validate_loopback_url(bad)
                self.assertEqual(caught.exception.code, "INVALID_WEBHOOK_HOST")

    def test_workflow_status_fields_and_token_redaction(self):
        seen = []

        def fake_health(*, url, timeout):
            seen.append((url, timeout))
            return True

        status = orch.workflow_status(health_fn=fake_health)
        self.assertEqual(status["n8nReachable"], True)
        self.assertEqual(status["webhookConfigured"], True)
        self.assertEqual(status["webhookHost"], "127.0.0.1:5678")
        self.assertEqual(status["webhookPath"], "/webhook/researchflow-screen")
        self.assertEqual(status["triggerMode"], "n8n_webhook")
        self.assertIsNone(status["errorCode"])
        self.assertIsNone(status["error"])
        self.assertTrue(status["checkedAt"])
        self.assertNotIn(WEBHOOK_TOKEN, json.dumps(status))
        self.assertEqual(seen, [("http://127.0.0.1:5678/healthz", 2.0)])

        with patch.dict(os.environ, {"N8N_WEBHOOK_URL": "https://evil.example/webhook"}):
            bad_host = orch.workflow_status(health_fn=fake_health)
            self.assertFalse(bad_host["webhookConfigured"])
            self.assertEqual(bad_host["errorCode"], "INVALID_WEBHOOK_HOST")
            self.assertIsNone(bad_host["webhookHost"])

        with patch.dict(os.environ, {"RESEARCHFLOW_WEBHOOK_TOKEN": ""}):
            missing = orch.workflow_status(health_fn=fake_health)
            self.assertTrue(missing["n8nReachable"])
            self.assertFalse(missing["webhookConfigured"])
            self.assertEqual(missing["errorCode"], "N8N_TOKEN_MISSING")

        down = orch.workflow_status(health_fn=lambda *, url, timeout: False)
        self.assertFalse(down["n8nReachable"])
        self.assertTrue(down["webhookConfigured"])
        self.assertEqual(down["errorCode"], "N8N_UNAVAILABLE")

    def test_http_health_and_trigger_with_fake_n8n_socketpair(self):
        fake = ThreadingHTTPServer(("127.0.0.1", 5678), FakeN8nHandler, bind_and_activate=False)
        self.addCleanup(fake.server_close)
        fake.received = []
        fake.health_reply = (200, b'{"status":"ok"}')
        fake.webhook_replies = deque()

        def local_connect(client):
            if (client.host, client.port) != ("127.0.0.1", 5678):
                raise AssertionError(f"Unexpected HTTP target: {client.host}:{client.port}")
            client.sock, peer = socket.socketpair()
            client.sock.settimeout(client.timeout)
            fake.process_request(peer, ("127.0.0.1", 5678))

        with patch.object(HTTPConnection, "connect", local_connect):
            status = orch.workflow_status()
            self.assertTrue(status["n8nReachable"])
            self.assertTrue(status["webhookConfigured"])
            self.assertEqual(fake.received[0][0], "GET")
            self.assertEqual(fake.received[0][1], "/healthz")

            # Redirect must NOT be followed.
            fake.health_reply = (302, b"")
            self.assertFalse(orch.workflow_status()["n8nReachable"])

            # Valid webhook trigger sends exact payload and X-ResearchFlow-Token header.
            result = orch.trigger_webhook(
                task_id="a" * 32,
                project_id="b" * 32,
                mode="mock",
                callback_base_url="http://127.0.0.1:8765",
            )
            self.assertTrue(result["ok"])
            method, path, headers, payload = fake.received[-1]
            self.assertEqual((method, path), ("POST", "/webhook/researchflow-screen"))
            self.assertEqual(headers["X-ResearchFlow-Token"], WEBHOOK_TOKEN)
            self.assertEqual(payload, {
                "taskId": "a" * 32,
                "projectId": "b" * 32,
                "mode": "mock",
                "callbackBaseUrl": "http://127.0.0.1:8765",
            })

            # Error mappings must never leak token or response body.
            for http_code, expected_code in (
                (401, "N8N_AUTH_FAILED"),
                (403, "N8N_AUTH_FAILED"),
                (404, "N8N_WEBHOOK_NOT_ACTIVE"),
                (500, "N8N_UNAVAILABLE"),
                (302, "N8N_UNAVAILABLE"),
            ):
                with self.subTest(http_code=http_code):
                    fake.webhook_replies.append((http_code, WEBHOOK_TOKEN.encode("utf-8")))
                    with self.assertRaises(OrchestratorError) as caught:
                        orch.trigger_webhook(
                            task_id="a" * 32,
                            project_id="b" * 32,
                            mode="mock",
                            callback_base_url="http://127.0.0.1:8765",
                        )
                    self.assertEqual(caught.exception.code, expected_code)
                    self.assertNotIn(WEBHOOK_TOKEN, str(caught.exception))
                    self.assertIsNone(caught.exception.__context__)


class P06BackendApiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        env = patch.dict(os.environ, {
            "N8N_BASE_URL": "http://127.0.0.1:5678",
            "N8N_WEBHOOK_URL": "http://127.0.0.1:5678/webhook/researchflow-screen",
            "RESEARCHFLOW_WEBHOOK_TOKEN": WEBHOOK_TOKEN,
            "no_proxy": "*",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

        logs = patch.object(Handler, "log_message")
        logs.start()
        self.addCleanup(logs.stop)

        self.model_calls = []
        self.live_configured = False
        self.screener_behavior = lambda plan, rec, mode: response(model=MODEL, promptVersion=VERSION)

        self.n8n_reachable = True
        self.webhook_calls = []
        self.webhook_gate = None
        self.webhook_started = Event()
        self.webhook_done = Event()
        self.webhook_error = None

        self.orchestrator = WorkflowOrchestrator(
            health_fn=self._health_fn,
            trigger_fn=self._trigger_fn,
        )
        self.server = PairServer(
            0,
            self.directory,
            screener=self._screener,
            is_live_configured_fn=lambda: self.live_configured,
            model_name_fn=lambda mode: "fake-live-model" if mode == "live" else MODEL,
            prompt_version_fn=lambda: VERSION,
            max_attempts=3,
            orchestrator=self.orchestrator,
        )
        # PairServer does not bind TCP, so give it a valid non-zero virtual port for callbackBaseUrl.
        self.server.server_port = 8765
        self.server.server_address = ("127.0.0.1", 8765)
        self.addCleanup(self.server.server_close)

    def _health_fn(self, *, url, timeout):
        return self.n8n_reachable

    def _trigger_fn(self, *, webhook_url, payload, headers, timeout):
        self.webhook_calls.append({"url": webhook_url, "payload": payload, "headers": headers, "timeout": timeout})
        self.webhook_started.set()
        try:
            if self.webhook_gate is not None:
                self.webhook_gate.wait(timeout=2.0)
            if self.webhook_error is not None:
                raise self.webhook_error
            return {"ok": True, "status": 200}
        finally:
            self.webhook_done.set()

    def _screener(self, *, plan, record, mode):
        self.model_calls.append((plan, record, mode))
        return self.screener_behavior(plan, record, mode)

    def api(self, method, path, data=None, expected=200, headers=None):
        status, body = request(self.server, method, path, data, headers=headers)
        raw_text = body.decode("utf-8", errors="ignore") if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False)
        self.assertNotIn(WEBHOOK_TOKEN, raw_text)
        self.assertEqual(status, expected, body)
        return body

    def make_project(self, rows=None, plan=None):
        return self.server.store.create({
            "title": "P0.6 合成项目",
            "plan": PLAN if plan is None else plan,
            "screening": rows if rows is not None else [
                record("a", title="对照试验 A"),
                record("b", title="对照试验 B"),
                record("c", abstractText=""),
                record("d", abstractDecision="纳入"),
                record("e", abstractDecision="排除"),
            ],
        })

    def test_workflow_status_and_preflight_zero_calls(self):
        project = self.make_project()
        status = self.api("GET", "/api/workflow/status")
        self.assertTrue(status["n8nReachable"])
        self.assertTrue(status["webhookConfigured"])
        self.assertEqual(status["webhookPath"], "/webhook/researchflow-screen")

        # Mock preflight: can start, estimatedApiCalls == 0, zero model calls.
        pf = self.api("POST", "/api/workflows/screen/preflight", {"projectId": project["id"], "mode": "mock"})
        self.assertTrue(pf["planReady"])
        self.assertTrue(pf["canStart"])
        self.assertEqual(pf["blockers"], [])
        self.assertEqual(pf["estimatedApiCalls"], 0)
        self.assertEqual(pf["cachedCount"], 0)
        self.assertEqual(pf["counts"], {
            "totalRecords": 5, "pending": 4, "screenable": 2,
            "needsAbstract": 1, "fulltextReview": 1, "skipped": 1,
        })
        self.assertIn("文献标题", pf["dataScope"]["willSend"])
        self.assertIn("备注", pf["dataScope"]["willNotSend"])

        # Live unconfigured + n8n down -> blockers populated honestly.
        self.n8n_reachable = False
        pf_live = self.api("POST", "/api/workflows/screen/preflight", {"projectId": project["id"], "mode": "live"})
        self.assertFalse(pf_live["llmConfigured"])
        self.assertFalse(pf_live["canStart"])
        self.assertIn("live 未配置", pf_live["blockers"])
        self.assertIn("n8n 服务未启动", pf_live["blockers"])
        self.assertEqual(self.model_calls, [])

        # Live configured with 1 cached record -> estimatedApiCalls == screenable - cachedCount (1).
        self.live_configured = True
        self.n8n_reachable = True
        self.screener_behavior = lambda plan, rec, mode: response(
            model="fake-live-model" if mode == "live" else MODEL,
            promptVersion=VERSION,
        )
        _, task = self.server.tasks.create({"projectId": project["id"], "requestId": "seed-cache", "mode": "live"})
        self.server.tasks.process(task["taskId"], task["items"][0]["itemId"])
        pf_cached = self.api("POST", "/api/workflows/screen/preflight", {"projectId": project["id"], "mode": "live"})
        self.assertTrue(pf_cached["canStart"])
        self.assertEqual(pf_cached["cachedCount"], 1)
        self.assertEqual(pf_cached["estimatedApiCalls"], 1)

    def test_start_validation_async_trigger_and_dedup(self):
        project = self.make_project()

        # Live requires explicit confirmedDataScope: true.
        self.live_configured = True
        err = self.api("POST", "/api/workflows/screen/start", {
            "projectId": project["id"], "mode": "live", "requestId": "live-no-confirm",
        }, expected=400)
        self.assertEqual(err["code"], "INVALID_REQUEST")

        # n8n unreachable returns 503 and creates no ghost task.
        self.n8n_reachable = False
        err = self.api("POST", "/api/workflows/screen/start", {
            "projectId": project["id"], "mode": "mock", "requestId": "n8n-down",
        }, expected=503)
        self.assertEqual(err["code"], "N8N_UNAVAILABLE")
        self.assertEqual(self.api("GET", f"/api/tasks?projectId={project['id']}")["tasks"], [])

        # Missing token also returns 503 N8N_UNAVAILABLE.
        self.n8n_reachable = True
        with patch.dict(os.environ, {"RESEARCHFLOW_WEBHOOK_TOKEN": ""}):
            err = self.api("POST", "/api/workflows/screen/start", {
                "projectId": project["id"], "mode": "mock", "requestId": "no-token",
            }, expected=503)
            self.assertEqual(err["code"], "N8N_UNAVAILABLE")

        # Async trigger: returns 202 immediately even while webhook call is blocked on gate!
        self.webhook_gate = Event()
        started = self.api("POST", "/api/workflows/screen/start", {
            "projectId": project["id"], "mode": "mock",
        }, expected=202)
        self.assertEqual(started["status"], "queued")
        self.assertEqual(started["n8nStatus"], "triggering")
        self.assertFalse(started["reused"])
        self.assertTrue(self.webhook_started.wait(timeout=1.0))

        # Double click within 10s without requestId reuses the active task.
        reused_no_id = self.api("POST", "/api/workflows/screen/start", {
            "projectId": project["id"], "mode": "mock",
        }, expected=200)
        self.assertTrue(reused_no_id["reused"])
        self.assertEqual(reused_no_id["taskId"], started["taskId"])

        # Same requestId reuses idempotently.
        reused_same_id = self.api("POST", "/api/workflows/screen/start", {
            "projectId": project["id"], "mode": "mock", "requestId": started["requestId"],
        }, expected=200)
        self.assertTrue(reused_same_id["reused"])
        self.assertEqual(reused_same_id["taskId"], started["taskId"])

        # Release webhook gate -> n8nStatus becomes triggered.
        self.webhook_gate.set()
        self.assertTrue(self.webhook_done.wait(timeout=1.0))
        self.assertTrue(wait_until(lambda: self.api("GET", f"/api/tasks/{started['taskId']}")["n8nStatus"] == "triggered"))
        self.assertEqual(len(self.webhook_calls), 1)
        self.assertEqual(self.webhook_calls[0]["headers"]["X-ResearchFlow-Token"], WEBHOOK_TOKEN)
        self.assertEqual(self.webhook_calls[0]["payload"], {
            "taskId": started["taskId"],
            "projectId": project["id"],
            "mode": "mock",
            "callbackBaseUrl": "http://127.0.0.1:8765",
        })

        # Screenable == 0 completes immediately with 200 and n8nStatus == skipped.
        no_screen_proj = self.make_project(rows=[
            record("x", abstractText=""),
            record("y", abstractDecision="纳入"),
        ])
        skipped = self.api("POST", "/api/workflows/screen/start", {
            "projectId": no_screen_proj["id"], "mode": "mock", "requestId": "no-screen",
        }, expected=200)
        self.assertEqual(skipped["status"], "completed")
        self.assertEqual(skipped["n8nStatus"], "skipped")
        self.assertFalse(skipped["reused"])
        self.assertEqual(len(self.webhook_calls), 1)
        detail = self.api("GET", f"/api/tasks/{skipped['taskId']}")
        steps = {s["id"]: s for s in detail["workflowSteps"]}
        self.assertEqual([s["id"] for s in detail["workflowSteps"]], WORKFLOW_STEP_IDS)
        self.assertEqual(steps["screen"]["status"], "skipped")
        self.assertEqual(steps["verify"]["status"], "skipped")
        self.assertEqual(steps["review"]["status"], "skipped")
        self.assertEqual(steps["summary"]["status"], "completed")

    def test_start_trigger_failure_marks_task_and_queued_items_failed(self):
        project = self.make_project()
        self.webhook_error = OrchestratorError("N8N_UNAVAILABLE", "n8n 触发失败（模拟）")
        started = self.api("POST", "/api/workflows/screen/start", {
            "projectId": project["id"], "mode": "mock", "requestId": "trigger-fail",
        }, expected=202)
        self.assertTrue(self.webhook_done.wait(timeout=1.0))
        self.assertTrue(wait_until(lambda: self.api("GET", f"/api/tasks/{started['taskId']}")["status"] == "failed"))
        detail = self.api("GET", f"/api/tasks/{started['taskId']}")
        self.assertEqual(detail["n8nStatus"], "failed")
        self.assertEqual(detail["workflowErrorCode"], "N8N_UNAVAILABLE")
        self.assertEqual(detail["counts"]["failed"], 2)
        self.assertEqual(detail["counts"]["queued"], 0)
        self.assertIsNotNone(detail["completedAt"])

    def test_cancel_blocks_unstarted_model_calls_and_handles_inflight(self):
        project = self.make_project()
        _, task = self.server.tasks.create({"projectId": project["id"], "requestId": "cancel-me", "mode": "mock"})
        item1, item2 = task["items"][0]["itemId"], task["items"][1]["itemId"]

        # Cancel immediately while all queued -> status becomes cancelled right away.
        cancelled = self.api("POST", f"/api/tasks/{task['taskId']}/cancel", {})
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(cancelled["cancelRequested"])
        self.assertEqual(cancelled["counts"]["cancelled"], 2)
        self.assertEqual(cancelled["items"][0]["errorCode"], "TASK_CANCELLED")

        # Attempting to process a cancelled item MUST NOT invoke the model.
        processed = self.api("POST", f"/api/tasks/{task['taskId']}/items/{item1}/process", {})
        self.assertEqual(processed["status"], "cancelled")
        self.assertEqual(self.model_calls, [])

        # Cancelling a terminal task returns 409 INVALID_STATE.
        again = self.api("POST", f"/api/tasks/{task['taskId']}/cancel", {}, expected=409)
        self.assertEqual(again["code"], "INVALID_STATE")

        # In-flight case: item1 running, item2 queued -> cancel marks item2 cancelled, task stays running,
        # then transitions to cancelled when item1 finishes.
        _, task2 = self.server.tasks.create({"projectId": project["id"], "requestId": "cancel-inflight", "mode": "mock"})
        t2_id = task2["taskId"]
        t2_item1, t2_item2 = task2["items"][0]["itemId"], task2["items"][1]["itemId"]
        entered = Event()
        release = Event()

        def slow_screener(plan, rec, mode):
            entered.set()
            release.wait(timeout=2.0)
            return response(model=MODEL, promptVersion=VERSION)

        self.screener_behavior = slow_screener
        worker = Thread(target=self.server.tasks.process, args=(t2_id, t2_item1), daemon=True)
        worker.start()
        self.assertTrue(entered.wait(timeout=1.0))

        mid = self.api("POST", f"/api/tasks/{t2_id}/cancel", {})
        self.assertEqual(mid["status"], "running")
        self.assertEqual(mid["counts"]["cancelled"], 1)
        self.assertEqual(mid["counts"]["running"], 1)

        release.set()
        worker.join(timeout=2.0)
        final = self.api("GET", f"/api/tasks/{t2_id}")
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["counts"]["suggested"], 1)
        self.assertEqual(final["counts"]["cancelled"], 1)
        # Processing the remaining cancelled item still invokes no new call.
        before = len(self.model_calls)
        self.api("POST", f"/api/tasks/{t2_id}/items/{t2_item2}/process", {})
        self.assertEqual(len(self.model_calls), before)

    def test_retry_failed_preserves_succeeded_and_respects_cap(self):
        project = self.make_project()
        _, task = self.server.tasks.create({"projectId": project["id"], "requestId": "retry-test", "mode": "mock"})
        tid = task["taskId"]
        item1, item2 = task["items"][0]["itemId"], task["items"][1]["itemId"]

        # item1 succeeds, item2 fails 3 times until attempt_count == max_attempts (3).
        def selective(plan, rec, mode):
            if "B" in rec["title"]:
                raise TimeoutError("simulated")
            return response(model=MODEL, promptVersion=VERSION)

        self.screener_behavior = selective
        self.api("POST", f"/api/tasks/{tid}/items/{item1}/process", {})
        for _ in range(3):
            self.api("POST", f"/api/tasks/{tid}/items/{item2}/process", {})

        partial = self.api("GET", f"/api/tasks/{tid}")
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["counts"]["suggested"], 1)
        self.assertEqual(partial["counts"]["failed"], 1)
        self.assertEqual(partial["items"][1]["attemptCount"], 3)
        self.assertEqual(partial["items"][1]["maxAttempts"], 3)

        # Retry when n8n down returns 503 and does NOT mutate failed state.
        self.n8n_reachable = False
        err = self.api("POST", f"/api/tasks/{tid}/retry-failed", {}, expected=503)
        self.assertEqual(err["code"], "N8N_UNAVAILABLE")
        self.assertEqual(self.api("GET", f"/api/tasks/{tid}")["status"], "partial")

        # Retry when n8n up increments max_attempts by 1, keeps item1 suggested, re-queues item2, returns 202.
        self.n8n_reachable = True
        self.webhook_done.clear()
        retried = self.api("POST", f"/api/tasks/{tid}/retry-failed", {}, expected=202)
        self.assertEqual(retried["n8nStatus"], "triggering")
        self.assertEqual(retried["items"][0]["status"], "suggested")
        self.assertEqual(retried["items"][1]["status"], "queued")
        self.assertEqual(retried["items"][1]["maxAttempts"], 4)
        self.assertIsNone(retried["items"][1]["errorCode"])
        self.assertTrue(self.webhook_done.wait(timeout=1.0))

        # No failed items left while queued -> 409 NO_FAILED_ITEMS.
        err = self.api("POST", f"/api/tasks/{tid}/retry-failed", {}, expected=409)
        self.assertEqual(err["code"], "NO_FAILED_ITEMS")

        # Now let item2 succeed -> task completes cleanly with 2 suggested items.
        self.screener_behavior = lambda plan, rec, mode: response(model=MODEL, promptVersion=VERSION)
        self.api("POST", f"/api/tasks/{tid}/items/{item2}/process", {})
        done = self.api("GET", f"/api/tasks/{tid}")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["counts"]["suggested"], 2)

        # Verify hard cap of 6 retries.
        with closing(self.server.store.connect()) as db, db:
            db.execute(
                "UPDATE screening_task_items SET status='failed', attempt_count=6, max_attempts=6 WHERE item_id=?",
                (item2,),
            )
        capped = self.api("POST", f"/api/tasks/{tid}/retry-failed", {}, expected=409)
        self.assertEqual(capped["code"], "MAX_ATTEMPTS_EXCEEDED")

    def test_workflow_steps_and_export_csv_json_with_formula_guard(self):
        project = self.make_project(rows=[
            record("a", title="=HYPERLINK(\"http://evil\")"),
            record("b", title=" +SUM(1,2)", abstractText="随机试验  设计。\n合成证据。"),
        ])
        # Legacy POST /api/workflows/screen shape stays intact.
        legacy = self.api("POST", "/api/workflows/screen", {
            "projectId": project["id"], "requestId": "legacy-shape", "mode": "mock",
        }, expected=201)
        for absent in ("cancelled", "cacheHits", "modelCalls"):
            self.assertNotIn(absent, legacy["counts"])
        for absent in ("triggerSource", "n8nStatus", "cancelRequested", "workflowSteps"):
            self.assertNotIn(absent, legacy)

        tid = legacy["taskId"]
        # Step evolution: queued
        d0 = self.api("GET", f"/api/tasks/{tid}")
        s0 = {s["id"]: s for s in d0["workflowSteps"]}
        self.assertEqual(list(s0), WORKFLOW_STEP_IDS)
        self.assertEqual(s0["screen"]["status"], "queued")
        self.assertEqual(s0["verify"]["status"], "pending")
        self.assertEqual(s0["summary"]["status"], "pending")

        # Process first item -> running, second item -> completed.
        self.api("POST", f"/api/tasks/{tid}/items/{legacy['items'][0]['itemId']}/process", {})
        d1 = self.api("GET", f"/api/tasks/{tid}")
        s1 = {s["id"]: s for s in d1["workflowSteps"]}
        self.assertEqual(s1["screen"]["status"], "running")
        self.assertEqual(s1["verify"]["processed"], 1)

        self.screener_behavior = lambda plan, rec, mode: (
            response(model=MODEL, promptVersion=VERSION, reason="@cmd|calc"),
            {"latencyMs": 37, "usage": None},
        )
        self.api("POST", f"/api/tasks/{tid}/items/{legacy['items'][1]['itemId']}/process", {})
        d2 = self.api("GET", f"/api/tasks/{tid}")
        s2 = {s["id"]: s for s in d2["workflowSteps"]}
        self.assertEqual(s2["screen"]["status"], "completed")
        self.assertEqual(s2["verify"]["status"], "completed")
        self.assertEqual(s2["review"]["status"], "pending")
        self.assertEqual(s2["summary"]["status"], "completed")

        # Review one suggestion -> review step running; review both -> completed.
        sug0 = d2["items"][0]["suggestion"]["suggestionId"]
        sug1 = d2["items"][1]["suggestion"]["suggestionId"]
        rev1 = self.api("POST", f"/api/suggestions/{sug0}/review", review_body(project, comment="-danger"))
        project["revision"] = rev1["revision"]
        d3 = self.api("GET", f"/api/tasks/{tid}")
        self.assertEqual({s["id"]: s for s in d3["workflowSteps"]}["review"]["status"], "running")
        self.api("POST", f"/api/suggestions/{sug1}/review", review_body(project, action="dismiss"))
        d4 = self.api("GET", f"/api/tasks/{tid}")
        self.assertEqual({s["id"]: s for s in d4["workflowSteps"]}["review"]["status"], "completed")

        # CSV export: UTF-8 BOM, exact columns, formula neutralization, numeric latency untouched.
        csv_bytes = self.api("GET", f"/api/tasks/{tid}/export?format=csv")
        self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
        reader = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
        self.assertEqual(tuple(reader[0].keys()), CSV_COLUMNS)
        self.assertTrue(reader[0]["title"].startswith("'="))
        self.assertTrue(reader[0]["review_comment"].startswith("'-"))
        self.assertTrue(reader[1]["title"].startswith("' +"))
        self.assertTrue(reader[1]["ai_reason"].startswith("'@"))
        self.assertEqual(reader[1]["latency_ms"], "37")

        # JSON export.
        exported = self.api("GET", f"/api/tasks/{tid}/export?format=json")
        self.assertEqual(exported["taskId"], tid)
        self.assertEqual(len(exported["items"]), 2)
        self.assertEqual(exported["items"][1]["latency_ms"], 37)

        # Invalid format -> 400.
        self.api("GET", f"/api/tasks/{tid}/export?format=xml", expected=400)

    def test_remote_host_and_origin_rejected_on_new_routes(self):
        self.api("GET", "/api/workflow/status", expected=403, headers={"Host": "evil.example"})
        self.api(
            "POST",
            "/api/workflows/screen/preflight",
            expected=403,
            headers={"Origin": "https://evil.example"},
        )
        self.api(
            "POST",
            "/api/workflows/screen/start",
            expected=403,
            headers={"Host": "evil.example"},
        )

    def test_idempotent_screening_tasks_migration(self):
        store = ProjectStore(self.directory / "legacy_tasks")
        with closing(store.connect()) as db, db:
            db.execute("""CREATE TABLE screening_tasks (
                task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, request_id TEXT NOT NULL,
                mode TEXT NOT NULL, status TEXT NOT NULL, plan_snapshot TEXT NOT NULL,
                plan_fingerprint TEXT NOT NULL, model_name TEXT NOT NULL, prompt_version TEXT NOT NULL,
                skipped_count INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            db.execute("""INSERT INTO screening_tasks VALUES (
                't1','p1','r1','mock','completed','{}','fp','mock','screening_v1',0,'2026-01-01','2026-01-01'
            )""")
        for _ in range(2):
            TaskService(store.connect)
            with closing(store.connect()) as db:
                cols = {row["name"]: row for row in db.execute("PRAGMA table_info(screening_tasks)")}
                for name in (
                    "cancel_requested", "trigger_source", "n8n_status",
                    "workflow_error_code", "workflow_error", "started_at", "completed_at",
                ):
                    self.assertIn(name, cols)
                row = db.execute("SELECT * FROM screening_tasks WHERE task_id='t1'").fetchone()
                self.assertEqual(row["cancel_requested"], 0)
                self.assertEqual(row["trigger_source"], "api")
                self.assertEqual(row["n8n_status"], "none")
                self.assertEqual(row["status"], "completed")


if __name__ == "__main__":
    unittest.main()
