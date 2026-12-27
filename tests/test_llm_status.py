"""P0.5 model and task contracts, using only synthetic data and local socket pairs."""

from collections import deque
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_screening import FakeModel
from tests.test_tasks import PairServer, record, request, response
from workbench.server import Handler, ProjectStore
from workbench.services import llm, screening
from workbench.services.tasks import TaskService


KEY = "synthetic-only-key-82"
MODEL = "local-synthetic"
URL = "http://127.0.0.1:8123/v1?private=hidden"
RAW_USAGE = {"prompt_tokens": 13, "completion_tokens": 7, "total_tokens": 20}
USAGE = {"promptTokens": 13, "completionTokens": 7, "totalTokens": 20}
VALID = {"decision": "纳入", "reason": "符合对照试验要求。", "quote": "A controlled trial", "missingInfo": []}


def envelope(suggestion=VALID, usage=RAW_USAGE):
    content = json.dumps(suggestion) if isinstance(suggestion, dict) else suggestion
    payload = {"choices": [{"message": {"content": content}}]}
    if usage is not None:
        payload["usage"] = usage
    return json.dumps(payload).encode()


class LocalTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        env = patch.dict(os.environ, {
            "RESEARCH_LLM_BASE_URL": URL, "RESEARCH_LLM_API_KEY": KEY,
            "RESEARCH_LLM_MODEL": MODEL, "RESEARCH_LLM_MAX_RETRIES": "4", "no_proxy": "*",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        logs = patch.object(Handler, "log_message")
        logs.start()
        self.addCleanup(logs.stop)
        self.server = PairServer(0, self.directory)
        self.addCleanup(self.server.server_close)
        fake = self.fake = ThreadingHTTPServer(("127.0.0.1", 8123), FakeModel, bind_and_activate=False)
        self.addCleanup(fake.server_close)
        fake.received, fake.replies = [], deque()

        def local_connect(client):
            if (client.host, client.port) != fake.server_address:
                raise AssertionError("Only the fake model is allowed")
            client.sock, peer = socket.socketpair()
            client.sock.settimeout(client.timeout)
            fake.process_request(peer, fake.server_address)

        transport = patch.object(HTTPConnection, "connect", local_connect)
        transport.start()
        self.addCleanup(transport.stop)

    def api(self, method, path, data=None, status=200, headers=None):
        actual, body = request(self.server, method, path, data, headers=headers)
        self.assertNotIn(KEY, str(body))
        self.assertNotIn("private=hidden", str(body))
        self.assertEqual(actual, status, body)
        return body

    def status(self):
        return self.api("GET", "/api/llm/status")

    def probe(self, data=None, status=200):
        return self.api("POST", "/api/llm/test", {} if data is None else data, status)

    def test_unconfigured_status_and_probe_never_call_or_mock(self):
        del os.environ["RESEARCH_LLM_API_KEY"]
        with patch.object(screening, "screen_one", side_effect=AssertionError("unexpected fallback")):
            status = self.status()
            self.assertFalse(status["configured"])
            self.assertEqual(status["mode"], "unconfigured")
            self.assertIsNone(status["endpointHost"])
            self.assertIsNone(status["model"])
            self.assertEqual(status["errorCode"], "LLM_NOT_CONFIGURED")
            self.assertIsNone(status["lastTest"])
            failure = self.probe(status=503)
            self.assertFalse(failure["ok"])
            self.assertEqual(failure["code"], "LLM_NOT_CONFIGURED")
            self.assertEqual(failure["lastTest"], self.status()["lastTest"])
        self.assertEqual(self.fake.received, [])

    def test_status_is_read_only_and_prompt_import_has_fallback(self):
        with patch.object(llm, "call_chat_completion_detailed", side_effect=AssertionError):
            status = self.status()
            self.assertTrue(status["configured"])
            self.assertEqual(status["mode"], "live")
            self.assertEqual(status["endpointHost"], "127.0.0.1")
            self.assertEqual(status["model"], MODEL)
            self.assertEqual(status["temperature"], 0.0)
            self.assertIsNone(status["lastTest"])
            self.assertIn(status["promptVersion"], status["availablePromptVersions"])
            with patch.dict(sys.modules, {"workbench.services.screening": None}):
                fallback = self.status()
                self.assertEqual(fallback["availablePromptVersions"], ["screening_v1"])
                self.assertEqual(fallback["promptVersion"], "screening_v1")
        self.assertEqual(self.fake.received, [])

    def test_success_and_absent_usage(self):
        for index, raw in enumerate((RAW_USAGE, None), 1):
            with self.subTest(raw=raw):
                self.fake.replies.append((200, envelope(usage=raw), 0.025))
                body = self.probe({"promptVersion": "screening_v1"} if raw else {})
                self.assertTrue(body["ok"])
                self.assertEqual(body["model"], MODEL)
                self.assertEqual(body["decision"], "纳入")
                self.assertEqual(body["promptVersion"], "screening_v1")
                self.assertIs(type(body["latencyMs"]), int)
                self.assertGreaterEqual(body["latencyMs"], 20)
                self.assertEqual(body["usage"], USAGE if raw else None)
                last = self.status()["lastTest"]
                self.assertEqual(last, body["lastTest"])
                self.assertEqual(last, dict(testedAt=last["testedAt"], status="ok", errorCode=None,
                                            error=None, usage=body["usage"], latencyMs=body["latencyMs"]))
                self.assertEqual(len(self.fake.received), index)
                sent = self.fake.received[-1][2]
                self.assertIs(sent["stream"], False)
                self.assertEqual(sent["temperature"], 0.0)
                self.assertEqual(len(sent["messages"]), 2)
                synthetic = json.loads(sent["messages"][1]["content"])
                self.assertIn(VALID["quote"], synthetic["record"]["abstractText"])

    def test_single_attempt_errors_are_redacted_and_recorded(self):
        cases = [
            (200, envelope(), 0.3, 503, "LLM_TIMEOUT"),
            (429, KEY.encode(), 0, 503, "LLM_RATE_LIMITED"),
            (401, KEY.encode(), 0, 503, "LLM_HTTP_ERROR"),
            (500, KEY.encode(), 0, 503, "LLM_UNAVAILABLE"),
            (200, KEY.encode(), 0, 422, "INVALID_MODEL_OUTPUT"),
            (200, envelope(KEY), 0, 422, "INVALID_MODEL_OUTPUT"),
            (200, envelope(dict(VALID, quote=KEY)), 0, 422, "INVALID_QUOTE"),
        ]
        for status, data, delay, expected, code in cases:
            with self.subTest(code=code, status=status):
                os.environ["RESEARCH_LLM_TIMEOUT"] = "0.08" if delay else "2"
                self.fake.replies.append((status, data, delay))
                before = len(self.fake.received)
                body = self.probe(status=expected)
                self.assertFalse(body["ok"])
                self.assertEqual(body["code"], code)
                self.assertIs(type(body["latencyMs"]), int)
                if delay:
                    self.assertGreaterEqual(body["latencyMs"], 60)
                last = self.status()["lastTest"]
                self.assertEqual(last, body["lastTest"])
                self.assertEqual(last["status"], "failed")
                self.assertEqual(last["errorCode"], code)
                self.assertEqual(last["latencyMs"], body["latencyMs"])
                self.assertEqual(len(self.fake.received), before + 1)

    def test_rejects_remote_origins_and_non_probe_data(self):
        for headers in ({"Origin": "https://invalid.example"}, {"Host": "invalid.example"}):
            self.api("POST", "/api/llm/test", status=403, headers=headers)
        self.assertIsNone(self.status()["lastTest"])
        for data in ({"promptVersion": "../unknown"}, {"promptVersion": None},
                     {"promptVersion": []}, {"abstract": KEY}):
            result = self.probe(data, 400)
            self.assertEqual(result["code"], "INVALID_REQUEST")
            self.assertEqual(result["lastTest"]["status"], "failed")
        self.assertEqual(self.fake.received, [])

    def test_temperature_endpoint_usage_and_exception_chains(self):
        for value in ("-0.1", "2.1", "nan", "inf", "", KEY):
            with patch.dict(os.environ, RESEARCH_LLM_TEMPERATURE=value):
                with self.assertRaises(llm.LLMError) as caught:
                    llm.load_llm_config()
                self.assertEqual(caught.exception.code, "LLM_NOT_CONFIGURED")
                self.assertIsNone(caught.exception.__context__)
                self.assertNotIn(KEY, str(caught.exception))
        os.environ["RESEARCH_LLM_TEMPERATURE"] = "2"
        self.assertEqual(self.status()["temperature"], 2.0)
        self.fake.replies.append((200, envelope(), 0))
        detailed = llm.call_chat_completion_detailed(system_prompt="test", user_content="{}", temperature=0.5)
        self.assertEqual(self.fake.received[-1][2]["temperature"], 0.5)
        self.assertEqual(detailed["usage"], USAGE)
        self.assertEqual(detailed["model"], MODEL)
        for url, host in (("https://name:pass@Example.org:444/v1?token=x", "example.org"),
                          ("http://[::1]:8000", "::1"), ("http://a:bad", None),
                          ("file:///v1", None), ("", None), ("https://[bad", None)):
            with patch.dict(os.environ, RESEARCH_LLM_BASE_URL=url):
                self.assertEqual(llm.safe_endpoint_host(), host)
        for bad in (None, {}, [], dict(RAW_USAGE, total_tokens=True), dict(RAW_USAGE, prompt_tokens=-1),
                    dict(RAW_USAGE, completion_tokens="7"), {"total_tokens": 20}):
            self.assertIsNone(llm.parse_usage({"usage": bad}))
        with patch.object(HTTPConnection, "connect", side_effect=ConnectionRefusedError(KEY)):
            with self.assertRaises(llm.LLMError) as caught:
                llm.call_chat_completion_detailed(system_prompt="test", user_content="{}", max_retries=0)
            self.assertIsNone(caught.exception.__context__)
            self.assertIsNone(caught.exception.__cause__)
            self.assertNotIn(KEY, str(caught.exception))

    def test_task_versions_cache_failures_and_partial_usage(self):
        calls = []

        def screen(*, plan, record, mode, prompt_version):
            calls.append(prompt_version)
            if record["title"] == "failure":
                raise TimeoutError(KEY)
            usage = None if record["title"] == "no usage" else USAGE
            return (response(model=MODEL, promptVersion=prompt_version), {"latencyMs": 21, "usage": usage})

        rows = [record(), record("b"), record("c", title="no usage"), record("d", title="failure"),
                record("e", abstractText=""), record("f", abstractDecision="纳入")]
        project = self.server.store.create({"title": "Synthetic", "plan": {"question": "q", "include": "i"},
                                            "screening": rows})
        project_id = project["id"]

        def create(rid):
            return self.api("POST", "/api/workflows/screen",
                            {"projectId": project_id, "requestId": rid, "mode": "live"}, 201)

        def process(task):
            url = "/api/tasks/" + task["taskId"]
            for item in task["items"]:
                self.api("POST", url + "/items/" + item["itemId"] + "/process", {})
            detail = self.api("GET", url)
            listed = self.api("GET", "/api/tasks?projectId=" + project_id)["tasks"]
            self.assertEqual(listed[0]["counts"], detail["counts"])
            return detail

        with patch.object(screening, "current_prompt_version", create=True,
                          side_effect=lambda: os.environ.get("RESEARCH_PROMPT_VERSION", "screening_v1")), \
                patch.object(screening, "screen_one_with_meta", screen, create=True):
            first = create("first")
            self.assertEqual(first["promptVersion"], "screening_v1")
            os.environ["RESEARCH_PROMPT_VERSION"] = "screening_v2"
            detail = process(first)
            self.assertEqual(calls, ["screening_v1"] * 4)
            self.assertEqual(detail["usage"], dict(promptTokens=26, completionTokens=14,
                                                   totalTokens=40, reportedItems=2))
            self.assertEqual(detail["counts"]["modelCalls"], 4)
            self.assertEqual(detail["counts"]["cacheHits"], 0)
            self.assertEqual(detail["items"][0]["latencyMs"], 21)
            self.assertEqual(detail["items"][0]["usage"], USAGE)
            self.assertIsNone(detail["items"][2]["usage"])
            self.assertEqual(detail["items"][3]["errorCode"], "LLM_TIMEOUT")
            second = process(create("new-version"))
            self.assertEqual(calls[4:], ["screening_v2"] * 4)
            self.assertEqual(second["counts"]["cacheHits"], 0)
            repeated = process(create("repeat"))
            self.assertEqual(repeated["counts"]["cacheHits"], 3)
            self.assertEqual(repeated["counts"]["modelCalls"], 1)
            self.assertEqual(len(calls), 9)
            self.assertIsNone(repeated["usage"])
            for index, item in enumerate(repeated["items"]):
                self.assertIs(item["cacheHit"], index < 3)
                self.assertIsNone(item["usage"])
                self.assertIsNone(item["latencyMs"])
        self.assertEqual(self.fake.received, [])

    def test_v2_probe_and_task_use_the_same_prompt_and_reported_metrics(self):
        os.environ["RESEARCH_PROMPT_VERSION"] = "screening_v2"
        self.assertEqual(self.status()["promptVersion"], "screening_v2")
        self.fake.replies.append((200, envelope(), 0))
        self.assertEqual(self.probe({"promptVersion": "screening_v2"})["promptVersion"], "screening_v2")
        project = self.server.store.create({
            "title": "Synthetic", "plan": {"question": "sensor", "include": "trial"},
            "screening": [record(abstractText="A controlled trial measured sensor accuracy.")],
        })
        tasks = self.server.tasks
        _, task = tasks.create({"projectId": project["id"], "requestId": "v2", "mode": "live"})
        os.environ["RESEARCH_PROMPT_VERSION"] = "screening_v1"
        self.fake.replies.append((200, envelope(), 0.025))
        tasks.process(task["taskId"], task["items"][0]["itemId"])
        detail = tasks.detail(task["taskId"])
        item = detail["items"][0]
        self.assertEqual(item["suggestion"]["promptVersion"], "screening_v2")
        self.assertGreaterEqual(item["latencyMs"], 20)
        self.assertEqual(item["usage"], USAGE)
        self.assertEqual(detail["usage"], dict(USAGE, reportedItems=1))
        self.assertEqual(len(self.fake.received), 2)
        probe, task_request = [entry[2]["messages"] for entry in self.fake.received]
        self.assertEqual(probe[0], task_request[0])
        self.assertNotEqual(probe[1], task_request[1])

    def test_legacy_module_without_metadata_or_prompt_argument(self):
        def screen_one(*, plan, record, mode):
            return response()

        old = SimpleNamespace(screen_one=screen_one, PROMPT_VERSION="screening_v1",
                              is_live_configured=lambda: False, current_model_name=lambda mode: response()["model"])
        project = self.server.store.create({"title": "Synthetic", "plan": {"question": "q", "include": "i"},
                                            "screening": [record()]})
        with patch.dict(sys.modules, {"workbench.services.screening": old}):
            tasks = self.server.tasks
            _, task = tasks.create({"projectId": project["id"], "requestId": "legacy", "mode": "mock"})
            tasks.process(task["taskId"], task["items"][0]["itemId"])
            detail = tasks.detail(task["taskId"])
            self.assertEqual(detail["counts"]["modelCalls"], 1)
            self.assertEqual(detail["status"], "completed")
            self.assertIsNone(detail["usage"])
            self.assertIsNone(detail["items"][0]["latencyMs"])

    def test_existing_items_are_migrated_once_without_data_loss(self):
        store = ProjectStore(self.directory / "legacy")
        with closing(store.connect()) as db, db:
            db.execute("""CREATE TABLE screening_task_items (
                item_id TEXT PRIMARY KEY, task_id TEXT, status TEXT, abstract_snapshot TEXT,
                attempt_count INTEGER, suggestion_id TEXT)""")
            db.execute("INSERT INTO screening_task_items VALUES ('old','t','suggested','synthetic',2,'s')")
        for _ in range(2):
            TaskService(store.connect)
            with closing(store.connect()) as db:
                columns = {row["name"]: row for row in db.execute("PRAGMA table_info(screening_task_items)")}
                self.assertEqual(columns["cache_hit"]["notnull"], 1)
                self.assertEqual(columns["cache_hit"]["dflt_value"], "0")
                row = db.execute("SELECT * FROM screening_task_items").fetchone()
                self.assertEqual(tuple(row), ("old", "t", "suggested", "synthetic", 2, "s", 0, None, None))


if __name__ == "__main__":
    unittest.main()
