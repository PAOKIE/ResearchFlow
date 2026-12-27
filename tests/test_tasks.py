"""Screening API tests with synthetic records, temporary SQLite databases and no model network."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
import time
import unittest
from unittest.mock import patch
import warnings

from workbench.server import Handler, ProjectStore, WorkbenchServer
from workbench.services.tasks import TaskService


PLAN = {"question": "合成问题", "include": "随机试验", "exclude": "", "reviewers": "保密"}
MODEL = "mock-deterministic-v1"
VERSION = "screening_v1"
ID_PATTERN = r"^[a-f0-9]{32}$"


def record(key="a", **changes):
    return {
        "id": key, "reportId": "R-" + key, "title": "合成题名" + key,
        "abstractText": "随机试验  设计。\n合成证据。", "abstractDecision": "待定",
        "abstract1": "纳入", "abstract2": "排除", "full1": "排除", "full2": "纳入",
        "fullDecision": "待定", "reason": "原有理由", "notes": "不可外传", **changes,
    }


def response(**changes):
    return {"decision": "纳入", "quote": "随机试验 设计。 合成证据。", "reason": "【模拟】符合设计要求",
            "missingInfo": ["盲法"], "model": MODEL, "promptVersion": VERSION, **changes}


class PairServer(WorkbenchServer):
    """Only used if the OS denies TCP bind. ThreadingHTTPServer still handles real HTTP bytes."""

    def server_bind(self):
        self.server_name, self.server_port = self.server_address

    def server_activate(self):
        pass


@contextmanager
def serve(directory, **options):
    try:
        server = WorkbenchServer(0, directory, **options)
    except PermissionError as exc:
        if exc.filename:
            raise
        warnings.warn("TCP bind denied. Exercising HTTP over socketpair.", RuntimeWarning)
        server = PairServer(0, directory, **options)
    with server:
        if isinstance(server, PairServer):
            yield server
            return
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def request(server, method, path, data=None, headers=None, timeout=5):
    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)) as client:
        if isinstance(server, PairServer):
            client.sock, peer = socket.socketpair()
            client.sock.settimeout(timeout)
            server.process_request(peer, ("127.0.0.1", 0))
        body = None
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        client.request(method, path, body, headers or {})
        with client.getresponse() as result:
            raw = result.read()
            if result.headers.get_content_type() == "application/json":
                return result.status, json.loads(raw)
            return result.status, raw


def process_url(task, index=0):
    return f"/api/tasks/{task['taskId']}/items/{task['items'][index]['itemId']}/process"


def review_body(project, action="accept", **changes):
    return {"projectId": project["id"], "revision": project["revision"], "action": action,
            "reviewer": "研究员甲", "comment": "已核对", **changes}


class TaskTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.calls = []
        self.model, self.version = MODEL, VERSION
        self.behavior = lambda: response(model=self.model, promptVersion=self.version)
        log = patch.object(Handler, "log_message", lambda *args: None)
        log.start()
        self.addCleanup(log.stop)
        manager = serve(self.directory, screener=self.screen, model_name_fn=lambda mode: self.model,
                        prompt_version_fn=lambda: self.version)
        self.server = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)

    def screen(self, *, plan, record, mode):
        self.calls.append((plan, record, mode))
        return self.behavior()

    def api(self, method, path, data=None, *, status=200, code=None, **kwargs):
        actual, body = request(self.server, method, path, data, **kwargs)
        self.assertEqual(actual, status, body)
        if code:
            self.assertEqual(set(body), {"error", "code"})
            self.assertEqual(body["code"], code)
            self.assertTrue(body["error"])
        return body

    def new(self, rows=None, plan=PLAN, **extra):
        return self.api("POST", "/api/projects", {
            "title": "合成项目", "plan": plan, "screening": [record()] if rows is None else rows, **extra,
        }, status=201)

    def get(self, project):
        return self.api("GET", "/api/projects/" + project["id"])

    def save(self, project):
        return self.api("PUT", "/api/projects/" + project["id"], project)

    def create(self, project, rid="req.A:_-1", mode="mock", status=201, code=None):
        return self.api("POST", "/api/workflows/screen", {
            "projectId": project["id"], "requestId": rid, "mode": mode,
        }, status=status, code=code)

    def detail(self, task):
        return self.api("GET", "/api/tasks/" + task["taskId"])

    def process(self, task, index=0, **kwargs):
        return self.api("POST", process_url(task, index), {}, **kwargs)

    def suggested(self, project):
        task = self.create(project)
        result = self.process(task)
        self.assertEqual(result["status"], "suggested")
        return task, "/api/suggestions/" + result["suggestionId"] + "/review"

    def test_existing_database_and_runs_survive_repeated_startup(self):
        store = ProjectStore(self.directory / "legacy")
        original = store.create({"title": "旧项目", "screening": [record()], "plan": PLAN,
                                 "runs": [{"id": "old-run", "summary": {"estimate": 0.2}}]})
        with closing(store.connect()) as db:
            schema = db.execute("SELECT sql FROM sqlite_master WHERE name='projects'").fetchone()[0]
            payload = db.execute("SELECT payload FROM projects").fetchone()[0]
            for _ in range(2):
                TaskService(store.connect, screener=self.screen)
                self.assertEqual(store.get(original["id"]), original)
                self.assertEqual(db.execute("SELECT payload FROM projects").fetchone()[0], payload)
                self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='projects'").fetchone()[0], schema)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            names = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            self.assertEqual({r[0] for r in names}, {"projects", "screening_tasks", "screening_task_items",
                                                     "screening_suggestions", "screening_reviews", "screening_cache"})

    def test_routing_snapshot_fields_and_idempotency(self):
        p = self.new([record(), record("b", abstractText=" \t\n"), record("c", abstractDecision="纳入", abstractText=""),
                      record("d", abstractDecision="排除"), record("e", fullDecision="纳入"),
                      record("f", fullDecision="排除"), record("g", abstractDecision="纳入")])
        t = self.create(p)
        self.assertEqual(t, self.create(p, status=200))
        self.create(p, mode="live", status=409, code="IDEMPOTENCY_CONFLICT")
        self.assertEqual(set(t), {"taskId", "projectId", "requestId", "mode", "model", "promptVersion",
                                  "status", "counts", "items"})
        self.assertEqual(t["status"], "queued")
        self.assertEqual(t["counts"], dict(total=4, screen=1, queued=1, running=0, suggested=0,
                                           failed=0, needsAbstract=1, fulltextReview=2, skipped=3))
        self.assertEqual([i["route"] for i in t["items"]], ["screen", "needs_abstract", "fulltext_review", "fulltext_review"])
        self.assertRegex(t["taskId"], ID_PATTERN)
        for index, item in enumerate(t["items"]):
            self.assertRegex(item["itemId"], ID_PATTERN)
            self.assertEqual(set(item), {"itemId", "recordId", "reportId", "route", "status"})
            if index:
                self.assertEqual(self.process(t, index), dict(itemId=item["itemId"], status=item["route"],
                                                            suggestionId=None, errorCode=None, error=None))
        self.assertFalse(self.calls)
        result = self.api("POST", process_url(t))  # no content type or body
        self.assertRegex(result["suggestionId"], ID_PATTERN)
        self.assertEqual(self.process(self.create(p, status=200)), result)
        self.assertEqual(self.calls, [({"question": "合成问题", "include": "随机试验", "exclude": ""},
                                      {"title": "合成题名a", "abstractText": record()["abstractText"]}, "mock")])
        detail = self.detail(t)
        self.assertEqual(detail["status"], "completed")
        p06_fields = {"triggerSource", "n8nStatus", "cancelRequested", "workflowErrorCode",
                      "workflowError", "startedAt", "completedAt"}
        self.assertEqual(set(detail), set(t) | {"createdAt", "updatedAt", "planFingerprint", "usage", "workflowSteps"} | p06_fields)
        self.assertEqual(detail["planFingerprint"], sha256(
            '{"exclude":"","include":"随机试验","question":"合成问题"}'.encode()).hexdigest())
        first = detail["items"][0]
        self.assertEqual(set(first), set(t["items"][0]) | {"title", "abstractText", "suggestionId", "error",
                                                         "errorCode", "attemptCount", "maxAttempts", "suggestion",
                                                         "cacheHit", "latencyMs", "usage"})
        self.assertEqual(first["suggestion"], {**response(), "suggestionId": result["suggestionId"],
                         "itemId": first["itemId"], "recordId": "a", "reportId": "R-a", "mode": "mock",
                         "reviewStatus": "pending", "review": None})
        self.assertIsNone(detail["items"][1]["suggestion"])
        self.assertEqual(self.get(p), p)

    def test_no_screen_batches_without_plan(self):
        for rows, missing, full, skipped in [
            ([], 0, 0, 0), ([record(abstractText=""), {"id": "b"}], 2, 0, 0),
            ([record(abstractDecision="纳入", abstractText="")], 0, 1, 0),
            ([record(abstractDecision="排除"), record("b", fullDecision="排除")], 0, 0, 2),
        ]:
            with self.subTest(rows=len(rows)):
                t = self.create(self.new(rows, plan={}))
                self.assertEqual(t["status"], "completed")
                self.assertEqual(t["counts"], dict(total=missing + full, screen=0, queued=0, running=0,
                                                   suggested=0, failed=0, needsAbstract=missing,
                                                   fulltextReview=full, skipped=skipped))
        self.assertFalse(self.calls)

    def test_validation_local_access_and_missing_resources(self):
        p = self.new()
        for rid in ["", "a" * 129, "x\n", "非法", None, 3]:
            self.create(p, rid, status=400, code="INVALID_REQUEST")
        self.create(p, "a" * 128)
        self.create(p, mode="other", status=400, code="INVALID_REQUEST")
        self.create({"id": "A" * 32}, status=400, code="INVALID_REQUEST")
        self.create({"id": "0" * 32}, status=404, code="NOT_FOUND")
        for path in ["/api/tasks", "/api/tasks?projectId=2", "/api/tasks/xyz"]:
            self.api("GET", path, status=400, code="INVALID_REQUEST")
        missing = "0" * 32
        self.api("GET", "/api/tasks/" + missing, status=404, code="NOT_FOUND")
        self.api("POST", f"/api/tasks/{missing}/items/{missing}/process", {}, status=404, code="NOT_FOUND")
        self.api("POST", f"/api/suggestions/{missing}/review", review_body(p), status=404, code="NOT_FOUND")
        self.api("GET", "/api/projects", headers={"Host": "remote.example"}, status=403, code="FORBIDDEN")
        self.api("POST", "/api/workflows/screen", headers={"Origin": "https://remote.example"},
                 status=403, code="FORBIDDEN")
        self.api("POST", "/api/projects", [], status=400, code="INVALID_REQUEST")
        self.api("POST", process_url(self.create(p)), {"id": "override"}, status=400, code="INVALID_REQUEST")

    def test_plan_requirements_and_unconfigured_live(self):
        for plan in [{}, {"question": " ", "include": "yes"}, {"question": "q", "exclude": "  "}]:
            self.create(self.new(plan=plan), status=422, code="PLAN_INCOMPLETE")
        p = self.new(plan={"question": "q", "exclude": "x"})
        self.assertEqual(self.create(p)["status"], "queued")
        data = dict(projectId=p["id"], requestId="live", mode="live")
        with patch.dict(sys.modules, {"workbench.services.screening": None}), serve(self.directory) as server:
            status, error = request(server, "POST", "/api/workflows/screen", data)
            self.assertEqual((status, error["code"]), (503, "LLM_NOT_CONFIGURED"))
        with serve(self.directory, screener=self.screen, is_live_configured_fn=lambda: False) as server:
            status, error = request(server, "POST", "/api/workflows/screen", data)
            self.assertEqual((status, error["code"]), (503, "LLM_NOT_CONFIGURED"))
        self.assertFalse(self.calls)

    def test_cache_dimensions_and_project_isolation(self):
        p, other = self.new(), self.new()
        seen = set()

        def run(project, rid, expected_calls, mode="mock"):
            t = self.create(project, rid, mode)
            processed = self.process(t)
            self.assertEqual(processed["status"], "suggested")
            self.assertNotIn(processed["suggestionId"], seen)
            seen.add(processed["suggestionId"])
            self.assertEqual(len(self.calls), expected_calls)
            return t

        first = run(p, "one", 1)
        expected_input = {
            "projectId": p["id"], "plan": {"question": "合成问题", "include": "随机试验", "exclude": ""},
            "title": record()["title"], "abstractText": record()["abstractText"],
            "mode": "mock", "model": MODEL, "promptVersion": VERSION,
        }
        encoded = json.dumps(expected_input, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        with closing(self.server.store.connect()) as db:
            self.assertEqual(db.execute("SELECT cache_key FROM screening_cache").fetchone()[0],
                             sha256(encoded).hexdigest())
        run(p, "two", 1)
        second = run(other, "one", 2)
        self.api("POST", f"/api/tasks/{first['taskId']}/items/{second['items'][0]['itemId']}/process",
                 {}, status=404, code="NOT_FOUND")
        self.assertEqual([r["requestId"] for r in self.api("GET", "/api/tasks?projectId=" + p["id"])["tasks"]],
                         ["two", "one"])
        other_tasks = self.api("GET", "/api/tasks?projectId=" + other["id"])["tasks"]
        self.assertEqual([r["taskId"] for r in other_tasks], [second["taskId"]])
        p06_summary_fields = {"triggerSource", "n8nStatus", "cancelRequested", "workflowErrorCode",
                              "workflowError", "startedAt", "completedAt"}
        self.assertEqual(set(other_tasks[0]), (set(second) - {"items"}) | {"createdAt", "updatedAt"} | p06_summary_fields)
        p["screening"][0].update(notes="无关字段", reportId="R-other", id="changed-row-id")
        p["plan"]["reviewers"] = "另一人"
        p = self.save(p)
        run(p, "display-only", 2)
        p["screening"][0]["title"] += "更正"
        p = self.save(p)
        run(p, "title", 3)
        p["screening"][0]["abstractText"] += "补充"
        p = self.save(p)
        run(p, "abstract", 4)
        p["plan"]["include"] += "补充"
        p = self.save(p)
        run(p, "plan", 5)
        self.model = "different-model"
        run(p, "model", 6)
        self.version = "screening_v2"
        run(p, "prompt", 7)
        run(p, "mode", 8, "live")
        run(p, "repeat", 8, "live")
        self.assertEqual(self.get(other), other)

    def test_injected_screener_without_metadata_callbacks(self):
        p = self.new()
        self.model, self.version = "test-model", "test-prompt"
        with serve(self.directory, screener=self.screen) as server:
            for rid in ("first", "repeat"):
                status, task = request(server, "POST", "/api/workflows/screen",
                                       dict(projectId=p["id"], requestId=rid, mode="mock"))
                self.assertEqual(status, 201)
                status, result = request(server, "POST", process_url(task), {})
                self.assertEqual((status, result["status"]), (200, "suggested"))
        self.assertEqual(len(self.calls), 1)

    def test_snapshot_precedes_edits_and_screener_holds_no_write_lock(self):
        p = self.new()
        t = self.create(p)
        p["screening"][0]["abstractText"] = "后来改过的摘要"
        p["plan"]["question"] = "新问题"
        p = self.save(p)
        observed = []

        def inspect():
            # Both reads and writes go through different HTTP threads and SQLite connections.
            with ThreadPoolExecutor(2) as pool:
                reading = pool.submit(request, self.server, "GET", "/api/tasks/" + t["taskId"], timeout=2)
                writing = pool.submit(request, self.server, "PUT", "/api/projects/" + p["id"],
                                      {**p, "title": "处理中编辑"}, timeout=2)
                observed.extend([reading.result(), writing.result()])
            return response()

        self.behavior = inspect
        self.assertEqual(self.process(t)["status"], "suggested")
        self.assertEqual([s for s, _ in observed], [200, 200])
        self.assertEqual(observed[0][1]["status"], "running")
        self.assertEqual(observed[0][1]["counts"]["running"], 1)
        self.assertEqual(observed[1][1]["revision"], 3)
        self.assertEqual(self.get(p)["title"], "处理中编辑")
        self.assertEqual(self.calls[0][0]["question"], PLAN["question"])
        self.assertEqual(self.calls[0][1]["abstractText"], record()["abstractText"])
        self.assertEqual(self.detail(t)["items"][0]["abstractText"], record()["abstractText"])

    def test_concurrent_create_and_claim_lease_recovery_late_write(self):
        p = self.new()
        barrier = Barrier(4)

        def create_once(_):
            barrier.wait(timeout=5)
            return request(self.server, "POST", "/api/workflows/screen",
                           {"projectId": p["id"], "requestId": "concurrent", "mode": "mock"})

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(create_once, range(4)))
        self.assertEqual(sorted(status for status, _ in results), [200, 200, 200, 201])
        self.assertEqual(len({t["taskId"] for _, t in results}), 1)
        t = results[0][1]
        entered, release = Event(), Event()

        def slow():
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return response(decision="排除")

        self.behavior = slow
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.process, t)
            try:
                self.assertTrue(entered.wait(3))
                self.process(t, status=409, code="ITEM_BUSY")
                self.assertEqual(len(self.calls), 1)
                with closing(self.server.store.connect()) as db, db:
                    lease = db.execute("SELECT lease_until FROM screening_task_items").fetchone()[0]
                    self.assertAlmostEqual(lease - time.time(), 120, delta=5)
                    db.execute("UPDATE screening_task_items SET lease_until=0")
                self.behavior = response
                recovered = self.process(t)
                self.assertEqual(recovered["status"], "suggested")
            finally:
                release.set()
            self.assertEqual(first.result(), recovered)
        item = self.detail(t)["items"][0]
        self.assertEqual(item["attemptCount"], 2)
        self.assertEqual(item["suggestion"]["decision"], "纳入")
        self.assertEqual(self.process(t), recovered)
        self.assertEqual(len(self.calls), 2)
        with closing(self.server.store.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM screening_suggestions").fetchone()[0], 1)

    def test_retry_partial_failure_and_redaction(self):
        t = self.create(self.new([record(), record("b")]))
        secret = "SYNTHETIC-PRIVATE-KEY"

        class ScreeningError(Exception):
            code = "LLM_RATE_LIMITED"

        def raising(exc):
            def fail():
                raise exc
            return fail

        self.behavior = raising(TimeoutError(secret))
        failed = self.process(t)
        self.assertEqual(failed["errorCode"], "LLM_TIMEOUT")
        self.assertEqual(self.detail(t)["status"], "running")
        self.behavior = response
        ok = self.process(t, 1)
        self.assertEqual(self.detail(t)["status"], "partial")
        self.behavior = raising(ScreeningError(secret))
        self.assertEqual(self.process(t)["errorCode"], "LLM_RATE_LIMITED")
        self.behavior = raising(RuntimeError(secret))
        final = self.process(t)
        self.assertEqual(final["errorCode"], "INTERNAL_ERROR")
        self.assertTrue(final["error"])
        self.assertNotIn(secret, str(final))
        self.process(t, status=409, code="MAX_ATTEMPTS_EXCEEDED")
        self.assertEqual(self.process(t, 1), ok)
        detail = self.detail(t)
        self.assertNotIn(secret, str(detail))
        self.assertEqual(detail["items"][0]["attemptCount"], 3)
        self.assertEqual(detail["items"][0]["maxAttempts"], 3)
        self.assertEqual(detail["counts"]["failed"], 1)
        self.assertEqual(len(self.calls), 4)

    def test_failed_task_retries_and_defensive_evidence_checks(self):
        cases = [
            (response(decision="不确定"), "INVALID_MODEL_OUTPUT"),
            (response(missingInfo="无"), "INVALID_MODEL_OUTPUT"),
            (response(reason="字" * 161), "INVALID_MODEL_OUTPUT"),
            (response(reason="\ud800"), "INVALID_MODEL_OUTPUT"),
            (response(quote="随机试验合成证据"), "INVALID_QUOTE"),
            (response(quote="虚构", decision="待定"), "INVALID_QUOTE"),
            (response(quote=""), "INVALID_QUOTE"),
            (response(quote="  ", decision="排除"), "INVALID_QUOTE"),
        ]
        for bad, code in cases:
            with self.subTest(code=code, quote=bad["quote"]):
                p = self.new()
                t = self.create(p)
                self.behavior = lambda: bad
                failure = self.process(t)
                self.assertEqual((failure["status"], failure["errorCode"]), ("failed", code))
                self.assertIsNone(failure["suggestionId"])
                self.assertEqual(self.detail(t)["status"], "failed")
                self.behavior = lambda: response(quote="", decision="待定", recordId="forged", reviewStatus="accepted")
                self.assertEqual(self.process(t)["status"], "suggested")
                detail = self.detail(t)
                self.assertEqual(detail["status"], "completed")
                suggestion = detail["items"][0]["suggestion"]
                self.assertEqual((suggestion["recordId"], suggestion["reviewStatus"]), ("a", "pending"))
                self.assertEqual(self.get(p), p)

    def test_empty_screen_snapshot_and_exhausted_crash(self):
        t = self.create(self.new())
        with closing(self.server.store.connect()) as db, db:
            db.execute("UPDATE screening_task_items SET abstract_snapshot='  '")
        self.process(t, status=422, code="EMPTY_ABSTRACT")
        with closing(self.server.store.connect()) as db, db:
            db.execute("""UPDATE screening_task_items SET abstract_snapshot='有摘要', status='running',
                          attempt_count=max_attempts, lease_until=0""")
        self.process(t, status=409, code="MAX_ATTEMPTS_EXCEEDED")
        detail = self.detail(t)
        self.assertEqual(detail["status"], "failed")
        self.assertEqual(detail["items"][0]["errorCode"], "LLM_TIMEOUT")
        self.assertFalse(self.calls)

    def test_review_actions_and_audit_storage(self):
        for action, fields, decision, status, revision in [
            ("accept", {}, "纳入", "accepted", 2),
            ("modify", {"decision": "排除"}, "排除", "modified", 2),
            ("modify", {"decision": "待定"}, "待定", "modified", 2),
            ("dismiss", {}, "待定", "dismissed", 1),
        ]:
            with self.subTest(action=action, decision=decision):
                p = self.new([record(), record("other")], runs=[{"id": "meta", "summary": {"estimate": "0.2"}}])
                t, url = self.suggested(p)
                self.assertEqual(self.get(p), p)
                result = self.api("POST", url, review_body(p, action, **fields))
                self.assertRegex(result["reviewId"], ID_PATTERN)
                self.assertEqual(result, dict(reviewId=result["reviewId"], reviewStatus=status,
                                              abstractDecision=decision, revision=revision))
                updated = self.get(p)
                if action == "dismiss":
                    self.assertEqual(updated, p)
                else:
                    expected = {**p, "updated": updated["updated"], "revision": revision,
                                "screening": [record(abstractDecision=decision), record("other")]}
                    self.assertEqual(updated, expected)
                with serve(self.directory, screener=self.screen) as reopened:
                    code, detail = request(reopened, "GET", "/api/tasks/" + t["taskId"])
                    self.assertEqual(code, 200)
                    self.assertEqual(request(reopened, "GET", "/api/projects/" + p["id"]), (200, updated))
                suggestion = detail["items"][0]["suggestion"]
                self.assertEqual(suggestion["reviewStatus"], status)
                self.assertEqual(suggestion["decision"], "纳入")
                audit = suggestion["review"]
                self.assertEqual(audit, dict(reviewId=result["reviewId"], action=action, reviewer="研究员甲",
                                             comment="已核对", previousDecision="待定", newDecision=decision,
                                             projectRevisionBefore=1, projectRevisionAfter=revision,
                                             createdAt=audit["createdAt"]))
                self.api("POST", url, review_body(p), status=409, code="ALREADY_REVIEWED")

    def test_review_validation_and_project_mismatch(self):
        p, other = self.new(), self.new()
        t, url = self.suggested(p)
        for body in [review_body(p, "modify"), review_body(p, "modify", decision="未知"),
                     review_body(p, decision="排除"), review_body(p, reviewer=" \t"),
                     review_body(p, comment=[]), review_body(p, revision=True), review_body(p, "unknown")]:
            self.api("POST", url, body, status=400, code="INVALID_REQUEST")
        self.api("POST", url, review_body(other), status=409, code="PROJECT_MISMATCH")
        self.assertEqual(self.get(other), other)
        self.assertEqual(self.get(p), p)
        edited = self.save({**p, "title": "项目重命名"})
        self.api("POST", url, review_body(p), status=409, code="REVISION_CONFLICT")
        self.assertIsNone(self.detail(t)["items"][0]["suggestion"]["review"])
        self.api("POST", url, review_body(edited))
        self.assertEqual(self.get(edited)["title"], edited["title"])

    def test_review_detects_deleted_changed_or_decided_inputs(self):
        for field, value, code in [
            ("id", "replacement", "RECORD_CHANGED"), ("deleted", "", "RECORD_CHANGED"),
            ("title", "更正", "INPUT_CHANGED"), ("abstractText", "更正", "INPUT_CHANGED"),
            ("question", "更正", "INPUT_CHANGED"), ("include", "更正", "INPUT_CHANGED"),
            ("exclude", "更正", "INPUT_CHANGED"), ("abstractDecision", "纳入", "ALREADY_DECIDED"),
            ("abstractDecision", "排除", "ALREADY_DECIDED"), ("fullDecision", "纳入", "ALREADY_DECIDED"),
            ("fullDecision", "排除", "ALREADY_DECIDED"),
        ]:
            with self.subTest(field=field, value=value):
                p = self.new()
                t, url = self.suggested(p)
                if field == "deleted":
                    p["screening"].clear()
                elif field in PLAN:
                    p["plan"][field] = value
                else:
                    p["screening"][0][field] = value
                edited = self.save(p)
                self.api("POST", url, review_body(edited), status=409, code=code)
                self.assertEqual(self.get(edited), edited)
                self.assertEqual(self.detail(t)["items"][0]["suggestion"]["reviewStatus"], "pending")

    def test_concurrent_reviews_exactly_one_commit(self):
        p = self.new()
        t, url = self.suggested(p)
        barrier = Barrier(3)

        def submit(action):
            body = review_body(p, action, reviewer=action)
            if action == "modify":
                body["decision"] = "排除"
            barrier.wait(timeout=5)
            return action, request(self.server, "POST", url, body)

        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(submit, ("accept", "modify", "dismiss")))
        self.assertEqual(sorted(status for _, (status, _) in results), [200, 409, 409])
        self.assertEqual([body["code"] for _, (status, body) in results if status == 409], ["ALREADY_REVIEWED"] * 2)
        winner, result = next((a, b) for a, (status, b) in results if status == 200)
        audit = self.detail(t)["items"][0]["suggestion"]["review"]
        self.assertEqual((audit["action"], audit["reviewer"], audit["reviewId"]), (winner, winner, result["reviewId"]))
        updated = self.get(p)
        self.assertEqual(updated["revision"], 1 if winner == "dismiss" else 2)
        self.assertEqual(updated["screening"][0]["abstractDecision"],
                         {"dismiss": "待定", "modify": "排除", "accept": "纳入"}[winner])
        with closing(self.server.store.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM screening_reviews").fetchone()[0], 1)

    def test_audit_failure_rolls_back_project_and_suggestion(self):
        p = self.new()
        t, url = self.suggested(p)
        with closing(self.server.store.connect()) as db:
            db.execute("""CREATE TRIGGER fail_review BEFORE INSERT ON screening_reviews
                          BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        self.api("POST", url, review_body(p), status=500, code="INTERNAL_ERROR")
        self.assertEqual(self.get(p), p)
        suggestion = self.detail(t)["items"][0]["suggestion"]
        self.assertEqual(suggestion["reviewStatus"], "pending")
        self.assertIsNone(suggestion["review"])

    def test_legacy_project_meta_and_static_routes(self):
        rows = [dict(id=str(i), analysis_id="synthetic", study_id="s" + str(i), study_label="模拟",
                     comparison="A/B", outcome="指标", timepoint="12周", measure="MD", yi=str(i),
                     sei="0.2", source="模拟表", verified="yes") for i in (1, 2)]
        p = self.new(meta=rows)
        self.assertEqual([entry["id"] for entry in self.api("GET", "/api/projects")], [p["id"]])
        data = {"projectId": p["id"], "revision": 1, "analysisId": "synthetic"}
        self.assertEqual(self.api("POST", "/api/meta/check", data), {"count": 2, "measure": "MD"})
        self.api("POST", "/api/meta/run", data, status=400, code="INVALID_REQUEST")
        self.api("POST", "/api/meta/check", {**data, "analysisId": "missing"}, status=422, code="VALIDATION_ERROR")
        self.save(p)
        self.api("PUT", "/api/projects/" + p["id"], p, status=409, code="REVISION_CONFLICT")
        self.api("POST", "/api/meta/run", data, status=409, code="REVISION_CONFLICT")
        self.api("GET", f"/api/results/{p['id']}/unknown/effect_summary.csv", status=404, code="NOT_FOUND")
        self.assertIn(b"<html", self.api("GET", "/").lower())


if __name__ == "__main__":
    unittest.main()
