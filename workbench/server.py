#!/usr/bin/env python3
"""Local research workbench and bridge to the existing metafor analysis."""

import argparse
from contextlib import closing
import csv
from datetime import datetime, timezone
import hmac
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread, Timer
import time
from urllib.parse import parse_qs, quote, urlsplit
import urllib.error
import urllib.request
from uuid import uuid4
import webbrowser


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from meta import COLUMNS, read_analysis, run_analysis
from workbench.services import documents as documents_svc
from workbench.services import knowledge as knowledge_svc
from workbench.services import llm
from workbench.services import paper_search, search_strategy
from workbench.services import comparison as comparison_svc
from workbench.services import extraction_schema as extraction_schema_svc
from workbench.services import research_gap as research_gap_svc
from workbench.services.extraction_store import ExtractionStore
from workbench.services.fulltext_jobs import FulltextOrchestrator
from workbench.services.fulltext_matcher import match_rows_to_zotero, plan_import_from_zotero
from workbench.services.fulltext_store import FulltextStore
from workbench.services.oa_downloader import OADownloader
from workbench.services.zotero_client import ZoteroLocalClient
from workbench.services.orchestrator import OrchestratorError, WorkflowOrchestrator, validate_loopback_url
from workbench.services.retrieval import RetrievalService
from workbench.services.search_store import SearchStore
from workbench.services.tasks import ApiError, ID, ITEM_ERRORS, REQUEST_ID, TaskService, require_id


