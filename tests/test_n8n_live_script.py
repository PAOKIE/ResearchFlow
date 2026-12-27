"""Offline CLI checks. The simulated n8n transport uses the real mock task service."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import run_n8n_live_check as check
from workbench.server import ProjectStore
from workbench.services.tasks import TaskService


class OfflineWorkflow:
    """Emulate the workflow's HTTP nodes in process, including its no-work branch."""

    def __init__(self):
        self.imported = {}
        self.writes = []

    @contextmanager
    def server(self, port, folder, *, live=False, cache_identity=None):
        if live or cache_identity:
            raise AssertionError("mock only")
        self.store = ProjectStore(folder)
        self.tasks = TaskService(self.store.connect)
        yield

    def api(self, port, path, body=None):
        if path == "/api/llm/status":
            return {"configured": False, "lastTest": {"error": "hidden status detail"}}
        if path == "/api/projects":
            return self.store.create(body)
        if path.startswith("/api/tasks?projectId="):
            return self.tasks.list_tasks(path.split("=", 1)[1])
        if path.startswith("/api/tasks/"):
            return self.tasks.detail(path.rsplit("/", 1)[1])
        raise AssertionError("unexpected endpoint")

    def cli(self, folder, command, *args):
        if command == "--version":
            return "2.50.18\n"
        if command == "import:workflow":
            workflow = json.loads(Path(args[0].removeprefix("--input=")).read_text(encoding="utf-8"))
            node = next(n for n in workflow["nodes"] if n["name"] == "设置运行参数")
            params = {p["name"]: p["value"] for p in node["parameters"]["assignments"]["assignments"]}
            if params.pop("baseUrl") != "http://127.0.0.1:18999" or params["mode"] != "mock":
                raise AssertionError("unexpected workflow parameters")
            self.imported[f"{len(self.imported):016}"] = params
            return ""
        if command == "list:workflow":
            return "\n".join(self.imported)
        if command != "execute" or args[1] != "--rawOutput":
            raise AssertionError("unexpected CLI command")
        params = self.imported[args[0].removeprefix("--id=")]
        _, task = self.tasks.create(params)
        calls = []
        for item in task["items"]:
            if item["route"] == "screen" and item["status"] != "suggested":
                calls.append(self.tasks.process(task["taskId"], item["itemId"]))
        detail = self.tasks.detail(task["taskId"])
        self.writes.append([i["suggestionId"] for i in detail["items"] if i["suggestionId"]])
        runs = {"汇总查询任务": [{"data": {"main": [[{"json": detail}]]}}]}
        if calls:
            runs["调用单篇初筛"] = calls
        return "sk-fake-startup-log\n" + json.dumps({"data": {"resultData": {"runData": runs}}}) + "\nend"


