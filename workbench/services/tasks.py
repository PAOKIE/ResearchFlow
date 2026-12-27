"""Durable screening tasks and transactional human review."""

from contextlib import closing, contextmanager
import csv
from datetime import datetime, timezone
from hashlib import sha256
from importlib import import_module
import inspect
import io
import json
import re
import time
from uuid import uuid4


ID = re.compile(r"[a-f0-9]{32}")
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
DECISIONS = ("纳入", "排除", "待定")
REVIEW_STATUSES = {"accept": "accepted", "modify": "modified", "dismiss": "dismissed"}
TERMINAL_TASK_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})
TOKEN_FIELDS = ("promptTokens", "completionTokens", "totalTokens")
MAX_RETRY_ATTEMPTS = 6
CSV_COLUMNS = (
    "reportId", "title", "route", "status", "ai_decision", "ai_reason", "ai_quote",
    "missing_info", "model", "mode", "prompt_version", "cache_hit", "latency_ms",
    "review_status", "reviewer", "review_decision", "review_comment", "reviewed_at",
)
DATA_SCOPE = {
    "willSend": ["研究问题", "纳入条件", "排除条件", "文献标题", "文献摘要"],
    "willNotSend": ["作者/DOI", "历史人工决定", "双人评审栏", "备注"],
}
TASK_MIGRATIONS = (
    ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
    ("trigger_source", "TEXT NOT NULL DEFAULT 'api'"),
    ("n8n_status", "TEXT NOT NULL DEFAULT 'none'"),
    ("workflow_error_code", "TEXT"),
    ("workflow_error", "TEXT"),
    ("started_at", "TEXT"),
    ("completed_at", "TEXT"),
)
ITEM_ERRORS = {
    "EMPTY_ABSTRACT": "摘要为空，无法初筛。",
    "LLM_NOT_CONFIGURED": "尚未配置真实模型。",
    "LLM_TIMEOUT": "模型调用超时，请稍后重试。",
    "LLM_RATE_LIMITED": "模型服务请求过于频繁，请稍后重试。",
    "LLM_HTTP_ERROR": "模型服务请求失败，请检查服务配置。",
    "LLM_UNAVAILABLE": "模型服务暂不可用，请稍后重试。",
    "INVALID_MODEL_OUTPUT": "模型返回的建议格式不正确。",
    "INVALID_QUOTE": "无法在原摘要中核实模型引文。",
    "TASK_CANCELLED": "任务已取消，未发起模型请求。",
    "INTERNAL_ERROR": "初筛处理失败，请稍后重试。",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS screening_tasks (
    task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
    request_id TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
    plan_snapshot TEXT NOT NULL, plan_fingerprint TEXT NOT NULL,
    model_name TEXT NOT NULL, prompt_version TEXT NOT NULL, skipped_count INTEGER NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    trigger_source TEXT NOT NULL DEFAULT 'api',
    n8n_status TEXT NOT NULL DEFAULT 'none',
    workflow_error_code TEXT,
    workflow_error TEXT,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(project_id, request_id)
);
CREATE TABLE IF NOT EXISTS screening_task_items (
    item_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES screening_tasks(task_id),
    project_id TEXT NOT NULL, record_id TEXT NOT NULL, report_id TEXT NOT NULL,
    route TEXT NOT NULL, status TEXT NOT NULL, title_snapshot TEXT NOT NULL,
    abstract_snapshot TEXT NOT NULL, input_fingerprint TEXT NOT NULL, record_fingerprint TEXT NOT NULL,
    suggestion_id TEXT, error_code TEXT, error_message TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
    lease_until REAL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(task_id, record_id)
);
CREATE TABLE IF NOT EXISTS screening_suggestions (
    suggestion_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES screening_tasks(task_id),
    item_id TEXT NOT NULL UNIQUE REFERENCES screening_task_items(item_id),
    project_id TEXT NOT NULL, record_id TEXT NOT NULL, report_id TEXT NOT NULL,
    decision TEXT NOT NULL, reason TEXT NOT NULL, quote TEXT NOT NULL, missing_info TEXT NOT NULL,
    model TEXT NOT NULL, mode TEXT NOT NULL, prompt_version TEXT NOT NULL, cache_key TEXT NOT NULL,
    record_fingerprint TEXT NOT NULL, review_status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS screening_reviews (
    review_id TEXT PRIMARY KEY, suggestion_id TEXT NOT NULL UNIQUE REFERENCES screening_suggestions(suggestion_id),
    project_id TEXT NOT NULL, record_id TEXT NOT NULL, action TEXT NOT NULL,
    previous_decision TEXT NOT NULL, new_decision TEXT NOT NULL, reviewer TEXT NOT NULL,
    comment TEXT NOT NULL, project_revision_before INTEGER NOT NULL,
    project_revision_after INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS screening_cache (
    cache_key TEXT PRIMARY KEY, project_id TEXT NOT NULL, mode TEXT NOT NULL,
    model TEXT NOT NULL, prompt_version TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS screening_item_status ON screening_task_items(task_id, status);
"""


class ApiError(Exception):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code or {
            403: "FORBIDDEN", 404: "NOT_FOUND", 409: "REVISION_CONFLICT",
            422: "VALIDATION_ERROR", 503: "LLM_UNAVAILABLE",
        }.get(status, "INVALID_REQUEST")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def fingerprint(data):
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def plan_fields(payload):
    plan = payload.get("plan", {})
    return {key: plan.get(key) or "" for key in ("question", "include", "exclude")}


def record_fields(row):
    return {"title": row.get("title") or "", "abstractText": row.get("abstractText") or ""}


def record_fingerprint(row):
    return fingerprint({"recordId": row["id"], **record_fields(row)})


def is_pending(row):
    return row.get("fullDecision") not in ("纳入", "排除") and row.get("abstractDecision") != "排除"


def route_for(row):
    if row.get("abstractDecision") == "纳入":
        return "fulltext_review"
    if not (row.get("abstractText") or "").strip():
        return "needs_abstract"
    return "screen"


def require_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ApiError(400, "请提供有效的资源 ID。")
    return value


def project(db, project_id):
    row = db.execute("SELECT revision, payload FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise ApiError(404, "找不到该项目。")
    return row["revision"], json.loads(row["payload"])


def csv_safe(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    if text and (text[0] in ("=", "+", "-", "@", "\t", "\r")
                 or text.lstrip(" ")[:1] in ("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def counts(db, task_id, skipped=0):
    rows = db.execute("""
        SELECT status, count(*), sum(cache_hit=1),
               sum(route='screen' AND status IN ('suggested','failed') AND cache_hit=0)
        FROM screening_task_items WHERE task_id=? GROUP BY status
    """, (task_id,)).fetchall()
    totals = {row[0]: row[1] for row in rows}
    result = {key: totals.get(key, 0) for key in ("queued", "running", "suggested", "failed", "cancelled")}
    return {
        **result, "total": sum(totals.values()), "screen": sum(result.values()),
        "needsAbstract": totals.get("needs_abstract", 0),
        "fulltextReview": totals.get("fulltext_review", 0), "skipped": skipped,
        "cacheHits": sum(row[2] or 0 for row in rows), "modelCalls": sum(row[3] or 0 for row in rows),
    }


def refresh_task(db, task_id, timestamp):
    task_row = db.execute(
        "SELECT cancel_requested, started_at, completed_at FROM screening_tasks WHERE task_id=?",
        (task_id,),
    ).fetchone()
    cancel_requested = bool(task_row["cancel_requested"]) if task_row else False
    started_at = task_row["started_at"] if task_row else None
    completed_at = task_row["completed_at"] if task_row else None
    stats = counts(db, task_id)
    if stats["running"]:
        status = "running"
    elif cancel_requested:
        status = "cancelled"
    elif stats["queued"] and (stats["suggested"] or stats["failed"] or stats["cancelled"]):
        status = "running"
    elif stats["queued"]:
        status = "queued"
    elif stats["failed"]:
        status = "partial" if stats["suggested"] else "failed"
    elif stats["cancelled"]:
        status = "cancelled"
    else:
        status = "completed"
    if started_at is None and (status == "running" or stats["suggested"] or stats["failed"] or stats["cancelled"]):
        started_at = timestamp
    if status in TERMINAL_TASK_STATUSES:
        if completed_at is None:
            completed_at = timestamp
    else:
        completed_at = None
    db.execute(
        "UPDATE screening_tasks SET status=?, started_at=?, completed_at=?, updated_at=? WHERE task_id=?",
        (status, started_at, completed_at, timestamp, task_id),
    )


def task_summary(db, task):
    return {
        "taskId": task["task_id"], "projectId": task["project_id"], "requestId": task["request_id"],
        "mode": task["mode"], "model": task["model_name"], "promptVersion": task["prompt_version"],
        "status": task["status"], "counts": counts(db, task["task_id"], task["skipped_count"]),
        "triggerSource": task["trigger_source"], "n8nStatus": task["n8n_status"],
        "cancelRequested": bool(task["cancel_requested"]),
        "workflowErrorCode": task["workflow_error_code"],
        "workflowError": task["workflow_error"],
        "startedAt": task["started_at"], "completedAt": task["completed_at"],
        "createdAt": task["created_at"], "updatedAt": task["updated_at"],
    }


def _plan_ready(plan):
    return bool((plan.get("question") or "").strip() and ((plan.get("include") or "").strip() or (plan.get("exclude") or "").strip()))


def build_workflow_steps(task, stats, items):
    plan = json.loads(task["plan_snapshot"])
    plan_ok = _plan_ready(plan)
    screen_total = stats["screen"]
    screen_done = stats["suggested"] + stats["failed"] + stats["cancelled"]
    total_checked = stats["total"] + stats["skipped"]
    routed = screen_total + stats["needsAbstract"] + stats["fulltextReview"]

    plan_status = "completed" if plan_ok else ("skipped" if screen_total == 0 else "failed")
    steps = [
        {
            "id": "plan", "label": "研究方案", "status": plan_status,
            "processed": 1 if plan_ok else 0, "total": 1,
            "completedAt": task["created_at"] if plan_ok else None,
            "detail": f"研究问题与纳排条件已锁定（{task['prompt_version']}）" if plan_ok else "研究方案不完整",
            "error": None if plan_ok or screen_total == 0 else "请填写研究问题及至少一项纳入或排除条件",
        },
        {
            "id": "check", "label": "数据检查", "status": "completed",
            "processed": total_checked, "total": total_checked,
            "completedAt": task["created_at"],
            "detail": f"共检查 {total_checked} 篇记录，待处理 {stats['total']} 篇，跳过 {stats['skipped']} 篇",
            "error": None,
        },
        {
            "id": "route", "label": "摘要分流", "status": "completed",
            "processed": routed, "total": routed,
            "completedAt": task["created_at"],
            "detail": f"待初筛 {screen_total} 篇，缺摘要 {stats['needsAbstract']} 篇，待全文 {stats['fulltextReview']} 篇",
            "error": None,
        },
    ]

    # 4. AI screening step
    screen_error = None
    if screen_total == 0:
        screen_status = "skipped"
        screen_detail = "无待初筛文献，已跳过 AI 筛选"
        screen_completed_at = task["completed_at"] or task["created_at"]
    else:
        if stats["running"] > 0:
            screen_status = "running"
        elif task["status"] == "cancelled" or (stats["cancelled"] > 0 and stats["queued"] == 0):
            screen_status = "cancelled"
        elif task["n8n_status"] == "failed" and stats["suggested"] == 0:
            screen_status = "failed"
        elif stats["queued"] == screen_total:
            screen_status = "queued"
        elif stats["queued"] > 0:
            screen_status = "running"
        elif stats["failed"] > 0:
            screen_status = "partial" if stats["suggested"] > 0 else "failed"
        else:
            screen_status = "completed"
        screen_detail = (
            f"已处理 {screen_done}/{screen_total} 篇"
            f"（建议 {stats['suggested']}，失败 {stats['failed']}，取消 {stats['cancelled']}，缓存命中 {stats['cacheHits']}）"
        )
        screen_completed_at = task["completed_at"] if screen_status in TERMINAL_TASK_STATUSES else None
        if task["workflow_error"] and screen_status in ("failed", "partial", "cancelled"):
            screen_error = task["workflow_error"]
        elif stats["failed"] > 0:
            screen_error = f"{stats['failed']} 篇筛选失败"
    steps.append({
        "id": "screen", "label": "AI 智能筛选", "status": screen_status,
        "processed": screen_done, "total": screen_total,
        "completedAt": screen_completed_at, "detail": screen_detail, "error": screen_error,
    })

    # 5. Evidence quote verification step
    verified = sum(1 for item in items if item["status"] == "suggested" and item.get("suggestion"))
    verify_failed = sum(1 for item in items if item["errorCode"] == "INVALID_QUOTE")
    verify_error = f"{verify_failed} 篇原文引文校验失败" if verify_failed else None
    if screen_total == 0:
        verify_status = "skipped"
        verify_processed, verify_total = 0, 0
        verify_completed_at = task["completed_at"] or task["created_at"]
        verify_detail = "无待核验引文"
    else:
        verify_processed, verify_total = verified + verify_failed, screen_total
        if stats["running"] > 0:
            verify_status = "running"
        elif task["status"] == "cancelled" and verify_processed == 0:
            verify_status = "cancelled"
        elif stats["queued"] == screen_total:
            verify_status = "pending"
        elif stats["queued"] > 0:
            verify_status = "running"
        elif verify_failed > 0:
            verify_status = "partial" if verified > 0 else "failed"
        elif verified == screen_total:
            verify_status = "completed"
        elif stats["failed"] > 0:
            verify_status = "partial" if verified > 0 else "failed"
        else:
            verify_status = "cancelled"
        verify_completed_at = task["completed_at"] if verify_status in TERMINAL_TASK_STATUSES else None
        verify_detail = f"已核验原文引文 {verified} 篇" + (f"，引文校验失败 {verify_failed} 篇" if verify_failed else "")
    steps.append({
        "id": "verify", "label": "原文证据核验", "status": verify_status,
        "processed": verify_processed, "total": verify_total,
        "completedAt": verify_completed_at, "detail": verify_detail, "error": verify_error,
    })

    # 6. Human review step
    review_total = stats["suggested"]
    review_times = [
        item["suggestion"]["review"]["createdAt"]
        for item in items
        if item.get("suggestion") and item["suggestion"].get("review")
    ]
    reviewed = sum(
        1 for item in items
        if item.get("suggestion") and item["suggestion"]["reviewStatus"] != "pending"
    )
    if screen_total == 0:
        review_status, review_completed_at = "skipped", task["completed_at"] or task["created_at"]
        review_detail = "无待复核 AI 建议"
    elif review_total == 0:
        if stats["queued"] or stats["running"]:
            review_status = "pending"
        elif task["status"] == "cancelled":
            review_status = "cancelled"
        else:
            review_status = "skipped"
        review_completed_at = task["completed_at"] if review_status in ("cancelled", "skipped") else None
        review_detail = "暂无可复核的 AI 建议"
    elif reviewed == review_total:
        review_status = "completed"
        review_completed_at = max(review_times) if review_times else task["updated_at"]
        review_detail = f"已复核 {reviewed}/{review_total} 条 AI 建议"
    elif reviewed > 0:
        review_status, review_completed_at = "running", None
        review_detail = f"已复核 {reviewed}/{review_total} 条 AI 建议"
    else:
        review_status, review_completed_at = "pending", None
        review_detail = f"已复核 0/{review_total} 条 AI 建议"
    steps.append({
        "id": "review", "label": "人工复核", "status": review_status,
        "processed": reviewed, "total": review_total,
        "completedAt": review_completed_at, "detail": review_detail, "error": None,
    })

    # 7. Summary step
    if task["status"] in TERMINAL_TASK_STATUSES:
        summary_status = task["status"]
        summary_processed = stats["total"]
        summary_completed_at = task["completed_at"]
        labels = {
            "completed": "已完成", "partial": "部分完成", "failed": "执行失败", "cancelled": "已取消",
        }
        summary_detail = (
            f"任务{labels[summary_status]}：建议 {stats['suggested']}，失败 {stats['failed']}，"
            f"取消 {stats['cancelled']}，缺摘要 {stats['needsAbstract']}，待全文 {stats['fulltextReview']}"
        )
    elif task["status"] == "running":
        summary_status = "running"
        summary_processed = screen_done + stats["needsAbstract"] + stats["fulltextReview"]
        summary_completed_at = None
        summary_detail = f"正在汇总进度（{summary_processed}/{stats['total']} 篇）"
    else:
        summary_status = "pending"
        summary_processed = 0
        summary_completed_at = None
        summary_detail = "等待筛选完成后汇总"
    steps.append({
        "id": "summary", "label": "结果汇总", "status": summary_status,
        "processed": summary_processed, "total": stats["total"],
        "completedAt": summary_completed_at, "detail": summary_detail,
        "error": task["workflow_error"] if summary_status in ("failed", "partial") else None,
    })
    return steps


def process_result(item):
    return {
        "itemId": item["item_id"], "status": item["status"], "suggestionId": item["suggestion_id"],
        "errorCode": item["error_code"], "error": item["error_message"],
    }


def suggestion_detail(row):
    if row["suggestion_id"] is None:
        return None
    review = None
    if row["review_id"]:
        review = {
            "reviewId": row["review_id"], "action": row["action"], "reviewer": row["reviewer"],
            "comment": row["comment"], "previousDecision": row["previous_decision"],
            "newDecision": row["new_decision"], "createdAt": row["reviewed_at"],
            "projectRevisionBefore": row["project_revision_before"],
            "projectRevisionAfter": row["project_revision_after"],
        }
    return {
        "suggestionId": row["suggestion_id"], "itemId": row["item_id"], "recordId": row["record_id"],
        "reportId": row["report_id"], "decision": row["decision"], "reason": row["reason"],
        "quote": row["quote"], "missingInfo": json.loads(row["missing_info"]),
        "model": row["model"], "mode": row["mode"], "promptVersion": row["prompt_version"],
        "reviewStatus": row["review_status"], "review": review,
    }


def task_response(db, task, *, detail=False):
    result = task_summary(db, task)
    if detail:
        result["planFingerprint"] = task["plan_fingerprint"]
        result["usage"] = None
        query = """
            SELECT i.*, s.decision, s.reason, s.quote, s.missing_info, s.model, s.mode,
                   s.prompt_version, s.review_status, r.review_id, r.action, r.previous_decision,
                   r.new_decision, r.reviewer, r.comment, r.project_revision_before,
                   r.project_revision_after, r.created_at AS reviewed_at
            FROM screening_task_items i
            LEFT JOIN screening_suggestions s ON i.suggestion_id=s.suggestion_id
            LEFT JOIN screening_reviews r ON s.suggestion_id=r.suggestion_id
            WHERE i.task_id=? ORDER BY i.rowid
        """
    else:
        # Keep the original POST /workflows/screen response shape.
        for key in ("createdAt", "updatedAt", "triggerSource", "n8nStatus", "cancelRequested",
                    "workflowErrorCode", "workflowError", "startedAt", "completedAt"):
            result.pop(key, None)
        for key in ("cacheHits", "modelCalls", "cancelled"):
            result["counts"].pop(key, None)
        query = """SELECT item_id, record_id, report_id, route, status
                   FROM screening_task_items WHERE task_id=? ORDER BY rowid"""
    result["items"] = []
    for row in db.execute(query, (task["task_id"],)):
        item = {
            "itemId": row["item_id"], "recordId": row["record_id"], "reportId": row["report_id"],
            "route": row["route"], "status": row["status"],
        }
        if detail:
            usage = json.loads(row["usage_json"]) if row["usage_json"] else None
            if usage is not None:
                if result["usage"] is None:
                    result["usage"] = dict.fromkeys((*TOKEN_FIELDS, "reportedItems"), 0)
                for field in TOKEN_FIELDS:
                    result["usage"][field] += usage[field]
                result["usage"]["reportedItems"] += 1
            item.update(process_result(row), title=row["title_snapshot"], abstractText=row["abstract_snapshot"],
                        attemptCount=row["attempt_count"], maxAttempts=row["max_attempts"],
                        suggestion=suggestion_detail(row), cacheHit=bool(row["cache_hit"]),
                        latencyMs=row["latency_ms"], usage=usage)
        result["items"].append(item)
    if detail:
        result["workflowSteps"] = build_workflow_steps(task, result["counts"], result["items"])
    return result


def validate_result(result, abstract):
    fields = ("decision", "reason", "quote", "model", "promptVersion")
    if (not isinstance(result, dict) or not all(isinstance(result.get(k), str) for k in fields)
            or result["decision"] not in DECISIONS or not result["reason"].strip()
            or len(result["reason"]) > 160 or len(result["quote"]) > 240
            or not result["model"].strip() or not result["promptVersion"].strip()
            or not isinstance(result.get("missingInfo"), list)
            or not all(isinstance(v, str) for v in result["missingInfo"])):
        raise ApiError(422, ITEM_ERRORS["INVALID_MODEL_OUTPUT"], "INVALID_MODEL_OUTPUT")
    quote = " ".join(result["quote"].split())
    if (quote and quote not in " ".join(abstract.split())) or (
        not quote and (result["quote"] or result["decision"] != "待定")
    ):
        raise ApiError(422, ITEM_ERRORS["INVALID_QUOTE"], "INVALID_QUOTE")
    # Never copy adapter-supplied IDs, review states or other metadata.
    clean = {k: result[k] for k in (*fields, "missingInfo")}
    try:
        json.dumps(clean, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(422, ITEM_ERRORS["INVALID_MODEL_OUTPUT"], "INVALID_MODEL_OUTPUT") from None
    return clean


def accepts_prompt_version(screener):
    try:
        inspect.signature(screener).bind_partial(prompt_version=None)
    except (TypeError, ValueError):
        return False
    return True


def screening_metrics(meta):
    if not isinstance(meta, dict):
        return None, None
    latency, usage = meta.get("latencyMs"), meta.get("usage")
    if type(latency) is not int or not 0 <= latency < 2 ** 63:
        latency = None
    if not isinstance(usage, dict) or any(type(usage.get(k)) is not int or usage[k] < 0 for k in TOKEN_FIELDS):
        return latency, None
    return latency, {k: usage[k] for k in TOKEN_FIELDS}


class TaskService:
    def __init__(self, connect, *, screener=None, is_live_configured_fn=None, model_name_fn=None,
                 prompt_version_fn=None, lease_seconds=120, max_attempts=3):
        self.connect = connect
        self.screener = screener
        self.is_live_configured_fn = is_live_configured_fn
        self.model_name_fn = model_name_fn
        self.prompt_version_fn = prompt_version_fn
        self._injected_info = {}
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        with closing(connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            task_columns = {row[1] for row in db.execute("PRAGMA table_info(screening_tasks)")}
            for name, definition in TASK_MIGRATIONS:
                if name not in task_columns:
                    db.execute(f"ALTER TABLE screening_tasks ADD COLUMN {name} {definition}")
            columns = {row[1] for row in db.execute("PRAGMA table_info(screening_task_items)")}
            for name, definition in (("cache_hit", "INTEGER NOT NULL DEFAULT 0"),
                                     ("latency_ms", "INTEGER"), ("usage_json", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE screening_task_items ADD COLUMN {name} {definition}")

    @contextmanager
    def transaction(self, *, write=False):
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def model_info(self, mode, *, prompt_version=None):
        configured, name_fn = self.is_live_configured_fn, self.model_name_fn
        model, version = "injected", "screening_v1"
        try:
            adapter = import_module("workbench.services.screening")
        except ImportError:
            if self.screener is None:
                if mode == "live":
                    raise ApiError(503, ITEM_ERRORS["LLM_NOT_CONFIGURED"], "LLM_NOT_CONFIGURED") from None
                # An installation without the adapter can still route non-model items.
                model = "mock-deterministic-v1"
        else:
            if self.screener is None:
                configured = configured or adapter.is_live_configured
                name_fn = name_fn or adapter.current_model_name
            if prompt_version is None and self.prompt_version_fn is None:
                current = getattr(adapter, "current_prompt_version", None)
                version = current() if current else adapter.PROMPT_VERSION
        if mode == "live" and configured and not configured():
            raise ApiError(503, ITEM_ERRORS["LLM_NOT_CONFIGURED"], "LLM_NOT_CONFIGURED")
        if prompt_version is None:
            prompt_version = self.prompt_version_fn() if self.prompt_version_fn else version
        if self.screener is not None:
            model = self._injected_info.get((mode, prompt_version), (model, prompt_version))[0]
        return name_fn(mode) if name_fn else model, prompt_version

    def create(self, data, *, trigger_source="api", n8n_status="none"):
        project_id = require_id(data.get("projectId"))
        request_id, mode = data.get("requestId"), data.get("mode")
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ApiError(400, "请提供有效的 requestId。")
        if mode not in ("mock", "live"):
            raise ApiError(400, "mode 须为 mock 或 live。")
        with self.transaction(write=True) as db:
            existing = db.execute("""
                SELECT * FROM screening_tasks WHERE project_id=? AND request_id=?
            """, (project_id, request_id)).fetchone()
            if existing:
                if existing["mode"] != mode:
                    raise ApiError(409, "相同请求 ID 已用于另一模式。", "IDEMPOTENCY_CONFLICT")
                return 200, task_response(db, existing)
            _, payload = project(db, project_id)
            try:
                model, version = self.model_info(mode)
            except ApiError:
                raise
            except Exception as exc:
                if getattr(exc, "code", None) == "INVALID_REQUEST":
                    raise ApiError(400, "提示词版本无效。") from None
                code = "LLM_NOT_CONFIGURED" if getattr(exc, "code", None) == "LLM_NOT_CONFIGURED" else "LLM_UNAVAILABLE"
                raise ApiError(503, ITEM_ERRORS[code], code) from None
            plan = plan_fields(payload)
            rows = payload.get("screening", [])
            pending = [(row, route_for(row)) for row in rows if is_pending(row)]
            has_screen = any(route == "screen" for _, route in pending)
            if has_screen and not _plan_ready(plan):
                raise ApiError(422, "请填写研究问题及至少一项纳入或排除条件。", "PLAN_INCOMPLETE")

            task_id, timestamp = uuid4().hex, now()
            task_status = "queued" if has_screen else "completed"
            effective_n8n_status = n8n_status if has_screen else ("skipped" if n8n_status == "triggering" else n8n_status)
            started_at = None if has_screen else timestamp
            completed_at = None if has_screen else timestamp
            db.execute("""
                INSERT INTO screening_tasks
                (task_id, project_id, request_id, mode, status, plan_snapshot, plan_fingerprint,
                 model_name, prompt_version, skipped_count, trigger_source, n8n_status,
                 started_at, completed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (task_id, project_id, request_id, mode, task_status,
                  json.dumps(plan, ensure_ascii=False), fingerprint(plan), model, version,
                  len(rows) - len(pending), trigger_source, effective_n8n_status,
                  started_at, completed_at, timestamp, timestamp))
            for row, route in pending:
                record = record_fields(row)
                db.execute("""
                    INSERT INTO screening_task_items
                    (item_id, task_id, project_id, record_id, report_id, route, status, title_snapshot,
                     abstract_snapshot, input_fingerprint, record_fingerprint, max_attempts, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (uuid4().hex, task_id, project_id, row["id"], row.get("reportId", ""), route,
                      "queued" if route == "screen" else route, record["title"], record["abstractText"],
                      fingerprint({"plan": plan, **record}), record_fingerprint(row),
                      self.max_attempts, timestamp, timestamp))
            task = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            return 201, task_response(db, task)

    def find_by_request(self, project_id, request_id, mode):
        require_id(project_id)
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ApiError(400, "请提供有效的 requestId。")
        with self.transaction() as db:
            existing = db.execute(
                "SELECT * FROM screening_tasks WHERE project_id=? AND request_id=?",
                (project_id, request_id),
            ).fetchone()
            if not existing:
                return None
            if existing["mode"] != mode:
                raise ApiError(409, "相同请求 ID 已用于另一模式。", "IDEMPOTENCY_CONFLICT")
            body = task_response(db, existing)
            body["n8nStatus"] = existing["n8n_status"]
            return body

    def find_recent_active(self, project_id, mode, within_seconds=10):
        require_id(project_id)
        cutoff = datetime.now(timezone.utc).timestamp() - within_seconds
        with self.transaction() as db:
            rows = db.execute("""
                SELECT * FROM screening_tasks
                WHERE project_id=? AND mode=? AND status IN ('queued', 'running') AND cancel_requested=0
                ORDER BY created_at DESC, rowid DESC LIMIT 5
            """, (project_id, mode)).fetchall()
            for row in rows:
                try:
                    created_ts = datetime.fromisoformat(row["created_at"]).timestamp()
                except ValueError:
                    continue
                if created_ts >= cutoff:
                    body = task_response(db, row)
                    body["n8nStatus"] = row["n8n_status"]
                    return body
        return None

    def preflight(self, project_id, mode, workflow_status_dict):
        require_id(project_id)
        if mode not in ("mock", "live"):
            raise ApiError(400, "mode 须为 mock 或 live。")
        with self.transaction() as db:
            row = db.execute(
                "SELECT title, revision, payload FROM projects WHERE id=?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise ApiError(404, "找不到该项目。")
            title, revision, payload = row["title"], row["revision"], json.loads(row["payload"])
            plan = plan_fields(payload)
            plan_ready = _plan_ready(plan)
            records = payload.get("screening", [])
            pending = [(item, route_for(item)) for item in records if is_pending(item)]
            screenable_rows = [item for item, route in pending if route == "screen"]
            needs_abstract = sum(1 for _, route in pending if route == "needs_abstract")
            fulltext_review = sum(1 for _, route in pending if route == "fulltext_review")
            skipped = len(records) - len(pending)

            llm_configured = True
            model = None
            version = "screening_v1"
            try:
                model, version = self.model_info(mode)
            except ApiError as exc:
                if mode == "live":
                    llm_configured = False
                elif exc.code != "LLM_NOT_CONFIGURED":
                    llm_configured = False
            except Exception:
                if mode == "live":
                    llm_configured = False

            cached_count = 0
            if model and screenable_rows:
                keys = [
                    fingerprint({
                        "projectId": project_id,
                        "plan": plan,
                        **record_fields(item),
                        "mode": mode,
                        "model": model,
                        "promptVersion": version,
                    })
                    for item in screenable_rows
                ]
                unique_keys = list(set(keys))
                placeholders = ",".join("?" for _ in unique_keys)
                hit_keys = {
                    r[0] for r in db.execute(
                        f"SELECT cache_key FROM screening_cache WHERE cache_key IN ({placeholders})",
                        unique_keys,
                    )
                }
                cached_count = sum(1 for key in keys if key in hit_keys)

        screenable = len(screenable_rows)
        estimated_calls = 0 if mode == "mock" else max(0, screenable - cached_count)
        blockers = []
        if screenable > 0 and not plan_ready:
            blockers.append("研究方案不完整")
        if mode == "live" and not llm_configured:
            blockers.append("live 未配置")
        if screenable > 0:
            if not workflow_status_dict.get("n8nReachable"):
                blockers.append("n8n 服务未启动")
            if not workflow_status_dict.get("webhookConfigured"):
                err_code = workflow_status_dict.get("errorCode")
                if err_code == "INVALID_WEBHOOK_HOST":
                    blockers.append("Webhook 地址仅允许本机回环地址")
                elif err_code == "N8N_TOKEN_MISSING":
                    blockers.append("缺少 Webhook 鉴权令牌")
                else:
                    blockers.append("n8n Webhook 未配置")

        return {
            "projectId": project_id,
            "projectTitle": title,
            "revision": revision,
            "mode": mode,
            "model": model,
            "promptVersion": version,
            "plan": plan,
            "planReady": plan_ready,
            "counts": {
                "totalRecords": len(records),
                "pending": len(pending),
                "screenable": screenable,
                "needsAbstract": needs_abstract,
                "fulltextReview": fulltext_review,
                "skipped": skipped,
            },
            "estimatedApiCalls": estimated_calls,
            "cachedCount": cached_count,
            "dataScope": DATA_SCOPE,
            "llmConfigured": llm_configured,
            "workflowStatus": workflow_status_dict,
            "canStart": len(blockers) == 0,
            "blockers": blockers,
        }

    def mark_trigger_result(self, task_id, *, ok, error_code=None, error=None):
        with self.transaction(write=True) as db:
            task = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                return None
            timestamp = now()
            if ok:
                db.execute("""
                    UPDATE screening_tasks
                    SET n8n_status='triggered', workflow_error_code=NULL, workflow_error=NULL, updated_at=?
                    WHERE task_id=?
                """, (timestamp, task_id))
            else:
                code = error_code or "N8N_UNAVAILABLE"
                message = error or "触发 n8n Webhook 失败。"
                db.execute("""
                    UPDATE screening_tasks
                    SET n8n_status='failed', workflow_error_code=?, workflow_error=?, updated_at=?
                    WHERE task_id=?
                """, (code, message, timestamp, task_id))
                db.execute("""
                    UPDATE screening_task_items
                    SET status='failed', error_code='N8N_UNAVAILABLE', error_message=?,
                        lease_until=NULL, updated_at=?
                    WHERE task_id=? AND route='screen' AND status='queued'
                """, (message, timestamp, task_id))
                refresh_task(db, task_id, timestamp)
            updated = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            return task_summary(db, updated)

    def cancel(self, task_id):
        require_id(task_id)
        with self.transaction(write=True) as db:
            task = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                raise ApiError(404, "找不到该任务。")
            if task["status"] in TERMINAL_TASK_STATUSES:
                raise ApiError(409, "当前任务已结束或已取消，无法取消。", "INVALID_STATE")
            timestamp = now()
            db.execute(
                "UPDATE screening_tasks SET cancel_requested=1, updated_at=? WHERE task_id=?",
                (timestamp, task_id),
            )
            db.execute("""
                UPDATE screening_task_items
                SET status='cancelled', error_code='TASK_CANCELLED', error_message=?,
                    lease_until=NULL, updated_at=?
                WHERE task_id=? AND route='screen' AND status='queued'
            """, (ITEM_ERRORS["TASK_CANCELLED"], timestamp, task_id))
            refresh_task(db, task_id, timestamp)
            updated = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            return task_response(db, updated, detail=True)

    def assert_retryable_failed(self, task_id):
        require_id(task_id)
        with self.transaction() as db:
            task = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                raise ApiError(404, "找不到该任务。")
            rows = db.execute("""
                SELECT attempt_count FROM screening_task_items
                WHERE task_id=? AND route='screen' AND status='failed'
            """, (task_id,)).fetchall()
            if not rows:
                raise ApiError(409, "当前任务没有可重试的失败条目。", "NO_FAILED_ITEMS")
            if all(row["attempt_count"] >= MAX_RETRY_ATTEMPTS for row in rows):
                raise ApiError(409, f"失败条目已达最大重试上限（{MAX_RETRY_ATTEMPTS} 次）。", "MAX_ATTEMPTS_EXCEEDED")
            return {"taskId": task["task_id"], "projectId": task["project_id"], "mode": task["mode"]}

    def prepare_retry_failed(self, task_id):
        require_id(task_id)
        with self.transaction(write=True) as db:
            task = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                raise ApiError(404, "找不到该任务。")
            failed_items = db.execute("""
                SELECT item_id, attempt_count, max_attempts FROM screening_task_items
                WHERE task_id=? AND route='screen' AND status='failed'
            """, (task_id,)).fetchall()
            if not failed_items:
                raise ApiError(409, "当前任务没有可重试的失败条目。", "NO_FAILED_ITEMS")
            timestamp = now()
            retried = 0
            for item in failed_items:
                if item["attempt_count"] >= MAX_RETRY_ATTEMPTS:
                    continue
                next_max = item["max_attempts"]
                if item["attempt_count"] >= next_max:
                    next_max = min(item["attempt_count"] + 1, MAX_RETRY_ATTEMPTS)
                db.execute("""
                    UPDATE screening_task_items
                    SET status='queued', max_attempts=?, error_code=NULL, error_message=NULL,
                        lease_until=NULL, updated_at=?
                    WHERE item_id=?
                """, (next_max, timestamp, item["item_id"]))
                retried += 1
            if retried == 0:
                raise ApiError(409, f"失败条目已达最大重试上限（{MAX_RETRY_ATTEMPTS} 次）。", "MAX_ATTEMPTS_EXCEEDED")
            db.execute("""
                UPDATE screening_tasks
                SET cancel_requested=0, n8n_status='triggering', workflow_error_code=NULL,
                    workflow_error=NULL, completed_at=NULL, updated_at=?
                WHERE task_id=?
            """, (timestamp, task_id))
            refresh_task(db, task_id, timestamp)
            updated = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            return task_response(db, updated, detail=True)

    def export_task(self, task_id, fmt="csv"):
        if fmt not in ("csv", "json"):
            raise ApiError(400, "导出格式须为 csv 或 json。")
        data = self.detail(task_id)
        rows = []
        for item in data["items"]:
            suggestion = item.get("suggestion") or {}
            review = suggestion.get("review") or {}
            rows.append({
                "reportId": item["reportId"],
                "title": item["title"],
                "route": item["route"],
                "status": item["status"],
                "ai_decision": suggestion.get("decision", ""),
                "ai_reason": suggestion.get("reason", ""),
                "ai_quote": suggestion.get("quote", ""),
                "missing_info": "; ".join(suggestion.get("missingInfo", [])) if suggestion else "",
                "model": suggestion.get("model", ""),
                "mode": suggestion.get("mode", data["mode"]),
                "prompt_version": suggestion.get("promptVersion", data["promptVersion"]),
                "cache_hit": item["cacheHit"],
                "latency_ms": item["latencyMs"],
                "review_status": suggestion.get("reviewStatus", ""),
                "reviewer": review.get("reviewer", ""),
                "review_decision": review.get("newDecision", ""),
                "review_comment": review.get("comment", ""),
                "reviewed_at": review.get("createdAt", ""),
            })
        if fmt == "json":
            payload = {
                "taskId": data["taskId"],
                "projectId": data["projectId"],
                "mode": data["mode"],
                "model": data["model"],
                "promptVersion": data["promptVersion"],
                "status": data["status"],
                "counts": data["counts"],
                "exportedAt": now(),
                "items": rows,
            }
            return (
                "application/json; charset=utf-8",
                f"researchflow-task-{task_id[:8]}.json",
                json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            )
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: csv_safe(row[key]) for key in CSV_COLUMNS})
        return (
            "text/csv; charset=utf-8",
            f"researchflow-task-{task_id[:8]}.csv",
            buffer.getvalue().encode("utf-8-sig"),
        )

    def list_tasks(self, project_id):
        require_id(project_id)
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            tasks = db.execute("""
                SELECT * FROM screening_tasks WHERE project_id=? ORDER BY created_at DESC, rowid DESC
            """, (project_id,))
            return {"tasks": [task_summary(db, task) for task in tasks]}

    def detail(self, task_id):
        require_id(task_id)
        with self.transaction() as db:
            task = db.execute("SELECT * FROM screening_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                raise ApiError(404, "找不到该任务。")
            return task_response(db, task, detail=True)

    def _claim(self, task_id, item_id):
        with self.transaction(write=True) as db:
            item = db.execute("""
                SELECT i.*, t.mode, t.plan_snapshot, t.prompt_version, t.cancel_requested
                FROM screening_task_items i
                JOIN screening_tasks t ON i.task_id=t.task_id WHERE i.task_id=? AND i.item_id=?
            """, (task_id, item_id)).fetchone()
            if not item:
                raise ApiError(404, "找不到该任务条目。")
            if item["route"] != "screen" or item["status"] in ("suggested", "cancelled"):
                return item
            if item["cancel_requested"]:
                if item["status"] == "queued":
                    timestamp = now()
                    db.execute("""
                        UPDATE screening_task_items
                        SET status='cancelled', error_code='TASK_CANCELLED', error_message=?,
                            lease_until=NULL, updated_at=?
                        WHERE item_id=?
                    """, (ITEM_ERRORS["TASK_CANCELLED"], timestamp, item_id))
                    refresh_task(db, task_id, timestamp)
                    return {**item, "status": "cancelled", "error_code": "TASK_CANCELLED",
                            "error_message": ITEM_ERRORS["TASK_CANCELLED"]}
                return item
            if not item["abstract_snapshot"].strip():
                raise ApiError(422, ITEM_ERRORS["EMPTY_ABSTRACT"], "EMPTY_ABSTRACT")
            running = item["status"] == "running"
            if running and item["lease_until"] > time.time():
                raise ApiError(409, "该条目正在处理。", "ITEM_BUSY")
            timestamp = now()
            if item["attempt_count"] < item["max_attempts"]:
                db.execute("""
                    UPDATE screening_task_items SET status='running', attempt_count=attempt_count+1,
                        lease_until=?, error_code=NULL, error_message=NULL, updated_at=? WHERE item_id=?
                """, (time.time() + self.lease_seconds, timestamp, item_id))
                refresh_task(db, task_id, timestamp)
                return {**item, "status": "running", "attempt_count": item["attempt_count"] + 1}
            if running:
                # A crash on the last attempt must not leave the task running forever.
                db.execute("""
                    UPDATE screening_task_items SET status='failed', lease_until=NULL,
                        error_code='LLM_TIMEOUT', error_message=?, updated_at=? WHERE item_id=?
                """, (ITEM_ERRORS["LLM_TIMEOUT"], timestamp, item_id))
                refresh_task(db, task_id, timestamp)
        raise ApiError(409, "已达最大尝试次数。", "MAX_ATTEMPTS_EXCEEDED")

    def _screen(self, item):
        mode = item["mode"]
        plan = json.loads(item["plan_snapshot"])
        record = {"title": item["title_snapshot"], "abstractText": item["abstract_snapshot"]}
        model, version = self.model_info(mode, prompt_version=item["prompt_version"])
        inputs = {"projectId": item["project_id"], "plan": plan, **record, "mode": mode}
        # Legacy callables can return a custom prompt name without accepting a version argument.
        cache_version = version
        if self.screener is not None and self.prompt_version_fn is None and not accepts_prompt_version(self.screener):
            cache_version = self._injected_info.get((mode, version), (model, version))[1]
        key = fingerprint({**inputs, "model": model, "promptVersion": cache_version})
        with self.transaction() as db:
            cached = db.execute("SELECT result_json FROM screening_cache WHERE cache_key=?", (key,)).fetchone()
        meta = None
        if cached:
            result = json.loads(cached["result_json"])
        else:
            screen_one = self.screener
            if screen_one is None:
                adapter = import_module("workbench.services.screening")
                screen_one = getattr(adapter, "screen_one_with_meta", None) or adapter.screen_one
            kwargs = {"plan": plan.copy(), "record": record.copy(), "mode": mode}
            if accepts_prompt_version(screen_one):
                kwargs["prompt_version"] = version
            result = screen_one(**kwargs)
            if isinstance(result, tuple) and len(result) == 2:
                result, meta = result
        result = validate_result(result, item["abstract_snapshot"])
        # If the adapter changed configuration during inference, cache only under the actual identity.
        key = fingerprint({**inputs, "model": result["model"], "promptVersion": result["promptVersion"]})
        latency, usage = screening_metrics(meta)
        return result, key, cached is not None, latency, usage

    def process(self, task_id, item_id):
        item = self._claim(require_id(task_id), require_id(item_id))
        if item["status"] != "running":
            return process_result(item)

        # There is no open transaction during inference. Only allowlisted error codes cross this boundary.
        try:
            result, key, cache_hit, latency, usage = self._screen(item)
        except Exception as exc:
            code = "LLM_TIMEOUT" if isinstance(exc, TimeoutError) else getattr(exc, "code", None)
            if isinstance(exc, ImportError):
                code = "LLM_UNAVAILABLE"
            if not isinstance(code, str) or code not in ITEM_ERRORS:
                code = "INTERNAL_ERROR"
            return self._finish(item, error=code)
        return self._finish(item, result=result, key=key, cache_hit=cache_hit, latency=latency, usage=usage)

    def _finish(self, item, *, result=None, key=None, error=None, cache_hit=False, latency=None, usage=None):
        with self.transaction(write=True) as db:
            item_id, task_id = item["item_id"], item["task_id"]
            current = db.execute("SELECT * FROM screening_task_items WHERE item_id=?", (item_id,)).fetchone()
            # Attempt numbers fence off late results after lease recovery, including late failures.
            if current["status"] != "running" or current["attempt_count"] != item["attempt_count"]:
                if current["status"] == "running":
                    raise ApiError(409, "该条目已由其他请求重新领取。", "ITEM_BUSY")
                return process_result(current)
            timestamp, suggestion_id = now(), None
            if result is not None:
                suggestion_id = uuid4().hex
                db.execute("""
                    INSERT INTO screening_cache
                    (cache_key, project_id, mode, model, prompt_version, result_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(cache_key) DO NOTHING
                """, (key, item["project_id"], item["mode"], result["model"], result["promptVersion"],
                      json.dumps(result, ensure_ascii=False), timestamp))
                db.execute("""
                    INSERT INTO screening_suggestions
                    (suggestion_id, task_id, item_id, project_id, record_id, report_id, decision, reason,
                     quote, missing_info, model, mode, prompt_version, cache_key, record_fingerprint,
                     created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (suggestion_id, task_id, item_id, item["project_id"], item["record_id"], item["report_id"],
                      result["decision"], result["reason"], result["quote"],
                      json.dumps(result["missingInfo"], ensure_ascii=False), result["model"], item["mode"],
                      result["promptVersion"], key, item["record_fingerprint"], timestamp, timestamp))
            status = "failed" if error else "suggested"
            db.execute("""
                UPDATE screening_task_items SET status=?, suggestion_id=?, error_code=?, error_message=?,
                    cache_hit=?, latency_ms=?, usage_json=?, lease_until=NULL, updated_at=? WHERE item_id=?
            """, (status, suggestion_id, error, ITEM_ERRORS.get(error), cache_hit, latency,
                  json.dumps(usage) if usage is not None else None, timestamp, item_id))
            refresh_task(db, task_id, timestamp)
            updated = db.execute("SELECT * FROM screening_task_items WHERE item_id=?", (item_id,)).fetchone()
        if result is not None and self.screener is not None:
            # A bare injected callable may first identify its model and prompt in the response.
            self._injected_info[item["mode"], item["prompt_version"]] = (result["model"], result["promptVersion"])
        return process_result(updated)

    def review(self, suggestion_id, data):
        require_id(suggestion_id)
        project_id = require_id(data.get("projectId"))
        revision, action = data.get("revision"), data.get("action")
        reviewer, comment = data.get("reviewer"), data.get("comment", "")
        if type(revision) is not int or not isinstance(action, str) or action not in REVIEW_STATUSES:
            raise ApiError(400, "请提供项目版本和有效的复核操作。")
        if not isinstance(reviewer, str) or not reviewer.strip() or len(reviewer.strip()) > 64 or not isinstance(comment, str) or len(comment) > 500:
            raise ApiError(400, "请填写复核人姓名（1–64 字），复核说明须为不超过 500 字的文本。")
        if action == "modify" and data.get("decision") not in DECISIONS:
            raise ApiError(400, "改判须提供有效的摘要决定。")

        with self.transaction(write=True) as db:
            suggestion = db.execute("""
                SELECT s.*, t.plan_fingerprint FROM screening_suggestions s
                JOIN screening_tasks t ON t.task_id=s.task_id WHERE s.suggestion_id=?
            """, (suggestion_id,)).fetchone()
            if not suggestion:
                raise ApiError(404, "找不到该建议。")
            if suggestion["project_id"] != project_id:
                raise ApiError(409, "该建议不属于当前项目。", "PROJECT_MISMATCH")
            if suggestion["review_status"] != "pending":
                raise ApiError(409, "该建议已复核。", "ALREADY_REVIEWED")
            current, payload = project(db, project_id)
            if revision != current:
                raise ApiError(409, "项目版本已变化，请刷新后再复核。", "REVISION_CONFLICT")
            row = next((r for r in payload.get("screening", []) if r["id"] == suggestion["record_id"]), None)
            if row is None:
                raise ApiError(409, "原文献记录已不存在。", "RECORD_CHANGED")
            if not is_pending(row) or row.get("abstractDecision") == "纳入":
                raise ApiError(409, "该文献已有摘要或全文结论。", "ALREADY_DECIDED")
            if (record_fingerprint(row) != suggestion["record_fingerprint"]
                    or fingerprint(plan_fields(payload)) != suggestion["plan_fingerprint"]):
                raise ApiError(409, "文献或方案已变化，请重新初筛。", "INPUT_CHANGED")

            previous = row.get("abstractDecision", "")
            decision, after = previous, revision
            timestamp, review_id = now(), uuid4().hex
            if action != "dismiss":
                decision = data.get("decision", suggestion["decision"])
                if action == "accept" and decision != suggestion["decision"]:
                    raise ApiError(400, "采纳时的摘要决定必须与建议一致。")
                row["abstractDecision"] = decision
                after += 1
                db.execute("UPDATE projects SET payload=?, revision=?, updated=? WHERE id=?",
                           (json.dumps(payload, ensure_ascii=False), after, timestamp, project_id))

            status = REVIEW_STATUSES[action]
            db.execute("UPDATE screening_suggestions SET review_status=?, updated_at=? WHERE suggestion_id=?",
                       (status, timestamp, suggestion_id))
            db.execute("""
                INSERT INTO screening_reviews
                (review_id, suggestion_id, project_id, record_id, action, previous_decision, new_decision,
                 reviewer, comment, project_revision_before, project_revision_after, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (review_id, suggestion_id, project_id, row["id"], action, previous, decision,
                  reviewer.strip(), comment, revision, after, timestamp))
            db.execute("UPDATE screening_tasks SET updated_at=? WHERE task_id=?", (timestamp, suggestion["task_id"]))
            return {"reviewId": review_id, "reviewStatus": status, "revision": after, "abstractDecision": decision}