RECORD_SECTIONS = ("evidence", "searches", "screening", "extractions", "bias", "meta")
ASSETS = {"/", "/index.html", "/style.css", "/app.js", "/schema.js"}
RESULT_FILES = (
    "effect_summary.csv", "forest_plot.pdf", "leave_one_out.csv", "plot_labels.csv",
    "session_info.txt", "analysis_input.csv",
)
PROJECT_ID = ID
TASK_PATH = re.compile(r"/api/tasks/([^/]+)")
TASK_CANCEL_PATH = re.compile(r"/api/tasks/([^/]+)/cancel")
TASK_RETRY_PATH = re.compile(r"/api/tasks/([^/]+)/retry-failed")
TASK_EXPORT_PATH = re.compile(r"/api/tasks/([^/]+)/export")
PROCESS_PATH = re.compile(r"/api/tasks/([^/]+)/items/([^/]+)/process")
REVIEW_PATH = re.compile(r"/api/suggestions/([^/]+)/review")
SEARCH_STRATEGY_PATH = re.compile(r"/api/search/strategies/([^/]+)")
SEARCH_RUN_PATH = re.compile(r"/api/search/runs/([^/]+)")
SEARCH_IMPORT_PATH = re.compile(r"/api/search/runs/([^/]+)/import")
PROJECT_DOCS_PATH = re.compile(r"/api/projects/([^/]+)/documents")
PROJECT_KNOWLEDGE_STATUS_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/status")
PROJECT_KNOWLEDGE_INDEX_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/index")
PROJECT_KNOWLEDGE_REBUILD_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/rebuild")
PROJECT_KNOWLEDGE_SEARCH_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/search")
PROJECT_KNOWLEDGE_ASK_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/ask")
PROJECT_KNOWLEDGE_QUERY_ANALYZE_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/query-analyze")
PROJECT_KNOWLEDGE_RAG_SESSION_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/rag-session")
PROJECT_KNOWLEDGE_EXPORT_PATH = re.compile(r"/api/projects/([^/]+)/knowledge/export")
DOC_PATH = re.compile(r"/api/documents/([^/]+)")
DOC_FILE_PATH = re.compile(r"/api/documents/([^/]+)/file")
DOC_PAGE_PATH = re.compile(r"/api/documents/([^/]+)/pages/([0-9]+)")
DOC_LINKS_PATH = re.compile(r"/api/documents/([^/]+)/links")
DOC_UNLINK_PATH = re.compile(r"/api/documents/([^/]+)/links/([^/]+)")
KNOWLEDGE_JOB_PATH = re.compile(r"/api/knowledge/jobs/([^/]+)")
KNOWLEDGE_JOB_ITEM_PATH = re.compile(r"/api/knowledge/jobs/([^/]+)/items/([^/]+)/process")
EXTRACTION_JOB_PATH = re.compile(r"/api/extraction/jobs/([^/]+)")
EXTRACTION_JOB_RETRY_PATH = re.compile(r"/api/extraction/jobs/([^/]+)/retry(?:-failed)?")
EXTRACTION_JOB_CANCEL_PATH = re.compile(r"/api/extraction/jobs/([^/]+)/cancel")
EXTRACTION_DOC_PROCESS_PATH = re.compile(r"/api/extraction/jobs/([^/]+)/documents/([^/]+)/process")
EXTRACTION_FIELD_REVIEW_PATH = re.compile(r"/api/extraction/fields/([^/]+)/review")
COMPARISON_DETAIL_PATH = re.compile(r"/api/comparison/([^/]+)")
COMPARISON_EXECUTE_PATH = re.compile(r"/api/comparison/([^/]+)/execute")
DEFAULT_INDEX_WEBHOOK_URL = "http://127.0.0.1:5678/webhook/researchflow-index"
DEFAULT_EXTRACTION_WEBHOOK_URL = "http://127.0.0.1:5678/webhook/researchflow-extraction"
DEFAULT_COMPARISON_WEBHOOK_URL = "http://127.0.0.1:5678/webhook/researchflow-comparison"
DEFAULT_FULLTEXT_WEBHOOK_URL = "http://127.0.0.1:5678/webhook/researchflow-fulltext-sync"
FULLTEXT_JOB_PATH = re.compile(r"/api/fulltext/jobs/([^/]+)")
FULLTEXT_JOB_RETRY_PATH = re.compile(r"/api/fulltext/jobs/([^/]+)/retry(?:-failed)?")
FULLTEXT_JOB_CANCEL_PATH = re.compile(r"/api/fulltext/jobs/([^/]+)/cancel")
FULLTEXT_JOB_FINALIZE_PATH = re.compile(r"/api/fulltext/jobs/([^/]+)/finalize")
FULLTEXT_JOB_ITEM_PROCESS_PATH = re.compile(r"/api/fulltext/jobs/([^/]+)/items/([^/]+)/process")
MAX_PDF_BYTES = 20 * 1024 * 1024
RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,105}")
MAX_BODY = 20 * 1024 * 1024
PROBE_INPUT = {
    "plan": {"question": "传感器精度", "include": "对照试验", "exclude": "综述"},
    "record": {"title": "Synthetic sensor test",
               "abstractText": "A controlled trial compared the accuracy of two sensors."},
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ProjectStore:
    def __init__(self, data_dir):
        self.path = data_dir / "projects.sqlite3"
        data_dir.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    updated TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    payload TEXT NOT NULL
                )
            """)

    def connect(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def index(self):
        with closing(self.connect()) as connection:
            projects = connection.execute(
                "SELECT id, title, updated FROM projects ORDER BY updated DESC, rowid DESC"
            )
            return [dict(project) for project in projects]

    def get(self, project_id):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise ApiError(404, "找不到该项目。")
        return {**json.loads(row["payload"]), **{key: row[key] for key in ("id", "title", "updated", "revision")}}

    def create(self, data):
        title, payload = project_fields(data)
        project_id = uuid4().hex
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "INSERT INTO projects VALUES (?, ?, ?, 1, ?)",
                (project_id, title, now(), json.dumps(payload, ensure_ascii=False)),
            )
        return self.get(project_id)

    def update(self, project_id, data):
        title, payload = project_fields(data)
        revision = data.get("revision")
        if type(revision) is not int:
            raise ApiError(400, "保存时需要当前项目版本。")
        with closing(self.connect()) as connection, connection:
            updated = connection.execute(
                "UPDATE projects SET title=?, updated=?, revision=revision+1, payload=? WHERE id=? AND revision=?",
                (title, now(), json.dumps(payload, ensure_ascii=False), project_id, revision),
            )
            if updated.rowcount == 0:
                raise ApiError(409, "另一窗口已更新项目。请复制当前更改，再刷新页面。")
        return self.get(project_id)

    def add_run(self, project_id, result):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT payload FROM projects WHERE id = ?", (project_id,)).fetchone()
            payload = json.loads(row["payload"])
            payload["runs"].insert(0, result)
            connection.execute(
                "UPDATE projects SET updated=?, revision=revision+1, payload=? WHERE id=?",
                (now(), json.dumps(payload, ensure_ascii=False), project_id),
            )


def project_fields(data):
    title = data.get("title", "")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
        raise ApiError(400, "项目名称须为 1–120 字。")
    plan = data.get("plan", {})
    if not isinstance(plan, dict) or not all(isinstance(value, str) for value in plan.values()):
        raise ApiError(400, "研究方案字段格式错误。")
    payload = {"plan": plan, "demo": data.get("demo") is True}
    for section in (*RECORD_SECTIONS, "runs"):
        rows = data.get(section, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ApiError(400, f"项目中的 {section} 记录格式错误。")
        if section != "runs":
            ids = [row.get("id") for row in rows]
            if not all(isinstance(value, str) and value for value in ids) or len(ids) != len(set(ids)):
                raise ApiError(400, f"{section} 需要唯一的记录 ID。")
            if any(not all(isinstance(value, str) for value in row.values()) for row in rows):
                raise ApiError(400, f"{section} 的字段须为文本。")
        payload[section] = rows
    return title.strip(), payload


def rscript():
    candidates = [HERE / ".runtime" / "bin" / "Rscript", Path("/Library/Frameworks/R.framework/Resources/bin/Rscript")]
    for path in candidates:
        if path.is_file():
            return str(path)
    return shutil.which("Rscript")


def runtime_status():
    executable = rscript()
    if executable:
        try:
            check = subprocess.run(
                [executable, "--vanilla", "-e", 'stopifnot(requireNamespace("metafor", quietly=TRUE)); cat(as.character(packageVersion("metafor")))'],
                capture_output=True, text=True, timeout=15,
            )
            if check.returncode == 0:
                return {"ready": True, "version": check.stdout.strip()}
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"ready": False, "message": "拟合需要本机 R 和 metafor。现在可以录入、校验和导出数据。"}


def prompt_versions(adapter, override=None):
    available = getattr(adapter, "available_prompt_versions", None)
    current = getattr(adapter, "current_prompt_version", None)
    versions = available() if available else ["screening_v1"]
    version = override
    if version is None:
        version = current() if current else "screening_v1"
    if version not in ("screening_v1", "screening_v2") or version not in versions:
        raise ApiError(400, "提示词版本无效。")
    return version, versions


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(self, port, data_dir, *, screener=None, is_live_configured_fn=None, model_name_fn=None,
                 prompt_version_fn=None, lease_seconds=120, max_attempts=3, orchestrator=None,
                 enable_scheduler=True, scheduler_poll_seconds=5.0):
        self._scheduler_stop = None
        self._scheduler_thread = None
        super().__init__(("127.0.0.1", port), Handler)
        try:
            data_dir = Path(data_dir)
            self.llm_last_test = None
            self._llm_lock = Lock()
            self.store = ProjectStore(data_dir)
            self.search_store = SearchStore(self.store.path)
            self.documents = documents_svc.DocumentStore(
                self.store.path, data_dir / "documents", max_bytes=MAX_PDF_BYTES,
            )
            self.retrieval = RetrievalService(self.store.path)
            self.extraction_store = ExtractionStore(self.store.path)
            self.fulltext_store = FulltextStore(self.store.path)
            self.zotero_client = ZoteroLocalClient(max_bytes=MAX_PDF_BYTES)
            self.oa_downloader = OADownloader(
                max_bytes=MAX_PDF_BYTES,
                unpaywall_email=os.environ.get("RESEARCH_UNPAYWALL_EMAIL") or None,
            )
            self.fulltext_jobs = FulltextOrchestrator(
                self.fulltext_store,
                self.documents,
                self.retrieval,
                zotero_client=self.zotero_client,
                oa_downloader=self.oa_downloader,
                project_loader=lambda pid: self.store.get(pid),
                project_saver=self._save_project_from_fulltext,
            )
            self.tasks = TaskService(
                self.store.connect, screener=screener, is_live_configured_fn=is_live_configured_fn,
                model_name_fn=model_name_fn, prompt_version_fn=prompt_version_fn,
                lease_seconds=lease_seconds, max_attempts=max_attempts,
            )
            self.orchestrator = orchestrator if orchestrator is not None else WorkflowOrchestrator()
            self.results = data_dir / "results"
            if enable_scheduler:
                # Startup normalization: clear stale locks, never catch up missed runs.
                self.fulltext_store.normalize_schedules_for_startup()
                self._scheduler_stop = Event()
                self._scheduler_poll = max(0.05, float(scheduler_poll_seconds))
                self._scheduler_thread = Thread(
                    target=self._scheduler_loop,
                    name="fulltext-scheduler",
                    daemon=True,
                )
                self._scheduler_thread.start()
        except Exception:
            self.server_close()
            raise

    def _scheduler_loop(self):
        while not self._scheduler_stop.wait(self._scheduler_poll):
            try:
                self.fulltext_jobs.run_due_schedules(
                    run_async=False, n8n_trigger=self._trigger_fulltext_webhook,
                )
            except Exception:  # noqa: BLE001 - keep the single scheduler alive
                pass

    def server_close(self):
        stop = getattr(self, "_scheduler_stop", None)
        if stop is not None:
            stop.set()
        thread = getattr(self, "_scheduler_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=10)
        self._scheduler_thread = None
        super().server_close()

    def workflow_status(self):
        return self.orchestrator.workflow_status(check_health=True)

    def preflight_screening(self, data):
        project_id = data.get("projectId")
        mode = data.get("mode")
        wf_status = self.orchestrator.workflow_status(check_health=True)
        return self.tasks.preflight(project_id, mode, wf_status)

    def _require_n8n_ready(self):
        wf_status = self.orchestrator.workflow_status(check_health=True)
        if not wf_status.get("n8nReachable") or not wf_status.get("webhookConfigured"):
            raise ApiError(503, wf_status.get("error") or "n8n 服务未就绪。", "N8N_UNAVAILABLE")
        return wf_status

    def _dispatch_webhook_async(self, task_id, project_id, mode):
        callback_base_url = f"http://127.0.0.1:{self.server_port}"

        def _worker():
            try:
                self.orchestrator.trigger_webhook(
                    task_id=task_id,
                    project_id=project_id,
                    mode=mode,
                    callback_base_url=callback_base_url,
                )
            except OrchestratorError as exc:
                self.tasks.mark_trigger_result(
                    task_id, ok=False, error_code=exc.code, error=exc.message,
                )
            except Exception:
                self.tasks.mark_trigger_result(
                    task_id, ok=False, error_code="N8N_UNAVAILABLE", error="触发 n8n Webhook 失败。",
                )
            else:
                self.tasks.mark_trigger_result(task_id, ok=True)

        thread = Thread(target=_worker, daemon=True)
        thread.start()
        return thread

    def start_screening(self, data):
        project_id = require_id(data.get("projectId"))
        mode = data.get("mode")
        if mode not in ("mock", "live"):
            raise ApiError(400, "mode 须为 mock 或 live。", "INVALID_REQUEST")
        if mode == "live" and data.get("confirmedDataScope") is not True:
            raise ApiError(
                400,
                "使用真实模型初筛前必须确认数据发送范围（confirmedDataScope: true）。",
                "INVALID_REQUEST",
            )
        request_id = data.get("requestId")
        if request_id is not None:
            if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
                raise ApiError(400, "请提供有效的 requestId。", "INVALID_REQUEST")
            existing = self.tasks.find_by_request(project_id, request_id, mode)
            if existing is not None:
                return 200, {**existing, "reused": True}
        else:
            recent = self.tasks.find_recent_active(project_id, mode, within_seconds=10)
            if recent is not None:
                return 200, {**recent, "reused": True}

        self._require_n8n_ready()
        rid = request_id or f"ui-{uuid4().hex[:24]}"
        status_code, task = self.tasks.create(
            {"projectId": project_id, "requestId": rid, "mode": mode},
            trigger_source="n8n_webhook",
            n8n_status="triggering",
        )
        if status_code == 200:
            existing = self.tasks.find_by_request(project_id, rid, mode) or task
            return 200, {**existing, "reused": True}
        if task["counts"]["screen"] == 0:
            return 200, {**task, "n8nStatus": "skipped", "reused": False}
        self._dispatch_webhook_async(task["taskId"], project_id, mode)
        return 202, {**task, "n8nStatus": "triggering", "reused": False}

    def retry_failed(self, task_id):
        info = self.tasks.assert_retryable_failed(task_id)
        self._require_n8n_ready()
        task = self.tasks.prepare_retry_failed(task_id)
        self._dispatch_webhook_async(info["taskId"], info["projectId"], info["mode"])
        return 202, {**task, "n8nStatus": "triggering"}

    def llm_status(self):
        try:
            adapter = import_module("workbench.services.screening")
            version, versions = prompt_versions(adapter)
        except ImportError:
            version, versions = "screening_v1", ["screening_v1"]
        except (ApiError, adapter.ScreeningError):
            version, versions = "screening_v1", ["screening_v1"]
        with self._llm_lock:
            last_test = self.llm_last_test
        result = {"promptVersion": version, "availablePromptVersions": versions, "lastTest": last_test}
        if llm.is_live_configured():
            config = llm.load_llm_config()
            return {**result, "configured": True, "mode": "live", "endpointHost": llm.safe_endpoint_host(),
                    "model": config["model"], "temperature": config["temperature"]}
        return {**result, "configured": False, "mode": "unconfigured", "endpointHost": None,
                "model": None, "temperature": None, "errorCode": "LLM_NOT_CONFIGURED",
                "error": ITEM_ERRORS["LLM_NOT_CONFIGURED"]}

    def test_llm(self, data):
        started = time.monotonic()
        latency = usage = code = None
        try:
            if set(data) - {"promptVersion"} or data.get("promptVersion", "screening_v1") not in (
                    "screening_v1", "screening_v2"):
                raise ApiError(400, "提示词版本无效。")
            adapter = import_module("workbench.services.screening")
            version, _ = prompt_versions(adapter, data.get("promptVersion"))
            # Validate the normal configuration before disabling retries for this one probe.
            llm.load_llm_config()
            prompt = HERE.parent / "prompts" / (version + ".txt")
            completion = llm.call_chat_completion_detailed(
                system_prompt=prompt.read_text(encoding="utf-8"),
                user_content=json.dumps(PROBE_INPUT, ensure_ascii=False), max_retries=0,
            )
            latency, usage = completion["latencyMs"], completion["usage"]
            raw = json.loads(completion["content"], object_pairs_hook=unique_fields)
            suggestion = adapter.validate_suggestion(raw, PROBE_INPUT["record"]["abstractText"])
        except (ValueError, TypeError, RecursionError):
            code = "INVALID_MODEL_OUTPUT"
        except TimeoutError:
            code = "LLM_TIMEOUT"
        except Exception as exc:
            # Never echo vendor responses, request data, or exception messages.
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or (code not in ITEM_ERRORS and code != "INVALID_REQUEST"):
                code = "LLM_UNAVAILABLE"
        if latency is None:
            latency = int((time.monotonic() - started) * 1000)
        error = "提示词版本或测试参数无效。" if code == "INVALID_REQUEST" else ITEM_ERRORS.get(code)
        snapshot = {"testedAt": now(), "status": "failed" if code else "ok", "latencyMs": latency,
                    "errorCode": code, "error": error, "usage": usage}
        with self._llm_lock:
            self.llm_last_test = snapshot
        result = {"ok": code is None, "latencyMs": latency, "lastTest": snapshot}
        if code:
            status = {"INVALID_REQUEST": 400, "INVALID_MODEL_OUTPUT": 422, "INVALID_QUOTE": 422}.get(code, 503)
            return status, {**result, "code": code, "error": error}
        return 200, {**result, "model": completion["model"], "promptVersion": version,
                     "usage": usage, "decision": suggestion["decision"]}

    def create_search_strategy(self, data):
        project_id = require_id(data.get("projectId"))
        project = self.store.get(project_id)
        question = data.get("question")
        if question is None or (isinstance(question, str) and not question.strip()):
            question = (project.get("plan") or {}).get("question", "")
        if not isinstance(question, str) or not question.strip():
            raise ApiError(400, "请填写研究问题，或先在研究方案中填写 question。")
        result = search_strategy.generate_strategy(
            question.strip(), plan=project.get("plan"), mode=data.get("mode", "mock"),
            confirmed_live=data.get("confirmedLive") is True,
        )
        return self.search_store.save_strategy(
            project_id, question=question.strip(), mode=result["mode"], model=result["model"],
            prompt_version=result["promptVersion"], strategy=result["strategy"],
            field_sources=result["fieldSources"],
        )

    def update_search_strategy(self, strategy_id, data):
        project_id = require_id(data.get("projectId"))
        strategy = data.get("strategy")
        if not isinstance(strategy, dict):
            raise ApiError(400, "请提供 strategy 对象。")
        confirmed = data.get("confirmed", False)
        if not isinstance(confirmed, bool):
            raise ApiError(400, "confirmed 须为布尔值。")
        return self.search_store.update_strategy(strategy_id, project_id, strategy, confirmed)

    def start_search_run(self, data):
        project_id = require_id(data.get("projectId"))
        project = self.store.get(project_id)
        raw_sources = data.get("sources", ["openalex", "crossref"])
        uses_online = (
            isinstance(raw_sources, list)
            and any(isinstance(item, str) and item.strip().lower() in {"openalex", "crossref"} for item in raw_sources)
        )
        strategy_id = data.get("strategyId")
        if strategy_id == "":
            strategy_id = None
        strategy = None
        if strategy_id is not None:
            strategy = self.search_store.get_strategy(require_id(strategy_id), project_id)
        query = data.get("query")
        query_zh = data.get("queryZh")
        if strategy is not None:
            confirmed_en = (strategy["strategy"].get("queryEn") or "").strip()
            confirmed_zh = (strategy["strategy"].get("queryZh") or "").strip()
            if uses_online:
                if not strategy.get("confirmed"):
                    raise ApiError(409, "检索策略尚未确认，请先保存并确认检索式后再发起联网检索。", "STRATEGY_NOT_CONFIRMED")
                if query is not None and isinstance(query, str) and query.strip() and query.strip() != confirmed_en:
                    raise ApiError(409, "当前英文检索式与已确认版本不一致，请重新确认后再检索。", "STRATEGY_QUERY_MISMATCH")
                if query_zh is not None and isinstance(query_zh, str) and query_zh.strip() and query_zh.strip() != confirmed_zh:
                    raise ApiError(409, "当前中文检索式与已确认版本不一致，请重新确认后再检索。", "STRATEGY_QUERY_MISMATCH")
            if query is None or (isinstance(query, str) and not query.strip()):
                query = confirmed_en
            if query_zh is None or (isinstance(query_zh, str) and not query_zh.strip()):
                query_zh = confirmed_zh
        result = paper_search.run_paper_search(
            query, query_zh=query_zh,
            sources=raw_sources,
            limit_per_source=data.get("limitPerSource", 10),
            year_from=data.get("yearFrom"), year_to=data.get("yearTo"),
            enrich=data.get("enrichMissingAbstracts") is True,
            ris_text=data.get("risText"),
            ris_batch_label=data.get("risBatchLabel", "Zotero-RIS"),
            batch_id=data.get("batchId"),
            existing_screening=project.get("screening", []),
        )
        run_id = self.search_store.save_run(
            project_id, strategy_id=strategy_id, batch_id=result["batchId"],
            query_en=(query or "").strip(), query_zh=(query_zh or "").strip(),
            status=result["status"], stats=result["stats"],
            sources=result["sources"], candidates=result["candidates"],
        )
        return {"runId": run_id, "projectId": project_id, **result}

    def import_search_run(self, run_id, data):
        return self.search_store.import_candidates(
            require_id(data.get("projectId")), run_id, data.get("revision"), data.get("candidateIds"),
        )

    def _trigger_index_webhook(self, job_id, project_id, document_ids):
        token = os.environ.get("RESEARCHFLOW_WEBHOOK_TOKEN", "")
        default_index_url = f"{self.orchestrator.base_url.rstrip('/')}/webhook/researchflow-index" if getattr(self.orchestrator, "base_url", None) else DEFAULT_INDEX_WEBHOOK_URL
        webhook_url = os.environ.get("RESEARCHFLOW_INDEX_WEBHOOK_URL", default_index_url)
        try:
            validate_loopback_url(webhook_url)
        except OrchestratorError as exc:
            raise ApiError(503, exc.message, "N8N_UNREACHABLE") from exc
        if not token:
            raise ApiError(503, "缺少 RESEARCHFLOW_WEBHOOK_TOKEN，无法触发 n8n 索引工作流。", "N8N_UNREACHABLE")
        payload = {
            "jobId": job_id,
            "projectId": project_id,
            "documentIds": document_ids,
            "workbenchUrl": f"http://127.0.0.1:{self.server_port}",
        }
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-ResearchFlow-Token": token},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=8) as resp:
                raw = resp.read(8192).decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw.strip().startswith("{") else {"raw": raw[:200]}
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (401, 403):
                raise ApiError(503, "n8n 索引 Webhook 鉴权失败，请检查令牌配置。", "N8N_UNREACHABLE")
            if code == 404:
                raise ApiError(503, "n8n 索引工作流尚未导入或未激活（workflows/03-index.json）。", "N8N_UNREACHABLE")
            raise ApiError(503, f"n8n 索引 Webhook 返回 HTTP {code}。", "N8N_UNREACHABLE")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            raise ApiError(503, "n8n 服务未启动或不可达，无法执行 n8n 索引工作流。", "N8N_UNREACHABLE") from exc

    def start_knowledge_index(self, project_id, data):
        require_id(project_id)
        self.store.get(project_id)
        action = data.get("action", "incremental")
        execution_mode = data.get("executionMode", "local")
        request_id = data.get("requestId")
        if action not in ("incremental", "rebuild"):
            raise ApiError(400, "action 仅支持 incremental 或 rebuild。", "INVALID_MODE")
        if execution_mode not in ("local", "n8n"):
            raise ApiError(400, "executionMode 仅支持 local 或 n8n。", "INVALID_MODE")
        if execution_mode == "local":
            result = self.retrieval.index_project(
                project_id, action=action, execution_mode="local", request_id=request_id,
            )
            return 200, {**result, "executionPath": "python_local"}
        # n8n mode: fail honestly if n8n is unreachable; never pretend local ran as n8n.
        job = self.retrieval.create_index_job(
            project_id, action=action, mode="n8n", request_id=request_id,
        )
        doc_ids = list(job.get("documentIds") or [])
        if not doc_ids:
            return 200, {**job, "executionPath": "n8n", "n8nStatus": "skipped"}
        try:
            http_code, _ = self._trigger_index_webhook(job["jobId"], project_id, doc_ids)
        except ApiError:
            raise
        return 202 if http_code in (200, 202) else 200, {**job, "executionPath": "n8n", "n8nStatus": "triggered"}

    # ---- P3: structured extraction & multi-paper comparison ----

    def _extraction_module(self):
        try:
            return import_module("workbench.services.extraction")
        except ImportError as exc:
            raise ApiError(
                503, "结构化提取服务尚未就绪（workbench/services/extraction.py）。",
                "EXTRACTION_UNAVAILABLE",
            ) from exc

    def _extraction_params(self, data):
        project_id = require_id(data.get("projectId"))
        self.store.get(project_id)
        raw_ids = data.get("documentIds")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApiError(400, "请先勾选至少一篇已索引的 PDF 论文。", "NO_DOCUMENTS")
        document_ids = []
        for document_id in raw_ids:
            require_id(document_id)
            if document_id not in document_ids:
                document_ids.append(document_id)
        template_id = data.get("template") or data.get("templateId") or extraction_schema_svc.DEFAULT_TEMPLATE_ID
        try:
            template = extraction_schema_svc.get_template(template_id)
        except ValueError as exc:
            raise ApiError(400, str(exc), "INVALID_TEMPLATE") from None
        mode = data.get("mode", "rule")
        if mode not in ("rule", "mock", "live"):
            raise ApiError(400, "mode 仅支持 rule、mock 或 live。", "INVALID_MODE")
        field_groups = data.get("fieldGroups")
        requested_fields = None
        if field_groups is not None:
            if not isinstance(field_groups, list) or any(not isinstance(g, str) for g in field_groups):
                raise ApiError(400, "fieldGroups 须为分组 key 数组。", "INVALID_FIELD_GROUPS")
            valid = {g["group"] for g in template["groups"]}
            unknown = [g for g in field_groups if g not in valid]
            if unknown:
                raise ApiError(400, f"未知的字段分组：{'、'.join(unknown)}", "INVALID_FIELD_GROUPS")
            if field_groups:
                keys = set(field_groups)
                requested_fields = [item["field"] for item in template["fields"] if item["group"] in keys]
        return project_id, document_ids, template_id, template, mode, field_groups or [], requested_fields

    def extraction_preflight(self, data):
        project_id, document_ids, template_id, template, mode, _, requested_fields = self._extraction_params(data)
        use_workflow = data.get("useWorkflow") is True
        module = self._extraction_module()
        infos = [self.documents.get_document(did, project_id) for did in document_ids]
        blockers = []
        ocr_count = 0
        for info in infos:
            if info.get("ocrRequired") or info.get("status") == "needs_ocr":
                ocr_count += 1
                blockers.append({"code": "NEEDS_OCR", "documentId": info["documentId"],
                                 "message": f"{info['filename']} 需要 OCR 后才能提取。"})
            elif not info.get("chunkCount"):
                blockers.append({"code": "DOCUMENT_NOT_INDEXED", "documentId": info["documentId"],
                                 "message": f"{info['filename']} 尚未完成解析/索引。"})
        model = module.RULE_MODEL_NAME if mode == "rule" else module.MOCK_MODEL_NAME if mode == "mock" else None
        if mode == "live":
            if llm.is_live_configured():
                model = llm.load_llm_config()["model"]
            else:
                blockers.append({"code": "LLM_NOT_CONFIGURED", "message": ITEM_ERRORS["LLM_NOT_CONFIGURED"]})
        if use_workflow:
            try:
                self._require_p3_workflow_ready("extraction")
            except ApiError as exc:
                blockers.append({"code": exc.code or "N8N_UNREACHABLE", "message": str(exc)})
        if mode == "live":
            will_send = ["按字段召回的论文正文证据片段", "字段名与模板定义", "页码与章节定位信息"]
            will_not_send = ["完整 PDF 二进制或全文", "作者/DOI 等元数据", "人工复核决定、修改值与备注", "API Key 与本地配置"]
        else:
            will_send = []
            will_not_send = ["全部数据仅在本机处理，不发起任何网络请求"]
        estimated = len(document_ids) if mode == "live" else 0
        groups = [{
            "key": g["group"], "label": g["label"],
            "fields": [item["field"] for item in template["fields"] if item["group"] == g["group"]],
        } for g in template["groups"]]
        field_count = len(requested_fields) if requested_fields is not None else template["fieldCount"]
        return {
            "canStart": not blockers, "blockers": blockers,
            "projectId": project_id, "template": template_id, "templateId": template_id,
            "mode": mode, "useWorkflow": use_workflow,
            "fieldGroups": groups, "fieldCount": field_count,
            "pendingDocuments": len(document_ids), "documentCount": len(document_ids),
            "estimatedApiCalls": estimated, "apiCalls": estimated,
            "needsOcrCount": ocr_count, "ocrCount": ocr_count,
            "model": model, "modelName": model,
            "promptVersion": module.PROMPT_VERSION,
            "dataScope": {"willSend": will_send, "willNotSend": will_not_send},
            "documents": [{
                "documentId": i["documentId"], "filename": i["filename"],
                "pageCount": i["pageCount"], "chunkCount": i["chunkCount"],
                "needsOcr": bool(i.get("ocrRequired")),
            } for i in infos],
        }

    def start_extraction(self, data):
        project_id, document_ids, template_id, _, mode, field_groups, requested_fields = self._extraction_params(data)
        use_workflow = data.get("useWorkflow") is True
        if mode == "live" and data.get("confirmedLive") is not True:
            raise ApiError(400, "使用真实模型提取前必须显式确认（confirmedLive: true）。", "LIVE_CONFIRMATION_REQUIRED")
        preflight = self.extraction_preflight(data)
        if preflight["blockers"]:
            detail = "；".join(b["message"] for b in preflight["blockers"])
            raise ApiError(409, f"预检存在阻塞项：{detail}", "PREFLIGHT_BLOCKED")
        request_id = data.get("requestId")
        if request_id is not None and (not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id)):
            raise ApiError(400, "请提供有效的 requestId。")
        module = self._extraction_module()
        job = self.extraction_store.create_job(
            project_id, mode=mode, template_id=template_id,
            model_name=preflight["modelName"] or "live", prompt_version=module.PROMPT_VERSION,
            document_ids=document_ids, request_id=request_id,
            field_groups=field_groups, requested_fields=requested_fields, use_workflow=use_workflow,
        )
        if job.get("reused"):
            return 200, job
        if use_workflow:
            self._dispatch_p3_webhook("extraction", job["jobId"], project_id, document_ids)
            return 202, {**job, "n8nStatus": "triggering"}
        Thread(target=self._run_extraction_job, args=(job["jobId"], project_id), daemon=True).start()
        return 202, job

    def _run_extraction_job(self, job_id, project_id):
        store = self.extraction_store
        try:
            job = store.get_job(job_id, project_id)
        except ApiError:
            return
        store.set_job_running(job_id)
        for document_id in job.get("documentIds") or []:
            try:
                doc = store.get_job_document(job_id, document_id, project_id)
                if doc["status"] != "pending":
                    continue
                self.process_extraction_document(job_id, document_id, {"projectId": project_id})
            except ApiError:
                continue
            except Exception:
                store.mark_doc_failed(job_id, project_id, document_id, "INTERNAL_ERROR", "文档提取失败。")

    def process_extraction_document(self, job_id, document_id, data):
        project_id = require_id(data.get("projectId"))
        store = self.extraction_store
        job = store.get_job(job_id, project_id)
        store.get_job_document(job_id, document_id, project_id)
        if store.job_cancel_requested(job_id):
            store.mark_doc_skipped_cancelled(job_id, document_id)
            return {"documentId": document_id, "status": "cancelled",
                    "verificationStatus": "pending", "warningsCount": 0}
        try:
            module = self._extraction_module()
            return self._process_extraction_document(job_id, project_id, document_id, job=job, module=module)
        except ApiError as exc:
            store.mark_doc_failed(job_id, project_id, document_id, exc.code or "EXTRACTION_FAILED", str(exc))
            raise
        except Exception:
            store.mark_doc_failed(job_id, project_id, document_id, "INTERNAL_ERROR", "文档提取失败。")
            raise ApiError(500, "文档提取失败。", "INTERNAL_ERROR")

    def _process_extraction_document(self, job_id, project_id, document_id, *, job, module):
        store = self.extraction_store
        info = self.documents.get_document(document_id, project_id)
        content_hash = info["sha256"]
        cached = store.find_cache(
            project_id, document_id, content_hash, job["templateId"],
            job["modelName"], job["promptVersion"],
        )
        if cached is not None:
            store.mark_cache_hit(job_id, project_id, document_id, cached)
            return {"documentId": document_id, "status": "pending_review",
                    "verificationStatus": "pending", "warningsCount": cached["warningsCount"],
                    "cacheHit": True}
        store.set_doc_running(job_id, document_id)
        result = module.extract_document(
            project_id, document_id,
            template_id=job["templateId"], requested_fields=job.get("requestedFields"),
            mode=job["mode"], confirmed_live=job["mode"] == "live",
            db_path=self.store.path,
        )
        saved = store.save_document_result(job_id, project_id, document_id, result, content_hash=content_hash)
        saved["cacheHit"] = False
        return saved

    def retry_extraction_job(self, job_id, data):
        project_id = require_id(data.get("projectId"))
        view = self.extraction_store.retry_failed(job_id, project_id)
        if view["useWorkflow"]:
            self._require_p3_workflow_ready("extraction")
            self._dispatch_p3_webhook("extraction", job_id, project_id, view["pendingDocumentIds"])
            return 202, {**view, "n8nStatus": "triggering"}
        Thread(target=self._run_extraction_job, args=(job_id, project_id), daemon=True).start()
        return 202, view

    # -- P3 n8n workflow plumbing (ID-only payloads, honest failures) --

    def _p3_webhook_url(self, kind):
        if kind == "extraction":
            env_key, default = "RESEARCHFLOW_EXTRACTION_WEBHOOK_URL", DEFAULT_EXTRACTION_WEBHOOK_URL
        else:
            env_key, default = "RESEARCHFLOW_COMPARISON_WEBHOOK_URL", DEFAULT_COMPARISON_WEBHOOK_URL
        base = getattr(self.orchestrator, "base_url", None) or getattr(self.orchestrator, "_base_url", None)
        if not base and callable(getattr(self.orchestrator, "_get_base_url", None)):
            base = self.orchestrator._get_base_url()
        fallback = f"{str(base).rstrip('/')}/webhook/researchflow-{kind}" if base else default
        url = os.environ.get(env_key) or fallback
        try:
            validate_loopback_url(url)
        except OrchestratorError as exc:
            raise ApiError(503, exc.message, "N8N_UNREACHABLE") from exc
        return url

    def _require_p3_workflow_ready(self, kind):
        if not os.environ.get("RESEARCHFLOW_WEBHOOK_TOKEN"):
            raise ApiError(503, "缺少 RESEARCHFLOW_WEBHOOK_TOKEN，无法触发 n8n 工作流。", "N8N_UNREACHABLE")
        self._p3_webhook_url(kind)
        wf_status = self.orchestrator.workflow_status(check_health=True)
        if not wf_status.get("n8nReachable"):
            raise ApiError(503, wf_status.get("error") or "n8n 服务未启动或不可达。", "N8N_UNREACHABLE")

    def _trigger_p3_webhook(self, kind, payload):
        token = os.environ.get("RESEARCHFLOW_WEBHOOK_TOKEN", "")
        if not token:
            raise ApiError(503, "缺少 RESEARCHFLOW_WEBHOOK_TOKEN，无法触发 n8n 工作流。", "N8N_UNREACHABLE")
        webhook_url = self._p3_webhook_url(kind)
        workflow_file = "workflows/05-paper-extraction.json" if kind == "extraction" else "workflows/06-paper-comparison.json"
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-ResearchFlow-Token": token},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=8) as resp:
                raw = resp.read(8192).decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw.strip().startswith("{") else {"raw": raw[:200]}
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (401, 403):
                raise ApiError(503, "n8n Webhook 鉴权失败，请检查令牌配置。", "N8N_UNREACHABLE")
            if code == 404:
                raise ApiError(503, f"n8n 工作流尚未导入或未激活（{workflow_file}）。", "N8N_UNREACHABLE")
            raise ApiError(503, f"n8n Webhook 返回 HTTP {code}。", "N8N_UNREACHABLE")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            raise ApiError(503, "n8n 服务未启动或不可达，无法执行 n8n 工作流。", "N8N_UNREACHABLE") from exc

    def _fail_p3_entity(self, kind, entity_id, project_id, code, message):
        if kind == "extraction":
            self.extraction_store.fail_job_workflow(entity_id, project_id, code, message)
        else:
            self.extraction_store.fail_comparison_run(entity_id, project_id, code, message)

    def _dispatch_p3_webhook(self, kind, entity_id, project_id, document_ids):
        def _worker():
            payload = {
                "projectId": project_id,
                "documentIds": document_ids,
                "workbenchUrl": f"http://127.0.0.1:{self.server_port}",
            }
            payload["jobId" if kind == "extraction" else "comparisonId"] = entity_id
            try:
                self._trigger_p3_webhook(kind, payload)
            except ApiError as exc:
                self._fail_p3_entity(kind, entity_id, project_id, exc.code or "N8N_UNREACHABLE", str(exc))
            except Exception:
                self._fail_p3_entity(kind, entity_id, project_id, "N8N_UNREACHABLE", "触发 n8n Webhook 失败。")

        thread = Thread(target=_worker, daemon=True)
        thread.start()
        return thread

    # -- P3 comparison --

    def _records_from_results(self, results):
        by_doc = {}
        for field in results.get("fields") or []:
            record = by_doc.setdefault(field["documentId"], {
                "documentId": field["documentId"], "reportId": field.get("reportId") or "",
                "title": field.get("paperTitle") or field.get("filename") or "",
                "fields": [], "experiments": [],
            })
            rec = {
                "field": field["fieldKey"], "label": field["fieldLabel"],
                "group": field["groupKey"], "valueType": field.get("valueType"),
                "isMetric": field.get("isMetric"),
                "experimentId": field.get("experimentLabel") or "",
                "status": field["extractionStatus"],
                "value": field.get("value"), "rawValue": field.get("rawValue"),
                "numericValue": field.get("numericValue"), "unit": field.get("unit"),
                "normalizedValue": field.get("normalizedValue"),
                "normalizedUnit": field.get("normalizedUnit"),
                "evidenceId": field.get("evidenceKey"),
                "quote": field.get("quote") or "", "pageNumber": field.get("pageNumber"),
                "verificationStatus": field["reviewStatus"],
                "confidence": field.get("confidence"),
                "context": field.get("condition") or "",
            }
            for key in ("range", "values", "candidates"):
                if key in field:
                    rec[key] = field[key]
            record["fields"].append(rec)
        for exp in results.get("experiments") or []:
            record = by_doc.setdefault(exp["documentId"], {
                "documentId": exp["documentId"], "reportId": "", "title": "",
                "fields": [], "experiments": [],
            })
            record["experiments"].append({
                "experimentId": exp["experimentLabel"], "label": exp["label"],
                "experimentType": exp["experimentType"], "conditions": exp["conditions"],
                "evidenceIds": exp["evidenceKeys"], "fieldCount": exp["fieldCount"],
            })
        info = {d["documentId"]: d for d in results.get("documents") or []}
        for document_id, record in by_doc.items():
            meta = info.get(document_id) or {}
            if not record["title"]:
                record["title"] = meta.get("paperTitle") or meta.get("filename") or ""
            if not record["reportId"]:
                record["reportId"] = meta.get("reportId") or ""
            for rec in record["fields"]:
                if rec["field"] in ("year", "publicationYear") and rec.get("value") not in (None, ""):
                    record["year"] = rec["value"]
                    break
        ordered = [by_doc[d["documentId"]] for d in results.get("documents") or []
                   if d["documentId"] in by_doc]
        return ordered or list(by_doc.values())

    def _compute_comparison(self, project_id, document_ids):
        project = self.store.get(project_id)
        for document_id in document_ids:
            self.documents.get_document(document_id, project_id)
        results = self.extraction_store.list_results(project_id, document_ids=document_ids)
        records = self._records_from_results(results)
        if not records:
            raise ApiError(409, "所选文档尚无结构化提取结果，请先完成提取。", "NO_EXTRACTION_DATA")
        result = comparison_svc.run_comparison(records, title=project.get("title", ""))
        if not result.get("researchGaps"):
            result["researchGaps"] = research_gap_svc.analyze_research_gaps(records, result.get("matrices"))
        return result

    def start_comparison(self, data):
        project_id = require_id(data.get("projectId"))
        project = self.store.get(project_id)
        raw_ids = data.get("documentIds")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApiError(400, "请先勾选至少一篇已完成提取的 PDF 论文。", "NO_DOCUMENTS")
        document_ids = []
        for document_id in raw_ids:
            require_id(document_id)
            if document_id not in document_ids:
                document_ids.append(document_id)
        request_id = data.get("requestId")
        if request_id is not None and (not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id)):
            raise ApiError(400, "请提供有效的 requestId。")
        use_workflow = data.get("useWorkflow") is True
        if use_workflow:
            self._require_p3_workflow_ready("comparison")
        run = self.extraction_store.create_comparison_run(
            project_id, document_ids=document_ids, request_id=request_id,
            use_workflow=use_workflow, title=project.get("title", ""),
        )
        if run.get("reused"):
            return 200, run
        if use_workflow:
            self._dispatch_p3_webhook("comparison", run["runId"], project_id, document_ids)
            return 202, {**run, "n8nStatus": "triggering"}
        Thread(target=self._run_comparison_local, args=(run["runId"], project_id, document_ids), daemon=True).start()
        return 202, run

    def _run_comparison_local(self, run_id, project_id, document_ids):
        self.extraction_store.set_comparison_running(run_id)
        try:
            result = self._compute_comparison(project_id, document_ids)
        except ApiError as exc:
            self.extraction_store.fail_comparison_run(run_id, project_id, exc.code or "COMPARISON_FAILED", str(exc))
            return
        except Exception:
            self.extraction_store.fail_comparison_run(run_id, project_id, "INTERNAL_ERROR", "对比分析执行失败。")
            return
        self.extraction_store.set_comparison_result(run_id, project_id, result)

    def execute_comparison(self, run_id, data):
        project_id = require_id(data.get("projectId"))
        run = self.extraction_store.get_comparison_run(run_id, project_id)
        document_ids = data.get("documentIds")
        if document_ids is None:
            document_ids = run["documentIds"]
        if not isinstance(document_ids, list) or not document_ids:
            raise ApiError(400, "documentIds 不能为空。", "NO_DOCUMENTS")
        for document_id in document_ids:
            require_id(document_id)
        self.extraction_store.set_comparison_running(run_id)
        try:
            result = self._compute_comparison(project_id, document_ids)
        except ApiError as exc:
            self.extraction_store.fail_comparison_run(run_id, project_id, exc.code or "COMPARISON_EXECUTE_FAILED", str(exc))
            raise
        except Exception:
            self.extraction_store.fail_comparison_run(run_id, project_id, "INTERNAL_ERROR", "对比分析执行失败。")
            raise ApiError(500, "对比分析执行失败。", "INTERNAL_ERROR")
        self.extraction_store.set_comparison_result(run_id, project_id, result)
        gaps = result.get("researchGaps") or {}
        matrices = result.get("matrices") or {}
        return {
            "ok": True, "status": "completed", "runId": run_id, "comparisonId": run_id,
            "projectId": project_id,
            "comparabilityCounts": result.get("comparabilityCounts") or {},
            "rankingAllowed": bool(result.get("rankingAllowed")),
            "matrixCounts": {name: (matrices.get(name) or {}).get("rowCount", 0)
                             for name in ("methods", "performance", "deployment", "evidence")},
            "gapCounts": gaps.get("summary") or {},
            "warningsCount": len(result.get("notes") or []),
        }

    @staticmethod
    def _flatten_comparison(payload, doc_info):
        matrices = payload.get("matrices") or {}
        metrics = []
        cells = []
        seen_metrics = set()

        def add_metric(descriptor):
            if descriptor["metricKey"] not in seen_metrics:
                seen_metrics.add(descriptor["metricKey"])
                metrics.append(descriptor)

        def cell_evidence(cell):
            evidence = (cell or {}).get("evidence") or []
            first = evidence[0] if evidence else {}
            return first.get("pageNumber"), first.get("quote") or ""

        def paper_meta(row):
            info = doc_info.get(row.get("documentId"), {})
            return {
                "paperTitle": info.get("paperTitle") or row.get("title") or "",
                "filename": info.get("filename") or "",
                "reportId": row.get("reportId") or info.get("reportId") or "",
            }

        for name in ("methods", "deployment", "evidence"):
            matrix = matrices.get(name) or {}
            column_defs = [c for c in matrix.get("columnDefs") or []
                           if c["key"] not in ("paper", "year", "source")]
            for col in column_defs:
                add_metric({"metricKey": f"{name}:{col['key']}", "metricLabel": col["label"],
                            "tab": name, "rawUnit": "", "normalizedUnit": ""})
            for row in matrix.get("rows") or []:
                meta = paper_meta(row)
                for col in column_defs:
                    cell = (row.get("cells") or {}).get(col["key"]) or {}
                    page, quote = cell_evidence(cell)
                    cells.append({
                        "documentId": row.get("documentId"),
                        "metricKey": f"{name}:{col['key']}", "metricLabel": col["label"],
                        "tab": name, "rawValue": cell.get("value"), "rawUnit": "",
                        "status": cell.get("status") or "not_reported",
                        "pageNumber": page, "quote": quote, **meta,
                    })

        perf = matrices.get("performance") or {}
        rank_order = {"comparable": 0, "partially_comparable": 1,
                      "insufficient_information": 2, "not_comparable": 3}
        global_ranking = bool(payload.get("rankingAllowed"))
        perf_metrics = {}
        best_cells = {}
        for row in perf.get("rows") or []:
            parsed = row.get("parsedResult") or {}
            row_cells = row.get("cells") or {}
            metric_cell = row_cells.get("metric") or {}
            metric_name = (parsed.get("metric") or metric_cell.get("value")
                           or parsed.get("metricFamily") or row.get("metricFamily") or "result")
            family = parsed.get("metricFamily") or row.get("metricFamily") or ""
            metric_key = f"performance:{family or metric_name}"
            status = row.get("comparabilityStatus") or "insufficient_information"
            reason = row.get("comparabilityReason") or ""
            raw_cell = row_cells.get("rawResult") or {}
            page, quote = cell_evidence(raw_cell)
            raw_value = raw_cell.get("value")
            if raw_value in (None, ""):
                raw_value = parsed.get("value")
            entry = {
                "documentId": row.get("documentId"), "metricKey": metric_key,
                "metricLabel": str(metric_name), "tab": "performance",
                "rawValue": raw_value, "rawUnit": parsed.get("unit") or "",
                "normalizedValue": row.get("normalizedValue"),
                "normalizedUnit": row.get("normalizedUnit") or "",
                "status": (row.get("fieldStatus") or {}).get("rawResult") or raw_cell.get("status") or "not_reported",
                "comparability": status, "comparabilityReason": reason,
                "rankingAllowed": global_ranking and status == "comparable",
                "pageNumber": page, "quote": quote,
                "experimentId": row.get("experimentId") or "",
                "experimentName": row.get("experimentName") or "",
                "conditions": (row_cells.get("conditions") or {}).get("value"),
                **paper_meta(row),
            }
            cell_key = (entry["documentId"], metric_key)
            existing = best_cells.get(cell_key)
            if existing is None or (existing["status"] != "reported" and entry["status"] == "reported"):
                best_cells[cell_key] = entry
            worst = rank_order.get(status, 2)
            agg = perf_metrics.get(metric_key)
            if agg is None:
                perf_metrics[metric_key] = {
                    "metricKey": metric_key, "metricLabel": str(metric_name), "tab": "performance",
                    "rawUnit": entry["rawUnit"], "normalizedUnit": entry["normalizedUnit"],
                    "comparability": status, "comparabilityReason": reason,
                    "rankingAllowed": entry["rankingAllowed"], "_worst": worst,
                }
            else:
                if worst > agg["_worst"]:
                    agg.update(comparability=status, comparabilityReason=reason, _worst=worst)
                agg["rankingAllowed"] = agg["rankingAllowed"] and entry["rankingAllowed"]
                if not agg["rawUnit"] and entry["rawUnit"]:
                    agg["rawUnit"] = entry["rawUnit"]
                if not agg["normalizedUnit"] and entry["normalizedUnit"]:
                    agg["normalizedUnit"] = entry["normalizedUnit"]
        for agg in perf_metrics.values():
            agg.pop("_worst", None)
            add_metric(agg)
        cells.extend(best_cells.values())
        return metrics, cells

    def comparison_detail(self, run_id, project_id):
        run = self.extraction_store.get_comparison_run(run_id, project_id)
        payload = run.get("payload") or {}
        results = (self.extraction_store.list_results(project_id, document_ids=run["documentIds"])
                   if run["documentIds"] else {"summary": {}, "documents": []})
        doc_info = {d["documentId"]: d for d in results.get("documents") or []}
        metrics, cells = self._flatten_comparison(payload, doc_info)
        papers = []
        summary_by_id = {d.get("documentId"): d for d in payload.get("documents") or []}
        for document_id in run["documentIds"]:
            info = doc_info.get(document_id) or {}
            summary = summary_by_id.get(document_id) or {}
            papers.append({
                "documentId": document_id,
                "paperTitle": info.get("paperTitle") or summary.get("title") or "",
                "title": info.get("title") or summary.get("title") or "",
                "filename": info.get("filename") or "",
                "reportId": info.get("reportId") or summary.get("reportId") or "",
                "year": summary.get("year"),
            })
        gaps = payload.get("researchGaps") or {}
        raw_dists = payload.get("distributions") or {}
        distributions = {}
        for key in ("year", "years", "researchMethod", "method", "methods",
                    "sensorType", "sensorTypes", "validation", "validationMethods"):
            entry = raw_dists.get(key)
            if isinstance(entry, dict):
                counts = entry.get("counts") or {}
                distributions[key] = [{"name": name, "count": count, "value": count}
                                      for name, count in counts.items()]
        for key in ("fieldCompleteness", "fieldCompletenessHeatmap"):
            if isinstance(raw_dists.get(key), dict):
                distributions[key] = raw_dists[key]
        counts = payload.get("comparabilityCounts") or {}
        ranking_allowed = bool(payload.get("rankingAllowed"))
        return {
            "runId": run["runId"], "comparisonId": run["runId"], "id": run["runId"],
            "projectId": project_id, "status": run["status"],
            "createdAt": run["createdAt"], "completedAt": run["completedAt"],
            "updatedAt": run["updatedAt"], "useWorkflow": run["useWorkflow"],
            "documentIds": run["documentIds"],
            "documentCount": payload.get("documentCount", len(run["documentIds"])),
            "title": payload.get("title") or run["title"],
            "generatedAt": payload.get("generatedAt"),
            "errorCode": run["errorCode"], "errorMessage": run["errorMessage"],
            "rankingAllowed": ranking_allowed,
            "rankingWarning": payload.get("rankingWarning"),
            "comparabilityCounts": counts,
            "comparabilitySummary": {
                "counts": counts, "rankingAllowed": ranking_allowed,
                "rankingWarning": payload.get("rankingWarning"),
                "engine": payload.get("comparabilityEngine") or {},
            },
            "matrices": payload.get("matrices") or {},
            "metrics": metrics, "metricDefinitions": metrics,
            "results": cells, "cells": cells,
            "papers": papers, "documents": papers,
            "distributions": distributions, "distributionSummary": raw_dists,
            "domainAnswers": payload.get("domainAnswers") or {},
            "researchGaps": gaps,
            "limitations": gaps.get("authorLimitations") or gaps.get("limitations") or [],
            "observations": gaps.get("evidenceObservations") or gaps.get("observations") or [],
            "hypotheses": gaps.get("aiHypotheses") or gaps.get("hypotheses") or [],
            "gapSummary": gaps.get("summary") or {},
            "reviewStatusSummary": results.get("summary") or {},
            "notes": payload.get("notes") or [],
            "warningsCount": run.get("warningsCount", 0),
        }

    # -- P3 manual import & export --

    @staticmethod
    def _manual_row_from_field(field):
        def s(value):
            return "" if value is None else str(value)

        conditions = field.get("conditions") or {}
        condition_text = field.get("condition") or (
            "；".join(f"{k}: {v}" for k, v in conditions.items())
            if isinstance(conditions, dict) else s(conditions))
        raw = s(field.get("rawValue"))
        unit = s(field.get("rawUnit") or field.get("unit"))
        quote = s(field.get("quote"))
        page = field.get("pageNumber")
        source = (f"第{page}页 {quote}" if page not in (None, "") else quote)[:500]
        numeric = field.get("normalizedValue")
        if numeric is None:
            numeric = field.get("numericValue")
        return {
            "id": uuid4().hex,
            "studyId": s(field.get("reportId") or field.get("paperTitle")),
            "reportId": s(field.get("reportId")),
            "comparison": s(field.get("experimentLabel")),
            "outcome": s(field.get("fieldLabel") or field.get("fieldKey")),
            "timepoint": s(condition_text),
            "source": s(source),
            "raw": (raw + (" " + unit if unit else "")).strip(),
            "measure": "",
            "yi": s(numeric),
            "sei": "",
            "verified": "待复核",
            "reviewer": "",
            "notes": "自动提取导入，待人工复核。" + (f"原文：{quote}" if quote else ""),
            "sourceFieldId": s(field.get("fieldId")),
        }

    def import_extraction_to_manual(self, data):
        project_id = require_id(data.get("projectId"))
        field_ids = data.get("fieldIds")
        if not isinstance(field_ids, list) or not field_ids:
            raise ApiError(400, "请先勾选要导入的字段。", "NO_FIELDS")
        views = self.extraction_store.get_fields_by_ids(project_id, field_ids)
        job_id = data.get("jobId")
        if job_id:
            self.extraction_store.get_job(require_id(job_id), project_id)
        for attempt in range(5):
            project = self.store.get(project_id)
            rows = list(project.get("extractions") or [])
            imported_sources = {row.get("sourceFieldId") for row in rows}
            new_rows = []
            skipped = 0
            for field in views:
                if field["fieldId"] in imported_sources:
                    skipped += 1
                    continue
                new_rows.append(self._manual_row_from_field(field))
            if not new_rows:
                return {"imported": 0, "added": 0, "count": 0, "skipped": skipped,
                        "duplicates": skipped, "revision": project["revision"]}
            try:
                updated = self.store.update(project_id, {
                    **project, "extractions": rows + new_rows, "revision": project["revision"],
                })
            except ApiError as exc:
                if exc.status == 409 and attempt < 4:
                    continue
                raise
            return {"imported": len(new_rows), "added": len(new_rows), "count": len(new_rows),
                    "skipped": skipped, "duplicates": skipped,
                    "revision": updated["revision"], "verifiedDefault": "待复核"}
        raise ApiError(409, "另一窗口已更新项目。请稍后重试。")

    def extraction_export(self, data):
        project_id = require_id(data.get("projectId"))
        project = self.store.get(project_id)
        scope = data.get("scope", "extraction")
        fmt = data.get("format", "xlsx")
        if scope not in ("extraction", "comparison"):
            raise ApiError(400, "scope 仅支持 extraction 或 comparison。", "INVALID_EXPORT_SCOPE")
        if fmt not in ("xlsx", "csv", "markdown"):
            raise ApiError(400, "format 仅支持 xlsx、csv 或 markdown。", "INVALID_EXPORT_FORMAT")
        try:
            from workbench.services import export_utils
        except ImportError as exc:
            raise ApiError(503, "导出组件不可用（需要 openpyxl）。", "EXPORT_UNAVAILABLE") from exc
        xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        meta = {"title": project.get("title", ""), "project": project.get("title", ""),
                "generatedAt": now()}
        if scope == "extraction":
            results = self.extraction_store.list_results(project_id, job_id=data.get("jobId") or None)
            field_ids = data.get("fieldIds")
            if field_ids:
                selected = self.extraction_store.get_fields_by_ids(project_id, field_ids)
                allowed = {f["fieldId"] for f in selected}
                results = {**results, "fields": [f for f in results["fields"] if f["fieldId"] in allowed]}
            records = self._records_from_results(results)
            if not records:
                raise ApiError(409, "暂无可导出的提取结果。", "NO_EXTRACTION_DATA")
            if fmt == "xlsx":
                return xlsx_mime, "researchflow-extraction.xlsx", export_utils.export_extraction_xlsx(records, meta)
            if fmt == "csv":
                return ("text/csv; charset=utf-8", "researchflow-extraction.csv",
                        export_utils.export_extraction_csv(records).encode("utf-8"))
            return ("text/markdown; charset=utf-8", "researchflow-extraction.md",
                    export_utils.export_extraction_markdown(records, meta).encode("utf-8"))
        run_id = require_id(data.get("comparisonId") or data.get("runId"))
        run = self.extraction_store.get_comparison_run(run_id, project_id)
        payload = run.get("payload")
        if not payload:
            raise ApiError(409, "该对比尚未生成结果，无法导出。", "COMPARISON_NOT_READY")
        tab = data.get("tab") or "performance"
        if fmt == "xlsx":
            return xlsx_mime, "researchflow-comparison.xlsx", export_utils.export_comparison_xlsx(payload)
        if fmt == "csv":
            try:
                text = export_utils.export_comparison_csv(payload, matrix_name=tab)
            except ValueError as exc:
                raise ApiError(400, str(exc), "INVALID_EXPORT_TAB") from None
            return "text/csv; charset=utf-8", f"researchflow-comparison-{tab}.csv", text.encode("utf-8")
        return ("text/markdown; charset=utf-8", "researchflow-comparison.md",
                export_utils.export_comparison_markdown(payload).encode("utf-8"))

    # --- P4: Zotero local API v3, fulltext matching, OA download & sync ---

    def _save_project_from_fulltext(self, project_id, updated_project):
        current = self.store.get(project_id)
        payload = {**current, **(updated_project or {})}
        payload["revision"] = current["revision"]
        return self.store.update(project_id, payload)

    def _fulltext_webhook_url(self):
        explicit = os.environ.get("RESEARCHFLOW_FULLTEXT_WEBHOOK_URL")
        if explicit:
            return explicit
        base = getattr(self.orchestrator, "base_url", "") or ""
        if base:
            return base.rstrip("/") + "/webhook/researchflow-fulltext-sync"
        return DEFAULT_FULLTEXT_WEBHOOK_URL

    def _trigger_fulltext_webhook(self, payload):
        webhook_url = self._fulltext_webhook_url()
        validate_loopback_url(webhook_url)
        token = os.environ.get("RESEARCHFLOW_WEBHOOK_TOKEN", "")
        if not token:
            raise ApiError(503, "缺少 RESEARCHFLOW_WEBHOOK_TOKEN，无法触发 n8n 全文同步工作流。", "N8N_UNREACHABLE")
        safe_payload = {
            "jobId": payload["jobId"],
            "projectId": payload["projectId"],
            "triggerType": payload.get("triggerType") or "manual",
        }
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(safe_payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-ResearchFlow-Token": token},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=30) as resp:
                return {"status": "triggered", "httpStatus": resp.status}
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", 502)
            exc.close()
            # Workflow 07 also returns 502 for a finalized batch with no
            # successful downloads. Only trust the local callback records.
            if code == 502:
                job = self.fulltext_store.get_job(
                    payload["jobId"], payload["projectId"], include_items=False,
                )
                if (job["mode"] == "n8n" and job["status"] == "failed"
                        and job["processedItems"] == job["totalItems"] > 0
                        and not job["pendingItems"]
                        and job["indexStatus"] in ("skipped", "completed", "failed")):
                    return {"status": "finalized", "httpStatus": code}
            if code == 404:
                raise ApiError(503, "n8n 工作流尚未导入或未激活（workflows/07-fulltext-sync.json）。", "N8N_UNREACHABLE") from None
            raise ApiError(503, f"n8n 全文同步 Webhook 返回 HTTP {code}。", "N8N_UNREACHABLE") from None
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            raise ApiError(503, "n8n 服务未启动或不可达，无法执行 n8n 全文同步工作流。", "N8N_UNREACHABLE") from exc

    def p4_zotero_status(self, project_id=None):
        binding = None
        bound_server_id = None
        project = None
        if project_id:
            project = self.store.get(require_id(project_id))
            binding = self.fulltext_store.get_binding(project_id)
            bound_server_id = (binding or {}).get("serverId")
        status = self.zotero_client.check_status(project_server_id=bound_server_id)
        if status.get("serverChanged") and project_id and status.get("serverId"):
            self.fulltext_store.invalidate_for_server_change(project_id, status["serverId"])
        if binding is not None:
            auto_index = bool(binding.get("autoIndex", True))
        elif project is not None:
            settings = project.get("settings") or {}
            auto_index = bool(settings.get("autoIndex", project.get("autoIndex", False)))
        else:
            auto_index = False
        auth = self.zotero_client.get_write_key_state(status.get("serverId"))
        return {
            **status,
            "serviceOnline": bool(status.get("online", status.get("serviceOnline"))),
            "readAllowed": bool(status.get("readAllowed", status.get("ok"))),
            "writeAuthorized": auth["authorized"],
            "writeAuth": ("persistent" if auth["remember"] else "once") if auth["authorized"] else "none",
            "autoIndex": auto_index,
            "binding": binding,
        }

    def p4_zotero_bind(self, data):
        project_id = require_id(data.get("projectId"))
        self.store.get(project_id)
        collection_key = str(data.get("collectionKey") or "").strip()
        if not collection_key:
            raise ApiError(400, "请选择要绑定的 Zotero 收藏夹。", "INVALID_REQUEST")
        status = self.zotero_client.check_status()
        if not (status.get("online", status.get("serviceOnline")) and status.get("readAllowed", status.get("ok"))):
            raise ApiError(503, status.get("error") or "Zotero 本地 API 不可用。", status.get("errorCode") or "ZOTERO_OFFLINE")
        server_id = status.get("serverId") or data.get("serverId") or ""
        if data.get("serverId") and server_id and data["serverId"] != server_id:
            raise ApiError(409, "Zotero 实例已发生变化，请刷新状态后重新绑定。", "ZOTERO_SERVER_CHANGED")
        binding = self.fulltext_store.save_binding(project_id, {
            "serverId": server_id,
            "libraryType": data.get("libraryType") or "user",
            "libraryId": str(data.get("libraryId") if data.get("libraryId") is not None else "0"),
            "libraryName": data.get("libraryName") or "我的文库",
            "collectionKey": collection_key,
            "collectionName": data.get("collectionName") or collection_key,
            "allowedLinkedDirs": data.get("allowedLinkedDirs") or [],
            "autoIndex": bool(data.get("autoIndex", True)),
            "writebackDefault": False,
        })
        return {"binding": binding, "status": status}

    def p4_zotero_items(self, project_id, collection_key, start, limit):
        self.store.get(require_id(project_id))
        binding = self.fulltext_store.get_binding(project_id)
        col = (collection_key or (binding or {}).get("collectionKey") or "").strip()
        if not col:
            raise ApiError(400, "请先绑定或指定 Zotero 收藏夹。", "ZOTERO_NOT_BOUND")
        lib_type = (binding or {}).get("libraryType") or "user"
        lib_id = (binding or {}).get("libraryId") or 0
        try:
            lib_id_int = int(lib_id)
        except (TypeError, ValueError):
            lib_id_int = 0
        status = self.zotero_client.check_status(project_server_id=(binding or {}).get("serverId"))
        if status.get("serverChanged"):
            raise ApiError(409, "Zotero 实例已变化，请重新绑定。", "ZOTERO_SERVER_CHANGED")
        if not (status.get("online", status.get("serviceOnline")) and status.get("readAllowed", status.get("ok"))):
            raise ApiError(503, status.get("error") or "Zotero 本地 API 不可用。", status.get("errorCode") or "ZOTERO_OFFLINE")
        page = self.zotero_client.list_collection_items(
            col, library_type=lib_type, library_id=lib_id_int, start=start, limit=limit,
        )
        if status.get("serverId"):
            self.fulltext_store.cache_items(
                project_id, status["serverId"], str(lib_id_int), col, page.get("items") or [],
            )
        return page

    def p4_match_preview(self, data):
        project_id = require_id(data.get("projectId"))
        project = self.store.get(project_id)
        ledger = [r for r in (project.get("screening") or []) if isinstance(r, dict)]
        rows_by_id = {str(r.get("id")): r for r in ledger if r.get("id")}
        row_ids = data.get("rowIds")
        screening_row_ids = data.get("screeningRowIds")
        if row_ids is not None and not isinstance(row_ids, list):
            raise ApiError(400, "rowIds 须为数组。", "INVALID_REQUEST")
        if screening_row_ids is not None and not isinstance(screening_row_ids, list):
            raise ApiError(400, "screeningRowIds 须为数组。", "INVALID_REQUEST")
        if row_ids is not None and screening_row_ids is not None:
            if {str(x) for x in row_ids} != {str(x) for x in screening_row_ids}:
                raise ApiError(400, "rowIds 与 screeningRowIds 不一致。", "INVALID_REQUEST")
        linked = {}
        docs_by_id = {}
        for doc in self.documents.list_documents(project_id):
            doc_id = str(doc.get("documentId") or doc.get("id") or "")
            if doc_id:
                docs_by_id[doc_id] = doc
            for lk in doc.get("links") or []:
                rid = lk.get("screeningRowId")
                if rid:
                    linked.setdefault(str(rid), []).append(doc)
        # Strict scope: explicit rowIds only; never fall back to the full ledger.
        document_ids = data.get("documentIds")
        if row_ids is not None:
            wanted = [str(x) for x in row_ids]
        elif screening_row_ids is not None:
            wanted = [str(x) for x in screening_row_ids]
        elif data.get("scope") == "all":
            wanted = list(rows_by_id.keys())
        elif isinstance(document_ids, list) and document_ids:
            wanted = []
            for raw_doc_id in document_ids:
                doc = docs_by_id.get(str(raw_doc_id))
                if doc is None:
                    raise ApiError(404, "找不到该全文文档。", "DOCUMENT_NOT_FOUND")
                for lk in doc.get("links") or []:
                    rid = lk.get("screeningRowId")
                    if rid:
                        wanted.append(str(rid))
        else:
            wanted = []
        rows = []
        seen = set()
        for rid in wanted:
            if rid in seen:
                continue
            seen.add(rid)
            row = rows_by_id.get(rid)
            if row is None:
                raise ApiError(404, "找不到该筛选行。", "ROW_NOT_FOUND")
            rows.append(row)
        selected_row_ids = [str(r.get("id")) for r in rows]
        zotero_items = []
        existing_mappings = []
        if rows:
            binding = self.fulltext_store.get_binding(project_id)
            if binding:
                col = data.get("collectionKey") or binding.get("collectionKey")
                lib_id = binding.get("libraryId") or "0"
                if binding.get("serverId") and col:
                    zotero_items = self.fulltext_store.get_cached_items(
                        project_id, binding["serverId"], str(lib_id), col,
                    )
            existing_mappings = self.fulltext_store.list_mappings(project_id)
        result = match_rows_to_zotero(
            rows, zotero_items,
            existing_mappings=existing_mappings,
            linked_docs_by_row=linked,
            include_excluded=bool(data.get("includeExcluded", False)),
        )
        return {**result, "rows": rows, "selectedRowIds": selected_row_ids}

    def p4_import_from_zotero(self, data):
        project_id = require_id(data.get("projectId"))
        project = self.store.get(project_id)
        binding = self.fulltext_store.get_binding(project_id)
        if not binding:
            raise ApiError(400, "项目尚未绑定 Zotero 收藏夹。", "ZOTERO_NOT_BOUND")
        col = data.get("collectionKey") or binding.get("collectionKey")
        zotero_items = self.fulltext_store.get_cached_items(
            project_id, binding.get("serverId") or "", str(binding.get("libraryId") or "0"), col,
        )
        selected_keys = data.get("itemKeys")
        if isinstance(selected_keys, list) and selected_keys:
            wanted = {str(k) for k in selected_keys}
            zotero_items = [it for it in zotero_items if str(it.get("itemKey") or it.get("key")) in wanted]
        plan = plan_import_from_zotero(zotero_items, project.get("screening") or [])
        if data.get("preview") is True or not (data.get("confirm") or data.get("confirmed")):
            return {"previewOnly": True, "revision": project["revision"], **plan}
        if data.get("revision") is None or data.get("revision") != project["revision"]:
            raise ApiError(409, "项目数据已变化，请刷新预览后再导入。", "VERSION_CONFLICT")
        candidates = plan.get("toImport") or plan.get("candidates") or []
        screening = list(project.get("screening") or [])
        existing_reports = {str(r.get("reportId") or "") for r in screening}
        added = 0
        next_num = len(screening) + 1
        for cand in candidates:
            item_key = str(cand.get("itemKey") or cand.get("key") or "")
            rid = f"ZOT-{next_num:04d}"
            while rid in existing_reports:
                next_num += 1
                rid = f"ZOT-{next_num:04d}"
            existing_reports.add(rid)
            next_num += 1
            screening.append({
                "id": uuid4().hex,
                "reportId": rid,
                "title": cand.get("title") or "未命名文献",
                "year": str(cand.get("year") or ""),
                "identifier": cand.get("doi") or (f"zotero://select/library/items/{item_key}" if item_key else ""),
                "batch": f"ZOTERO-{col}",
                "retrieval": "待获取",
                "abstractText": cand.get("abstract") or "",
                "notes": f"来自 Zotero 收藏夹 {col}（{item_key}）",
            })
            added += 1
        if added:
            updated = dict(project)
            updated["screening"] = screening
            self.store.update(project_id, updated)
        current_revision = self.store.get(project_id).get("revision")
        return {"previewOnly": False, "added": added,
                "skipped": len(plan.get("duplicates") or plan.get("skipped") or []),
                "revision": current_revision}

    def p4_fulltext_start(self, data):
        project_id = require_id(data.get("projectId"))
        self.store.get(project_id)
        mode = data.get("mode") or "local"
        trigger = self._trigger_fulltext_webhook if mode == "n8n" else None
        return self.fulltext_jobs.start_batch(
            project_id,
            data.get("rowIds"),
            mode=mode,
            request_id=data.get("requestId"),
            run_async=bool(data.get("runAsync", True)),
            n8n_trigger=trigger,
            options=data,
        )


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(HERE / "dist"), **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def log_request(self, code="-", size="-"):
        # Do not log request targets, which can contain arbitrary query data.
        self.log_message("HTTP %s", code)

    def send_json(self, status, payload):
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def send_bytes(self, status, content_type, body, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def send_pdf_inline(self, pdf_path, filename):
        ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "document.pdf"
        encoded = quote(filename, safe="")
        with pdf_path.open("rb") as handle:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(pdf_path.stat().st_size))
            self.send_header(
                "Content-Disposition",
                f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}',
            )
            self.end_headers()
            shutil.copyfileobj(handle, self.wfile)

    def read_pdf_upload(self, query_params):
        content_type = self.headers.get_content_type()
        raw_ct = self.headers.get("Content-Type", "")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ApiError(400, "无效的 Content-Length。", "INVALID_PDF") from exc
        if length <= 0:
            raise ApiError(400, "上传内容为空。", "INVALID_PDF")
        # Allow a small envelope overhead for multipart headers while enforcing MAX_PDF_BYTES on the file.
        max_envelope = MAX_PDF_BYTES + (256 * 1024 if content_type == "multipart/form-data" else 0)
        if length > max_envelope:
            raise ApiError(413, "PDF 文件超过 20 MB 大小限制。", "PDF_TOO_LARGE")
        body = self.rfile.read(length)
        if content_type == "application/pdf":
            return (
                (query_params.get("filename") or ["document.pdf"])[0],
                body,
                (query_params.get("screeningRowId") or [None])[0] or None,
                (query_params.get("reportId") or [""])[0],
                content_type,
            )
        if content_type == "multipart/form-data":
            m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', raw_ct, re.I)
            if not m:
                raise ApiError(400, "multipart 请求缺少 boundary。", "INVALID_PDF")
            boundary = (m.group(1) or m.group(2)).encode("latin-1")
            delimiter = b"--" + boundary
            fields = {}
            file_bytes = None
            file_name = "document.pdf"
            file_ct = "application/pdf"
            for part in body.split(delimiter):
                part = part.lstrip(b"\r\n")
                if not part or part.startswith(b"--"):
                    continue
                if part.endswith(b"\r\n"):
                    part = part[:-2]
                header_blob, sep, payload = part.partition(b"\r\n\r\n")
                if not sep:
                    continue
                header_text = header_blob.decode("utf-8", errors="replace")
                disp_match = re.search(r'name="([^"]+)"', header_text)
                if not disp_match:
                    continue
                field_name = disp_match.group(1)
                fn_match = re.search(r'filename\*=UTF-8\'\'([^;\r\n]+)|filename="([^"]*)"', header_text, re.I)
                if field_name == "file" or (fn_match and file_bytes is None):
                    file_bytes = payload
                    if fn_match:
                        file_name = fn_match.group(1) or fn_match.group(2) or "document.pdf"
                        if fn_match.group(1):
                            from urllib.parse import unquote
                            file_name = unquote(file_name)
                    ct_match = re.search(r"(?im)^content-type:\s*([^\r\n;]+)", header_text)
                    file_ct = ct_match.group(1).strip().lower() if ct_match else "application/pdf"
                else:
                    fields[field_name] = payload.decode("utf-8", errors="replace").strip()
            if file_bytes is None:
                raise ApiError(400, "请通过 file 字段上传 PDF 文件。", "INVALID_PDF")
            if len(file_bytes) > MAX_PDF_BYTES:
                raise ApiError(413, "PDF 文件超过 20 MB 大小限制。", "PDF_TOO_LARGE")
            return (
                file_name,
                file_bytes,
                fields.get("screeningRowId") or None,
                fields.get("reportId") or "",
                file_ct,
            )
        raise ApiError(415, "请使用 multipart/form-data 或 application/pdf 上传 PDF。", "INVALID_PDF")

    def verify_index_callback_token(self):
        expected = os.environ.get("RESEARCHFLOW_WEBHOOK_TOKEN", "")
        if not expected:
            return
        provided = self.headers.get("X-ResearchFlow-Token", "")
        if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            raise ApiError(401, "缺少或无效的服务间令牌。", "UNAUTHORIZED")

    def verify_p3_callback_token(self):
        # P3 callbacks always require a configured token (stricter than P2 index).
        expected = os.environ.get("RESEARCHFLOW_WEBHOOK_TOKEN", "")
        provided = self.headers.get("X-ResearchFlow-Token", "")
        if not expected or not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            raise ApiError(401, "缺少或无效的服务间令牌。", "UNAUTHORIZED")

    def json_body(self, *, optional=False):
        if optional and self.headers.get("Content-Length", "0") == "0":
            return {}
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "请求必须使用 JSON。")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ApiError(413, "项目文件超过可导入大小或内容为空。")
            data = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError) as error:
            raise ApiError(400, "JSON 无法读取。") from error
        if not isinstance(data, dict):
            raise ApiError(400, "JSON 顶层需要是对象。")
        return data

    def local_request(self, mutating=False):
        hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if self.headers.get("Host") not in hosts:
            raise ApiError(403, "请在本机打开工作台。")
        origin = self.headers.get("Origin")
        if mutating and origin and origin not in {f"http://{host}" for host in hosts}:
            raise ApiError(403, "当前页面无权修改本地项目。")

    def do_GET(self):
        self.dispatch("GET")

    def do_HEAD(self):
        try:
            self.local_request()
            if self.path.split("?", 1)[0] in ASSETS:
                super().do_HEAD()
            else:
                self.send_error(404)
        except ApiError as error:
            self.send_error(error.status)

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def dispatch(self, method):
        try:
            self.local_request(method != "GET")
            url = urlsplit(self.path)
            route = url.path
            if route in ASSETS and method == "GET":
                return super().do_GET()
            if route == "/api/llm/status" and method == "GET":
                return self.send_json(200, self.server.llm_status())
            if route == "/api/llm/test" and method == "POST":
                return self.send_json(*self.server.test_llm(self.json_body()))
            if route == "/api/projects":
                if method == "GET":
                    return self.send_json(200, self.server.store.index())
                if method == "POST":
                    return self.send_json(201, self.server.store.create(self.json_body()))
            if route.startswith("/api/projects/"):
                project_id = route.removeprefix("/api/projects/")
                if PROJECT_ID.fullmatch(project_id) and method == "GET":
                    return self.send_json(200, self.server.store.get(project_id))
                if PROJECT_ID.fullmatch(project_id) and method == "PUT":
                    return self.send_json(200, self.server.store.update(project_id, self.json_body()))
            if route == "/api/workflow/status" and method == "GET":
                return self.send_json(200, self.server.workflow_status())
            if route == "/api/workflows/screen/preflight" and method == "POST":
                return self.send_json(200, self.server.preflight_screening(self.json_body()))
            if route == "/api/workflows/screen/start" and method == "POST":
                return self.send_json(*self.server.start_screening(self.json_body()))
            if route == "/api/workflows/screen" and method == "POST":
                return self.send_json(*self.server.tasks.create(self.json_body()))
            if method == "POST" and (match := PROCESS_PATH.fullmatch(route)):
                if self.json_body(optional=True):
                    raise ApiError(400, "处理条目只接受空对象。")
                return self.send_json(200, self.server.tasks.process(*match.groups()))
            if method == "POST" and (match := TASK_CANCEL_PATH.fullmatch(route)):
                self.json_body(optional=True)
                return self.send_json(200, self.server.tasks.cancel(match[1]))
            if method == "POST" and (match := TASK_RETRY_PATH.fullmatch(route)):
                self.json_body(optional=True)
                return self.send_json(*self.server.retry_failed(match[1]))
            if method == "GET" and (match := TASK_EXPORT_PATH.fullmatch(route)):
                formats = parse_qs(url.query, keep_blank_values=True).get("format", ["csv"])
                if len(formats) != 1:
                    raise ApiError(400, "请指定单一导出格式（csv 或 json）。")
                content_type, filename, body = self.server.tasks.export_task(match[1], formats[0])
                return self.send_bytes(200, content_type, body, filename=filename)
            if route == "/api/tasks" and method == "GET":
                ids = parse_qs(url.query, keep_blank_values=True).get("projectId", [])
                if len(ids) != 1:
                    raise ApiError(400, "请指定一个项目 ID。")
                return self.send_json(200, self.server.tasks.list_tasks(ids[0]))
            if method == "GET" and (match := TASK_PATH.fullmatch(route)):
                return self.send_json(200, self.server.tasks.detail(match[1]))
            if method == "POST" and (match := REVIEW_PATH.fullmatch(route)):
                return self.send_json(200, self.server.tasks.review(match[1], self.json_body()))
            if route == "/api/search/strategy" and method == "POST":
                return self.send_json(200, self.server.create_search_strategy(self.json_body()))
            if method == "PUT" and (match := SEARCH_STRATEGY_PATH.fullmatch(route)):
                return self.send_json(200, self.server.update_search_strategy(match[1], self.json_body()))
            if route == "/api/search/run" and method == "POST":
                return self.send_json(200, self.server.start_search_run(self.json_body()))
            if route == "/api/search/runs" and method == "GET":
                ids = parse_qs(url.query, keep_blank_values=True).get("projectId", [])
                if len(ids) != 1:
                    raise ApiError(400, "请指定一个项目 ID。")
                return self.send_json(200, self.server.search_store.list_runs(ids[0]))
            if method == "POST" and (match := SEARCH_IMPORT_PATH.fullmatch(route)):
                return self.send_json(200, self.server.import_search_run(match[1], self.json_body()))
            if method == "GET" and (match := SEARCH_RUN_PATH.fullmatch(route)):
                return self.send_json(200, self.server.search_store.get_run(match[1]))
            # ---- P2: PDF documents & grounded knowledge RAG ----
            query_params = parse_qs(url.query, keep_blank_values=True)
            if match := PROJECT_DOCS_PATH.fullmatch(route):
                project_id = require_id(match[1])
                if method == "GET":
                    return self.send_json(200, self.server.documents.list_documents(project_id))
                if method == "POST":
                    filename, content, row_id, report_id, ct = self.read_pdf_upload(query_params)
                    result = self.server.documents.upload_pdf(
                        project_id, filename, content,
                        screening_row_id=row_id, report_id=report_id, content_type=ct,
                    )
                    code = int(result.pop("httpStatus", 201))
                    return self.send_json(code, result)
            if method == "GET" and (match := PROJECT_KNOWLEDGE_STATUS_PATH.fullmatch(route)):
                project_id = require_id(match[1])
                self.server.store.get(project_id)
                return self.send_json(200, self.server.retrieval.get_status(project_id))
            if method == "POST" and (match := PROJECT_KNOWLEDGE_INDEX_PATH.fullmatch(route)):
                body = self.json_body(optional=True)
                return self.send_json(*self.server.start_knowledge_index(match[1], body))
            if method == "POST" and (match := PROJECT_KNOWLEDGE_REBUILD_PATH.fullmatch(route)):
                body = self.json_body(optional=True)
                return self.send_json(*self.server.start_knowledge_index(match[1], {**body, "action": "rebuild"}))
            if method == "POST" and (match := PROJECT_KNOWLEDGE_QUERY_ANALYZE_PATH.fullmatch(route)):
                project_id = require_id(match[1])
                self.server.store.get(project_id)
                body = self.json_body()
                from workbench.services import query_understanding as qu_svc
                analysis = qu_svc.analyze_query(str(body.get("query", "")))
                return self.send_json(200, {"projectId": project_id, **analysis})
            if method == "POST" and (match := PROJECT_KNOWLEDGE_RAG_SESSION_PATH.fullmatch(route)):
                project_id = require_id(match[1])
                self.server.store.get(project_id)
                body = self.json_body(optional=True)
                session_id = uuid4().hex
                return self.send_json(200, {
                    "sessionId": session_id,
                    "projectId": project_id,
                    "createdAt": now(),
                    "answerMode": body.get("answerMode", "extractive"),
                })
            if method == "POST" and (match := PROJECT_KNOWLEDGE_SEARCH_PATH.fullmatch(route)):
                project_id = require_id(match[1])
                self.server.store.get(project_id)
                body = self.json_body()
                return self.send_json(200, self.server.retrieval.search(
                    project_id, body.get("query", ""),
                    top_k=body.get("topK", 5),
                    search_mode=body.get("searchMode", "hybrid"),
                    document_ids=body.get("documentIds"),
                    use_expansion=body.get("useExpansion", True),
                    reranker_mode=body.get("rerankerMode", "heuristic"),
                    candidate_k=body.get("candidateK", 20),
                ))
            if method == "POST" and (match := PROJECT_KNOWLEDGE_ASK_PATH.fullmatch(route)):
                project_id = require_id(match[1])
                self.server.store.get(project_id)
                body = self.json_body()
                return self.send_json(200, knowledge_svc.ask(
                    project_id, body.get("query", ""),
                    top_k=body.get("topK", 5),
                    search_mode=body.get("searchMode", "hybrid"),
                    answer_mode=body.get("answerMode", "extractive"),
                    confirmed_live=body.get("confirmedLive") is True,
                    document_ids=body.get("documentIds"),
                    response_style=body.get("responseStyle", "evidence"),
                    reranker_mode=body.get("rerankerMode", "heuristic"),
                    use_expansion=body.get("useExpansion", True),
                    candidate_k=body.get("candidateK", 20),
                    max_context_tokens=body.get("maxContextTokens", 2200),
                    service=self.server.retrieval,
                ))
            if method == "POST" and (match := PROJECT_KNOWLEDGE_EXPORT_PATH.fullmatch(route)):
                project_id = require_id(match[1])
                proj = self.server.store.get(project_id)
                body = self.json_body()
                result = body.get("result") if isinstance(body.get("result"), dict) else body
                lines = [
                    f"# ResearchFlow 全文证据问答报告",
                    "",
                    f"- 项目：{proj.get('title', project_id)}",
                    f"- 问题：{result.get('query', '')}",
                    f"- 回答模式：{result.get('answerModeActual', '')}",
                    f"- 检索模式：{result.get('searchModeActual', '')}",
                    f"- 重排序：{result.get('rerankerModeActual', '')}",
                    "",
                    "## 回答",
                    "",
                    str(result.get("answer", "")),
                    "",
                    "## 证据来源",
                    "",
                ]
                for idx, c in enumerate(result.get("citations") or [], 1):
                    lines.append(f"### [{idx}] {c.get('reportId', '')} · {c.get('title', '')}（PDF 第 {c.get('pageNumber', '')} 页）")
                    lines.append(f"> {c.get('quote', '')}")
                    lines.append("")
                md = "\n".join(lines).encode("utf-8")
                return self.send_bytes(200, "text/markdown; charset=utf-8", md, filename="rag-evidence-report.md")
            if method == "GET" and (match := KNOWLEDGE_JOB_PATH.fullmatch(route)):
                pid = (query_params.get("projectId") or [None])[0]
                return self.send_json(200, self.server.retrieval.get_job(match[1], project_id=pid))
            if method == "POST" and (match := KNOWLEDGE_JOB_ITEM_PATH.fullmatch(route)):
                self.verify_index_callback_token()
                if self.json_body(optional=True):
                    raise ApiError(400, "处理文档索引只接受空对象。")
                return self.send_json(200, self.server.retrieval.process_job_item(match[1], match[2]))
            # ---- P3: structured extraction & multi-paper comparison ----
            if route == "/api/extraction/preflight" and method == "POST":
                return self.send_json(200, self.server.extraction_preflight(self.json_body()))
            if route == "/api/extraction/start" and method == "POST":
                return self.send_json(*self.server.start_extraction(self.json_body()))
            if route == "/api/extraction/jobs" and method == "GET":
                ids = query_params.get("projectId", [])
                if len(ids) != 1:
                    raise ApiError(400, "请指定一个项目 ID。")
                self.server.store.get(require_id(ids[0]))
                return self.send_json(200, {"jobs": self.server.extraction_store.list_jobs(ids[0])})
            if method == "POST" and (match := EXTRACTION_DOC_PROCESS_PATH.fullmatch(route)):
                self.verify_p3_callback_token()
                return self.send_json(200, self.server.process_extraction_document(match[1], match[2], self.json_body()))
            if method == "POST" and (match := EXTRACTION_JOB_RETRY_PATH.fullmatch(route)):
                return self.send_json(*self.server.retry_extraction_job(match[1], self.json_body()))
            if method == "POST" and (match := EXTRACTION_JOB_CANCEL_PATH.fullmatch(route)):
                body = self.json_body()
                return self.send_json(200, self.server.extraction_store.cancel_job(
                    match[1], require_id(body.get("projectId"))))
            if method == "GET" and (match := EXTRACTION_JOB_PATH.fullmatch(route)):
                pid = require_id((query_params.get("projectId") or [""])[0])
                return self.send_json(200, self.server.extraction_store.get_job(match[1], pid))
            if route == "/api/extraction/results" and method == "GET":
                pid = require_id((query_params.get("projectId") or [""])[0])
                self.server.store.get(pid)
                job_id = (query_params.get("jobId") or [None])[0] or None
                template_id = (query_params.get("templateId") or [None])[0] or None
                document_ids = []
                for value in query_params.get("documentIds") or []:
                    document_ids.extend(part.strip() for part in value.split(",") if part.strip())
                return self.send_json(200, self.server.extraction_store.list_results(
                    pid, job_id=job_id, document_ids=document_ids or None, template_id=template_id))
            if method == "POST" and (match := EXTRACTION_FIELD_REVIEW_PATH.fullmatch(route)):
                body = self.json_body()
                return self.send_json(200, self.server.extraction_store.review_field(
                    match[1], require_id(body.get("projectId")),
                    action=body.get("action"), reviewer=body.get("reviewer", ""),
                    comment=body.get("comment") or body.get("note") or "",
                    value=body.get("value"), unit=body.get("unit")))
            if route == "/api/extraction/import-to-manual" and method == "POST":
                return self.send_json(200, self.server.import_extraction_to_manual(self.json_body()))
            if route == "/api/extraction/export" and method == "POST":
                content_type, filename, body = self.server.extraction_export(self.json_body())
                return self.send_bytes(200, content_type, body, filename=filename)
            if route == "/api/comparison/run" and method == "POST":
                return self.send_json(*self.server.start_comparison(self.json_body()))
            if route == "/api/comparison" and method == "GET":
                ids = query_params.get("projectId", [])
                if len(ids) != 1:
                    raise ApiError(400, "请指定一个项目 ID。")
                self.server.store.get(require_id(ids[0]))
                return self.send_json(200, {"runs": self.server.extraction_store.list_comparison_runs(ids[0])})
            if method == "POST" and (match := COMPARISON_EXECUTE_PATH.fullmatch(route)):
                self.verify_p3_callback_token()
                return self.send_json(200, self.server.execute_comparison(match[1], self.json_body()))
            if method == "GET" and (match := COMPARISON_DETAIL_PATH.fullmatch(route)):
                pid = require_id((query_params.get("projectId") or [""])[0])
                return self.send_json(200, self.server.comparison_detail(match[1], pid))
            # --- P4: Zotero local API v3 & fulltext sync routes ---
            if route == "/api/zotero/status" and method == "GET":
                pid = (query_params.get("projectId") or [""])[0] or None
                return self.send_json(200, self.server.p4_zotero_status(pid))
            if route == "/api/zotero/collections" and method == "GET":
                lib_type = (query_params.get("libraryType") or ["user"])[0]
                lib_id = int((query_params.get("libraryId") or ["0"])[0] or 0)
                return self.send_json(200, {"collections": self.server.zotero_client.list_collections(library_type=lib_type, library_id=lib_id)})
            if route == "/api/zotero/bind" and method == "POST":
                return self.send_json(200, self.server.p4_zotero_bind(self.json_body()))
            if route == "/api/zotero/unbind" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                self.server.fulltext_store.unbind(pid)
                return self.send_json(200, {"ok": True, "unbound": True})
            if route == "/api/zotero/items" and method == "GET":
                pid = require_id((query_params.get("projectId") or [""])[0])
                col = (query_params.get("collectionKey") or [""])[0]
                start = max(0, int((query_params.get("start") or ["0"])[0] or 0))
                limit = max(1, min(100, int((query_params.get("limit") or ["50"])[0] or 50)))
                return self.send_json(200, self.server.p4_zotero_items(pid, col, start, limit))
            if route == "/api/zotero/authorize" and method == "POST":
                body = self.json_body(optional=True)
                app_name = str(body.get("appName") or "ResearchFlow")[:64]
                return self.send_json(200, self.server.zotero_client.request_write_authorization(app_name=app_name))
            if route == "/api/zotero/authorize/revoke" and method == "POST":
                body = self.json_body(optional=True)
                self.server.zotero_client.clear_write_key(body.get("serverId") or None)
                return self.send_json(200, {"ok": True, "writeAuthorized": False})
            if route == "/api/fulltext/match/preview" and method == "POST":
                return self.send_json(200, self.server.p4_match_preview(self.json_body()))
            if route == "/api/fulltext/mappings/confirm" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                return self.send_json(200, self.server.fulltext_store.confirm_mapping(pid, body))
            if route == "/api/fulltext/mappings/detach" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                return self.send_json(200, self.server.fulltext_store.detach_mapping(pid, body))
            if route == "/api/fulltext/import-from-zotero" and method == "POST":
                return self.send_json(200, self.server.p4_import_from_zotero(self.json_body()))
            if route == "/api/fulltext/jobs/preview" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                return self.send_json(200, self.server.fulltext_jobs.preview_batch(
                    pid, body.get("rowIds"),
                    options=body,
                ))
            if route == "/api/fulltext/jobs/start" and method == "POST":
                res = self.server.p4_fulltext_start(self.json_body())
                return self.send_json(202, res)
            if route == "/api/fulltext/jobs" and method == "GET":
                pid = require_id((query_params.get("projectId") or [""])[0])
                self.server.store.get(pid)
                return self.send_json(200, {"jobs": self.server.fulltext_store.list_jobs(pid)})
            if method == "POST" and (match := FULLTEXT_JOB_ITEM_PROCESS_PATH.fullmatch(route)):
                self.verify_p3_callback_token()
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                return self.send_json(200, self.server.fulltext_jobs.process_item(match[1], match[2], pid))
            if method == "POST" and (match := FULLTEXT_JOB_FINALIZE_PATH.fullmatch(route)):
                self.verify_p3_callback_token()
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                return self.send_json(200, self.server.fulltext_jobs.finalize_job(match[1], pid))
            if method == "POST" and (match := FULLTEXT_JOB_RETRY_PATH.fullmatch(route)):
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                mode = body.get("mode") or "local"
                trigger = self.server._trigger_fulltext_webhook if mode == "n8n" else None
                return self.send_json(202, self.server.fulltext_jobs.retry_failed(
                    match[1], pid, run_async=bool(body.get("runAsync", True)), n8n_trigger=trigger,
                ))
            if method == "POST" and (match := FULLTEXT_JOB_CANCEL_PATH.fullmatch(route)):
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                return self.send_json(200, self.server.fulltext_jobs.cancel_job(match[1], pid))
            if method == "GET" and (match := FULLTEXT_JOB_PATH.fullmatch(route)):
                pid = require_id((query_params.get("projectId") or [""])[0])
                return self.send_json(200, self.server.fulltext_store.get_job(match[1], pid, include_items=True))
            if route == "/api/fulltext/writeback/preview" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                return self.send_json(200, self.server.fulltext_jobs.preview_writeback(
                    pid, body.get("items") or body.get("documentIds") or body.get("rowIds") or [],
                    target_subpath=body.get("targetSubpath"),
                ))
            if route == "/api/fulltext/writeback/run" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                return self.send_json(200, self.server.fulltext_jobs.run_writeback(
                    pid, body.get("items") or body.get("documentIds") or body.get("rowIds") or [],
                    confirmed=bool(body.get("confirmed", False)),
                    target_subpath=body.get("targetSubpath"),
                ))
            if route == "/api/fulltext/settings" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                auto_idx = bool(body.get("autoIndex", True))
                binding = self.server.fulltext_store.get_binding(pid)
                if binding:
                    binding = self.server.fulltext_store.save_binding(pid, {**binding, "autoIndex": auto_idx})
                return self.send_json(200, {"ok": True, "projectId": pid, "autoIndex": auto_idx, "binding": binding})
            if method == "POST" and (match := re.fullmatch(r"/api/fulltext/documents/([^/]+)/retry", route)):
                body = self.json_body(optional=True)
                pid = require_id(body.get("projectId") or (query_params.get("projectId") or [""])[0])
                self.server.store.get(pid)
                doc = self.server.documents.get_document(match[1], pid)
                return self.send_json(200, {"ok": True, "documentId": doc.get("documentId") or match[1], "status": "queued_for_rematch"})
            if route == "/api/fulltext/schedules" and method == "GET":
                pid = require_id((query_params.get("projectId") or [""])[0])
                self.server.store.get(pid)
                return self.send_json(200, {"schedules": self.server.fulltext_store.list_schedules(pid)})
            if route == "/api/fulltext/schedules" and method == "POST":
                body = self.json_body()
                pid = require_id(body.get("projectId"))
                self.server.store.get(pid)
                return self.send_json(200, self.server.fulltext_jobs.save_schedule(pid, body))
            if method == "GET" and (match := DOC_FILE_PATH.fullmatch(route)):
                pid = (query_params.get("projectId") or [""])[0]
                pdf_path, safe_name = self.server.documents.get_file_path(match[1], require_id(pid))
                return self.send_pdf_inline(pdf_path, safe_name)
            if method == "GET" and (match := DOC_PAGE_PATH.fullmatch(route)):
                pid = (query_params.get("projectId") or [""])[0]
                return self.send_json(200, self.server.documents.get_page(
                    match[1], require_id(pid), int(match[2]),
                ))
            if method == "POST" and (match := DOC_LINKS_PATH.fullmatch(route)):
                body = self.json_body()
                return self.send_json(200, self.server.documents.link_document(
                    match[1], require_id(body.get("projectId")),
                    body.get("screeningRowId", ""), body.get("reportId", ""),
                ))
            if method == "DELETE" and (match := DOC_UNLINK_PATH.fullmatch(route)):
                pid = (query_params.get("projectId") or [""])[0]
                return self.send_json(200, self.server.documents.unlink_document(
                    match[1], require_id(pid), match[2],
                ))
            if match := DOC_PATH.fullmatch(route):
                pid = (query_params.get("projectId") or [""])[0]
                if method == "GET":
                    return self.send_json(200, self.server.documents.get_document(match[1], require_id(pid)))
                if method == "DELETE":
                    return self.send_json(200, self.server.documents.delete_document(match[1], require_id(pid)))
            if route == "/api/meta/runtime" and method == "GET":
                return self.send_json(200, runtime_status())
            if route in {"/api/meta/check", "/api/meta/run"} and method == "POST":
                return self.send_json(200, self.analyze(self.json_body(), route.endswith("/run")))
            if route.startswith("/api/results/") and method == "GET":
                return self.deliver_artifact(route)
            raise ApiError(404, "未找到该页面或文件。")
        except ApiError as error:
            self.send_json(error.status, {"error": str(error), "code": error.code})
        except (ValueError, csv.Error) as error:
            self.send_json(422, {"error": str(error), "code": "VALIDATION_ERROR"})
        except subprocess.TimeoutExpired:
            self.send_json(504, {"error": "模型运行超时。请检查分析组后重试。", "code": "ANALYSIS_TIMEOUT"})
        except subprocess.CalledProcessError as error:
            self.send_json(422, {"error": (error.stderr or "Meta 分析拟合失败。").strip()[:3500],
                                 "code": "VALIDATION_ERROR"})
        except (OSError, sqlite3.Error) as error:
            self.log_error("Local data operation failed: %s", type(error).__name__)
            self.send_json(500, {"error": "本地文件操作失败。请检查工作台终端输出。", "code": "INTERNAL_ERROR"})

    def analyze(self, data, fit):
        project_id = data.get("projectId", "")
        analysis_id = data.get("analysisId", "")
        if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
            raise ApiError(400, "请选择一个项目。")
        if not isinstance(analysis_id, str) or not analysis_id.strip():
            raise ApiError(400, "请选择一个分析组。")
        project = self.server.store.get(project_id)
        if project["revision"] != data.get("revision"):
            raise ApiError(409, "项目数据已变化。刷新后再执行分析。")

        with TemporaryDirectory() as temp:
            csv_path = Path(temp) / "input.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=COLUMNS, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(project["meta"])
            rows = read_analysis(csv_path, analysis_id.strip())
        if not fit:
            return {"count": len(rows), "measure": rows[0]["measure"]}

        method, inference, level = data.get("method"), data.get("inference"), data.get("level")
        if method not in ("REML", "EE") or inference not in ("knha", "z"):
            raise ApiError(400, "请按方案选择模型和区间方法。")
        if type(level) not in (float, int) or not 0 < level < 100:
            raise ApiError(400, "置信水平须大于 0 且小于 100。")
        executable = rscript()
        if not executable:
            raise ApiError(503, "拟合需要本机 R 和 metafor。")
        directory = run_analysis(
            rows, self.server.results / project_id, method, inference, level, executable=executable, timeout=100,
        )
        with (directory / "effect_summary.csv").open(encoding="utf-8", newline="") as handle:
            summary = next(csv.DictReader(handle))
        result = {
            "id": directory.name, "created": now(), "summary": summary,
            "files": [name for name in RESULT_FILES if (directory / name).is_file()],
        }
        self.server.store.add_run(project_id, result)
        return result

    def deliver_artifact(self, route):
        parts = route.split("/")
        if len(parts) != 6:
            raise ApiError(404, "找不到该分析文件。")
        project_id, run_id, filename = parts[3:]
        if not PROJECT_ID.fullmatch(project_id) or not RUN_ID.fullmatch(run_id) or filename not in RESULT_FILES:
            raise ApiError(404, "找不到该分析文件。")
        path = self.server.results / project_id / run_id / filename
        if not path.is_file():
            raise ApiError(404, "找不到该分析文件。")
        with path.open("rb") as handle:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", self.guess_type(filename))
            self.send_header("Content-Length", str(path.stat().st_size))
            self.send_header("Content-Disposition", f'inline; filename="{filename}"')
            self.end_headers()
            shutil.copyfileobj(handle, self.wfile)


def _load_local_env(path):
    """Load simple KEY=VALUE lines from local .env without overriding process env."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ[key] = value


def main():
    _load_local_env(HERE.parent / ".env")
    parser = argparse.ArgumentParser(description="启动本地科研工作台")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--data-dir", default=HERE / ".data", type=Path)
    parser.add_argument("--open", action="store_true", help="打开默认浏览器")
    options = parser.parse_args()
    with WorkbenchServer(options.port, options.data_dir.resolve()) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"科研工作台  {url}", flush=True)
        if options.open:
            browser = Timer(0, webbrowser.open, args=(url,))
            browser.daemon = True
            browser.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