class ScriptTests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", check.__file__, *args], cwd=check.ROOT,
                              capture_output=True, text=True, timeout=10)

    def test_live_requires_explicit_confirmation(self):
        for extra in ([], ["--confirm-l"]):
            result = self.cli("--mode", "live", "--dry-run", *extra)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--confirm-live", result.stderr)
            self.assertFalse(result.stdout)

    def test_rejects_private_paths_before_reading(self):
        for name in ("outputs/does-not-exist.json", "workbench/.data/unknown", ".env", ".n8n-data/x"):
            result = self.cli("--dry-run", "--backup", name)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("拒绝访问", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
        with TemporaryDirectory() as temp:
            alias = Path(temp) / "alias"
            alias.symlink_to(Path(temp) / "outputs" / "unread.json")
            result = self.cli("--dry-run", "--backup", str(alias))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("拒绝访问", result.stderr)

    def test_dry_run_rewrites_only_four_parameters_and_cleans_up(self):
        original = check.TEMPLATE.read_bytes()
        captured = []
        write = Path.write_text

        def observe(path, content, *args, **kwargs):
            result = write(path, content, *args, **kwargs)
            if path.name == check.TEMPLATE.name:
                captured.append((path, json.loads(path.read_text(encoding="utf-8"))))
            return result

        stream = StringIO()
        with patch.object(Path, "write_text", observe), redirect_stdout(stream), \
                patch.object(subprocess, "Popen", side_effect=AssertionError("no child processes")):
            self.assertEqual(check.main(["--dry-run", "--request-id", "p05-dry"]), 0)
        params = json.loads(stream.getvalue())["parameters"]
        self.assertEqual(params, {"mode": "mock", "requestId": "p05-dry", "projectId": "0" * 32,
                                  "baseUrl": "http://127.0.0.1:18765"})
        (path, workflow), = captured
        self.assertFalse(path.exists())
        self.assertNotEqual(path, check.TEMPLATE)
        expected = json.loads(original)
        node = next(n for n in expected["nodes"] if n["name"] == "设置运行参数")
        for field in node["parameters"]["assignments"]["assignments"]:
            field["value"] = params[field["name"]]
        self.assertEqual(workflow, expected)
        self.assertEqual(check.TEMPLATE.read_bytes(), original)

    def test_cannot_overwrite_template(self):
        result = self.cli("--dry-run", "--out", str(check.TEMPLATE))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("禁止覆盖", result.stderr)

    def test_mock_dry_run_overrides_an_unexpected_template_mode(self):
        template = json.loads(check.TEMPLATE.read_text(encoding="utf-8"))
        node = next(n for n in template["nodes"] if n["name"] == "设置运行参数")
        mode = next(p for p in node["parameters"]["assignments"]["assignments"] if p["name"] == "mode")
        mode["value"] = "unexpected"
        output = StringIO()
        with patch.object(check, "TEMPLATE") as source, redirect_stdout(output):
            source.read_text.return_value = json.dumps(template)
            self.assertEqual(check.main(["--dry-run"]), 0)
        self.assertEqual(json.loads(output.getvalue())["parameters"]["mode"], "mock")

    def test_redacts_keys_paths_and_free_text(self):
        payload = {"apiKey": "opaque-key", "reason": "sk-example.key-123 /Users/alice/private",
                   "nested": ["Bearer opaque-bearer", "/home/bob/private", r"C:\Users\carol\notes",
                              "RESEARCH_LLM_API_KEY=opaque-value", "https://user:pass@host/secret"],
                   "usage": {"promptTokens": 12}, "cacheHits": 5}
        clean = check.redact(payload)
        for fragment in ("opaque", "sk-", "alice", "bob", "carol", "secret", "pass@"):
            self.assertNotIn(fragment, json.dumps(clean))
        self.assertEqual(clean["usage"]["promptTokens"], 12)
        self.assertEqual(clean["cacheHits"], 5)

    def test_mock_import_execute_reuse_and_cache(self):
        fake = OfflineWorkflow()
        with TemporaryDirectory() as temp, patch.object(check, "workbench", fake.server), \
                patch.object(check, "api", fake.api), patch.object(check, "n8n", fake.cli), \
                patch.object(check, "free_port", return_value=18999), \
                patch("socket.socket.connect", side_effect=AssertionError("network forbidden")):
            out = Path(temp) / "reports/check.json"
            code = check.main(["--reuse-check", "--cache-check", "--out", str(out)])
            raw = out.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        report = json.loads(raw)
        self.assertTrue(report["requestId"].startswith("p05-check-mock-"))
        self.assertEqual(report["mode"], "mock")
        self.assertEqual(report["taskStatus"], "completed")
        self.assertIsNone(report["usage"])
        expected = json.loads(check.DEMO.with_name("expected_counts.json").read_text(encoding="utf-8"))
        self.assertEqual(report["counts"], dict(expected["completedCounts"], modelCalls=5, cacheHits=0))
        self.assertEqual(len(report["items"]), 8)
        for item in report["items"]:
            self.assertEqual(item["route"], expected["routes"][item["reportId"]])
            self.assertEqual(item["quoteLocatable"], bool(item["quote"]))
            self.assertEqual(set(item), {"reportId", "route", "status", "decision", "reason", "quote",
                                         "quoteLocatable", "missingInfo", "errorCode", "cacheHit",
                                         "latencyMs", "usage", "model", "promptVersion"})
        reuse, cache = report["idempotencyCheck"], report["cacheCheck"]
        self.assertTrue(reuse["passed"])
        self.assertEqual(reuse["processCalls"], 0)
        self.assertEqual(reuse["delta"], {"modelCalls": 0, "cacheHits": 0})
        self.assertEqual(reuse["counts"], report["counts"])
        self.assertTrue(cache["passed"])
        self.assertNotEqual(cache["requestId"], report["requestId"])
        self.assertEqual(cache["counts"]["modelCalls"], 0)
        self.assertEqual(cache["counts"]["cacheHits"], 5)
        first, second, third = fake.writes
        self.assertEqual(len(set(first)), 5)
        self.assertEqual(first, second)
        self.assertTrue(set(first).isdisjoint(third))
        for forbidden in ("sk-fake", "abstractText", "suggestionId", "planFingerprint", "hidden status detail"):
            self.assertNotIn(forbidden, raw)

    def test_partial_task_never_triggers_followup(self):
        fake = OfflineWorkflow()
        output = StringIO()
        with patch.object(check, "workbench", fake.server), patch.object(check, "api", fake.api), \
                patch.object(check, "n8n", fake.cli), patch.object(check, "free_port", return_value=18999), \
                patch.object(TaskService, "_screen", side_effect=TimeoutError), redirect_stdout(output):
            self.assertNotEqual(check.main(["--reuse-check", "--cache-check"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["counts"]["failed"], 5)
        self.assertEqual(report["checkError"], "INITIAL_TASK_INCOMPLETE")
        self.assertEqual(len(fake.writes), 1)

    def test_lost_cli_output_recovers_report_without_retry(self):
        fake = OfflineWorkflow()
        output = StringIO()

        def lost_output(folder, command, *args):
            raw = fake.cli(folder, command, *args)
            return "sk-discard-this-log" if command == "execute" else raw

        with patch.object(check, "workbench", fake.server), patch.object(check, "api", fake.api), \
                patch.object(check, "n8n", lost_output), patch.object(check, "free_port", return_value=18999), \
                redirect_stdout(output):
            self.assertNotEqual(check.main(["--reuse-check", "--cache-check"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["checkError"], "N8N_EXECUTION_UNVERIFIED")
        self.assertEqual(report["counts"]["suggested"], 5)
        self.assertNotIn("sk-discard", output.getvalue())
        self.assertEqual(len(fake.writes), 1)

    def test_rejects_wrong_cache_counts_or_mutation(self):
        task = {"taskId": "old", "requestId": "one", "counts": {"modelCalls": 5, "cacheHits": 0},
                "items": [{"suggestionId": "original"}], "status": "completed"}
        changed = dict(task, items=[{"suggestionId": "replacement"}])
        self.assertFalse(check.reuse_result(task, changed, 0)["passed"])
        self.assertFalse(check.reuse_result(task, task, 1)["passed"])
        cached = dict(task, taskId="new", requestId="two",
                      items=[dict(route="screen", status="suggested", cacheHit=True)] * 5,
                      counts=dict(modelCalls=1, cacheHits=5, suggested=5))
        self.assertFalse(check.cache_result(task, cached, 5)["passed"])

    def test_offline_guard_allows_cache_reads_but_denies_misses(self):
        with TemporaryDirectory() as temp, patch("workbench.server.WorkbenchServer") as server:
            store = ProjectStore(Path(temp))
            project = store.create(check.read_project(check.DEMO))
            service = TaskService(store.connect)
            params = dict(projectId=project["id"], requestId="seed", mode="mock")
            _, seed = service.create(params)
            first = seed["items"][0]
            self.assertEqual(service.process(seed["taskId"], first["itemId"])["status"], "suggested")
            check.offline_server("18999", temp, seed["model"], seed["promptVersion"])
            guarded = TaskService(store.connect, **server.call_args.kwargs)
            _, second = guarded.create(dict(params, requestId="guarded"))
            hit, miss = second["items"][:2]
            for item in (hit, miss):
                guarded.process(second["taskId"], item["itemId"])
            hit, miss = guarded.detail(second["taskId"])["items"][:2]
            self.assertTrue(hit["cacheHit"])
            self.assertEqual(hit["status"], "suggested")
            self.assertFalse(miss["cacheHit"])
            self.assertEqual(miss["status"], "failed")
            self.assertIsNone(miss["suggestion"])

    def test_usage_and_normalized_quote(self):
        usage = {"promptTokens": 3, "completionTokens": 4, "totalTokens": 7}
        item = dict(reportId="R", route="screen", status="suggested", usage=usage, latencyMs=8,
                    abstractText="a\nb  c", suggestion={"quote": "a b c"})
        result = check.item_report(item, {})
        self.assertEqual(result["usage"], usage)
        self.assertTrue(result["quoteLocatable"])
        item["suggestion"]["quote"] = "missing"
        self.assertFalse(check.item_report(item, {})["quoteLocatable"])
        self.assertIsNone(check.usage(None))

    def test_cli_failure_does_not_print_raw_output(self):
        stderr = StringIO()
        error = subprocess.CalledProcessError(1, ["sk-unsafe"], output="/Users/alice/file")
        with patch.object(check, "n8n", side_effect=error), redirect_stderr(stderr):
            self.assertNotEqual(check.main([]), 0)
        self.assertNotIn("sk-unsafe", stderr.getvalue())
        self.assertNotIn("alice", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
