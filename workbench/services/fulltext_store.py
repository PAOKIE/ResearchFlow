"""P4 durable storage for Zotero bindings, full-text matching and batch jobs.

Seven additive SQLite tables live in the same ``projects.sqlite3`` database as
the workbench.  Migration is idempotent (``CREATE TABLE/INDEX IF NOT EXISTS``
plus additive column repair) and never touches existing project, screening,
extraction or document tables.  Every query is scoped by ``project_id``;
cross-project access raises ``ApiError(404)``.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from workbench.services.tasks import ApiError, REQUEST_ID, fingerprint, now, require_id


TABLES = (
    "zotero_bindings",
    "zotero_item_cache",
    "fulltext_mappings",
    "fulltext_jobs",
    "fulltext_job_items",
    "fulltext_writeback_records",
    "fulltext_schedules",
)

JOB_MODES = ("local", "n8n")
JOB_STATUSES = ("queued", "running", "completed", "partial_success", "failed", "cancelled")
JOB_TERMINAL = frozenset({"completed", "partial_success", "failed", "cancelled"})
ITEM_OVERALL = ("pending", "running", "completed", "manual_required", "failed", "skipped", "cancelled")
ITEM_TERMINAL = frozenset({"completed", "manual_required", "failed", "skipped", "cancelled"})
SOURCES = ("existing_doc", "zotero_local", "direct_url", "openalex", "unpaywall",
           "pmc", "arxiv", "repository", "none")
MATCH_METHODS = ("binding_key", "zotero_uri", "doi", "title_year", "manual", "existing_doc")
MATCH_STATUSES = ("matched", "confirmed", "conflict", "unmatched", "detached")
WRITEBACK_ACTIONS = ("reuse_parent", "create_parent", "upload_attachment", "skip_exists")
WRITEBACK_STATUSES = ("pending", "completed", "conflict", "failed", "skipped")


SCHEMA = """
CREATE TABLE IF NOT EXISTS zotero_bindings (
    project_id TEXT PRIMARY KEY,
    server_id TEXT NOT NULL DEFAULT '',
    library_type TEXT NOT NULL DEFAULT 'user',
    library_id INTEGER NOT NULL DEFAULT 0,
    library_name TEXT NOT NULL DEFAULT '',
    collection_key TEXT NOT NULL DEFAULT '',
    collection_name TEXT NOT NULL DEFAULT '',
    allowed_linked_dirs_json TEXT NOT NULL DEFAULT '[]',
    auto_index INTEGER NOT NULL DEFAULT 1,
    writeback_default INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    last_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS zotero_item_cache (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    server_id TEXT NOT NULL DEFAULT '',
    library_id INTEGER NOT NULL DEFAULT 0,
    collection_key TEXT NOT NULL DEFAULT '',
    item_key TEXT NOT NULL,
    item_version TEXT,
    item_type TEXT,
    title TEXT,
    authors_json TEXT NOT NULL DEFAULT '[]',
    year TEXT,
    doi TEXT,
    doi_norm TEXT NOT NULL DEFAULT '',
    url TEXT,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    local_pdf_status TEXT,
    raw_json TEXT,
    cached_at TEXT NOT NULL,
    UNIQUE(project_id, server_id, library_id, collection_key, item_key)
);
CREATE TABLE IF NOT EXISTS fulltext_mappings (
    mapping_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    screening_row_id TEXT NOT NULL,
    report_id TEXT NOT NULL DEFAULT '',
    server_id TEXT NOT NULL DEFAULT '',
    library_id INTEGER NOT NULL DEFAULT 0,
    item_key TEXT NOT NULL DEFAULT '',
    attachment_key TEXT NOT NULL DEFAULT '',
    document_id TEXT,
    match_method TEXT NOT NULL DEFAULT 'manual',
    match_status TEXT NOT NULL DEFAULT 'unmatched',
    confidence REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    manual_confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, screening_row_id, item_key)
);
CREATE TABLE IF NOT EXISTS fulltext_jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    project_version INTEGER,
    request_id TEXT,
    mode TEXT NOT NULL DEFAULT 'local',
    status TEXT NOT NULL DEFAULT 'queued',
    options_json TEXT NOT NULL DEFAULT '{}',
    selected_row_ids_json TEXT NOT NULL DEFAULT '[]',
    total_items INTEGER NOT NULL DEFAULT 0,
    processed_items INTEGER NOT NULL DEFAULT 0,
    succeeded_items INTEGER NOT NULL DEFAULT 0,
    failed_items INTEGER NOT NULL DEFAULT 0,
    manual_required_items INTEGER NOT NULL DEFAULT 0,
    index_job_id TEXT,
    index_status TEXT NOT NULL DEFAULT 'pending',
    error_code TEXT,
    error_message TEXT,
    cancelled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, request_id)
);
CREATE TABLE IF NOT EXISTS fulltext_job_items (
    item_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    screening_row_id TEXT NOT NULL,
    report_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    doi TEXT NOT NULL DEFAULT '',
    row_version TEXT,
    zotero_item_key TEXT,
    attachment_key TEXT,
    document_id TEXT,
    source TEXT NOT NULL DEFAULT 'none',
    download_status TEXT NOT NULL DEFAULT 'pending',
    ingest_status TEXT NOT NULL DEFAULT 'pending',
    link_status TEXT NOT NULL DEFAULT 'pending',
    index_status TEXT NOT NULL DEFAULT 'pending',
    writeback_status TEXT NOT NULL DEFAULT 'pending',
    overall_status TEXT NOT NULL DEFAULT 'pending',
    needs_ocr INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    manual_url TEXT,
    error_code TEXT,
    error_message TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, screening_row_id)
);
CREATE TABLE IF NOT EXISTS fulltext_writeback_records (
    record_id TEXT PRIMARY KEY,
    job_id TEXT,
    project_id TEXT NOT NULL,
    screening_row_id TEXT,
    document_id TEXT,
    server_id TEXT NOT NULL DEFAULT '',
    library_id INTEGER NOT NULL DEFAULT 0,
    collection_key TEXT NOT NULL DEFAULT '',
    target_collection_key TEXT NOT NULL DEFAULT '',
    parent_item_key TEXT,
    attachment_item_key TEXT,
    action TEXT NOT NULL DEFAULT 'upload_attachment',
    upload_key TEXT,
    md5 TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error_code TEXT,
    error_message TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fulltext_schedules (
    schedule_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    collection_key TEXT NOT NULL DEFAULT '',
    interval_minutes INTEGER NOT NULL DEFAULT 1440,
    interval_seconds REAL,
    mode TEXT NOT NULL DEFAULT 'local',
    local_only INTEGER NOT NULL DEFAULT 1,
    check_local INTEGER NOT NULL DEFAULT 1,
    allow_oa_download INTEGER NOT NULL DEFAULT 0,
    allow_writeback INTEGER NOT NULL DEFAULT 0,
    auto_index INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    last_job_id TEXT,
    last_status TEXT,
    last_error TEXT,
    next_run_at TEXT,
    running INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS zotero_bindings_project ON zotero_bindings(project_id);
CREATE INDEX IF NOT EXISTS zotero_item_cache_project
    ON zotero_item_cache(project_id, server_id, library_id, collection_key);
CREATE INDEX IF NOT EXISTS zotero_item_cache_doi ON zotero_item_cache(project_id, doi_norm);
CREATE INDEX IF NOT EXISTS fulltext_mappings_project
    ON fulltext_mappings(project_id, screening_row_id);
CREATE INDEX IF NOT EXISTS fulltext_mappings_document ON fulltext_mappings(project_id, document_id);
CREATE INDEX IF NOT EXISTS fulltext_mappings_item ON fulltext_mappings(project_id, item_key);
CREATE INDEX IF NOT EXISTS fulltext_jobs_project ON fulltext_jobs(project_id, status);
CREATE INDEX IF NOT EXISTS fulltext_jobs_request ON fulltext_jobs(project_id, request_id);
CREATE INDEX IF NOT EXISTS fulltext_job_items_project ON fulltext_job_items(project_id, job_id);
CREATE INDEX IF NOT EXISTS fulltext_job_items_status ON fulltext_job_items(job_id, overall_status);
CREATE INDEX IF NOT EXISTS fulltext_job_items_row ON fulltext_job_items(project_id, screening_row_id);
CREATE INDEX IF NOT EXISTS fulltext_writeback_project ON fulltext_writeback_records(project_id, job_id);
CREATE INDEX IF NOT EXISTS fulltext_writeback_document
    ON fulltext_writeback_records(project_id, document_id);
CREATE INDEX IF NOT EXISTS fulltext_writeback_row
    ON fulltext_writeback_records(project_id, screening_row_id);
CREATE INDEX IF NOT EXISTS fulltext_schedules_project ON fulltext_schedules(project_id, enabled);
CREATE INDEX IF NOT EXISTS fulltext_schedules_due ON fulltext_schedules(enabled, running, next_run_at);
"""


def _dumps(value):
    return json.dumps(value if value is not None else [], ensure_ascii=False, sort_keys=True)


def _loads(text, default):
    try:
        value = json.loads(text) if text else default
        return value if value is not None else default
    except (TypeError, ValueError):
        return default


def _bool_int(value, default=0):
    if value is None:
        return int(bool(default))
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(bool(value))
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return 1
        if text in ("0", "false", "no", "off", ""):
            return 0
    return int(bool(value))


def _parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _after(minutes, base=None):
    base = _parse_time(base) or datetime.now(timezone.utc)
    return (base + timedelta(minutes=max(1, int(minutes)))).isoformat(timespec="seconds")


def _first(data, *keys, default=None):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _require_project(project_id):
    return require_id(project_id)


def _require_job(db, job_id, project_id):
    if not isinstance(job_id, str) or not job_id:
        raise ApiError(404, "找不到该全文任务。", "JOB_NOT_FOUND")
    row = db.execute("SELECT * FROM fulltext_jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        raise ApiError(404, "找不到该全文任务。", "JOB_NOT_FOUND")
    if row["project_id"] != project_id:
        raise ApiError(404, "找不到该全文任务。", "JOB_NOT_FOUND")
    return row


def _job_item_view(row):
    return {
        "itemId": row["item_id"],
        "jobId": row["job_id"],
        "projectId": row["project_id"],
        "screeningRowId": row["screening_row_id"],
        "reportId": row["report_id"],
        "title": row["title"],
        "doi": row["doi"],
        "rowVersion": row["row_version"],
        "zoteroItemKey": row["zotero_item_key"],
        "attachmentKey": row["attachment_key"],
        "documentId": row["document_id"],
        "source": row["source"],
        "downloadStatus": row["download_status"],
        "ingestStatus": row["ingest_status"],
        "linkStatus": row["link_status"],
        "indexStatus": row["index_status"],
        "writebackStatus": row["writeback_status"],
        "overallStatus": row["overall_status"],
        "needsOcr": bool(row["needs_ocr"]),
        "attempts": int(row["attempts"] or 0),
        "reason": row["reason"],
        "manualUrl": row["manual_url"],
        "errorCode": row["error_code"],
        "errorMessage": row["error_message"],
        "updatedAt": row["updated_at"],
    }


def _item_counts(db, job_id):
    counts = {
        "total": 0, "pending": 0, "running": 0, "completed": 0,
        "manual_required": 0, "failed": 0, "skipped": 0, "cancelled": 0,
    }
    for row in db.execute(
        "SELECT overall_status, COUNT(*) AS c FROM fulltext_job_items WHERE job_id=? GROUP BY overall_status",
        (job_id,),
    ).fetchall():
        status = row["overall_status"]
        count = int(row["c"])
        counts[status] = count
        counts["total"] += count
    return counts


def _job_view(db, row, *, include_items=False):
    raw_options = _loads(row["options_json"], {})
    if not isinstance(raw_options, dict):
        raw_options = {}
    index_skip_reason = raw_options.get("_indexSkipReason")
    options = {
        key: value for key, value in raw_options.items()
        if not str(key).startswith("_")
    }
    # Always echo the complete option snapshot (older jobs stored partial sets).
    for key, default in (
        ("checkLocal", True), ("localOnly", False), ("allowOaDownload", True),
        ("autoIndex", True), ("writebackEnabled", False), ("includeExcluded", False),
    ):
        options.setdefault(key, default)
    if options.get("localOnly"):
        options["allowOaDownload"] = False
    counts = _item_counts(db, row["job_id"])
    view = {
        "jobId": row["job_id"],
        "projectId": row["project_id"],
        "projectVersion": row["project_version"],
        "requestId": row["request_id"],
        "mode": row["mode"],
        "status": row["status"],
        "options": options,
        "selectedRowIds": _loads(row["selected_row_ids_json"], []),
        "totalItems": int(row["total_items"] or 0),
        "processedItems": int(row["processed_items"] or 0),
        "succeededItems": int(row["succeeded_items"] or 0),
        "failedItems": int(row["failed_items"] or 0),
        "manualRequiredItems": int(row["manual_required_items"] or 0),
        "cancelledItems": counts.get("cancelled", 0),
        "skippedItems": counts.get("skipped", 0),
        "pendingItems": counts.get("pending", 0) + counts.get("running", 0),
        "indexJobId": row["index_job_id"],
        "indexStatus": row["index_status"],
        "indexSkipReason": index_skip_reason,
        "indexScope": "project_incremental" if row["index_status"] not in ("skipped", "pending", None) else None,
        "errorCode": row["error_code"],
        "errorMessage": row["error_message"],
        "cancelled": bool(row["cancelled"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "counts": counts,
        "executionPath": row["mode"] if row["mode"] in JOB_MODES else "local",
    }
    if include_items:
        items = db.execute(
            "SELECT * FROM fulltext_job_items WHERE job_id=? AND project_id=? ORDER BY rowid",
            (row["job_id"], row["project_id"]),
        ).fetchall()
        view["items"] = [_job_item_view(item) for item in items]
    return view


def _binding_view(row):
    if row is None:
        return None
    return {
        "projectId": row["project_id"],
        "serverId": row["server_id"],
        "libraryType": row["library_type"],
        "libraryId": row["library_id"],
        "libraryName": row["library_name"],
        "collectionKey": row["collection_key"],
        "collectionName": row["collection_name"],
        "allowedLinkedDirs": _loads(row["allowed_linked_dirs_json"], []),
        "autoIndex": bool(row["auto_index"]),
        "writebackDefault": bool(row["writeback_default"]),
        "status": row["status"],
        "lastCheckedAt": row["last_checked_at"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _mapping_view(row):
    if row is None:
        return None
    return {
        "mappingId": row["mapping_id"],
        "projectId": row["project_id"],
        "screeningRowId": row["screening_row_id"],
        "reportId": row["report_id"],
        "serverId": row["server_id"],
        "libraryId": row["library_id"],
        "itemKey": row["item_key"],
        "attachmentKey": row["attachment_key"],
        "documentId": row["document_id"],
        "matchMethod": row["match_method"],
        "matchStatus": row["match_status"],
        "confidence": float(row["confidence"] or 0),
        "reason": row["reason"],
        "manualConfirmed": bool(row["manual_confirmed"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _cache_view(row):
    return {
        "id": row["id"],
        "projectId": row["project_id"],
        "serverId": row["server_id"],
        "libraryId": row["library_id"],
        "collectionKey": row["collection_key"],
        "itemKey": row["item_key"],
        "itemVersion": row["item_version"],
        "itemType": row["item_type"],
        "title": row["title"],
        "authors": _loads(row["authors_json"], []),
        "year": row["year"],
        "doi": row["doi"],
        "doiNorm": row["doi_norm"],
        "url": row["url"],
        "attachments": _loads(row["attachments_json"], []),
        "localPdfStatus": row["local_pdf_status"],
        "raw": _loads(row["raw_json"], {}),
        "cachedAt": row["cached_at"],
    }


def _record_view(row):
    if row is None:
        return None
    return {
        "recordId": row["record_id"],
        "jobId": row["job_id"],
        "projectId": row["project_id"],
        "screeningRowId": row["screening_row_id"],
        "documentId": row["document_id"],
        "serverId": row["server_id"],
        "libraryId": row["library_id"],
        "collectionKey": row["collection_key"],
        "targetCollectionKey": row["target_collection_key"],
        "parentItemKey": row["parent_item_key"],
        "attachmentItemKey": row["attachment_item_key"],
        "action": row["action"],
        "uploadKey": row["upload_key"],
        "md5": row["md5"],
        "status": row["status"],
        "errorCode": row["error_code"],
        "errorMessage": row["error_message"],
        "updatedAt": row["updated_at"],
    }


def _schedule_view(row):
    if row is None:
        return None
    return {
        "scheduleId": row["schedule_id"],
        "projectId": row["project_id"],
        "enabled": bool(row["enabled"]),
        "collectionKey": row["collection_key"],
        "intervalMinutes": int(row["interval_minutes"] or 1440),
        "intervalSeconds": (float(row["interval_seconds"])
                            if row["interval_seconds"] is not None else None),
        "mode": row["mode"] or "local",
        "localOnly": bool(row["local_only"]),
        "checkLocal": bool(row["check_local"]),
        "allowOaDownload": bool(row["allow_oa_download"]),
        "allowWriteback": bool(row["allow_writeback"]),
        "autoIndex": bool(row["auto_index"]),
        "lastRunAt": row["last_run_at"],
        "lastJobId": row["last_job_id"],
        "lastStatus": row["last_status"],
        "lastError": row["last_error"],
        "nextRunAt": row["next_run_at"],
        "running": bool(row["running"]),
        "updatedAt": row["updated_at"],
    }


def _cache_local_pdf_status(item, attachments):
    explicit = _first(item, "localPdfStatus", "local_pdf_status")
    if explicit:
        return explicit
    keys = ("localPdfStatus", "local_pdf_status")
    statuses = []
    for attachment in attachments or []:
        if not isinstance(attachment, dict):
            continue
        for key in keys:
            if attachment.get(key):
                statuses.append(str(attachment.get(key)))
                break
    if not statuses:
        # Fall back to checking whether any attachment looks like a PDF.
        has_pdf = False
        for attachment in attachments or []:
            if not isinstance(attachment, dict):
                continue
            content_type = str(attachment.get("contentType") or "").lower()
            filename = str(attachment.get("filename") or attachment.get("title") or "").lower()
            if "pdf" in content_type or filename.endswith(".pdf"):
                has_pdf = True
                break
        return "missing_local" if has_pdf else "none"
    if "available" in statuses or "local" in statuses or "downloaded" in statuses:
        return "available"
    if "linked_external" in statuses or "linked" in statuses:
        return "linked_external"
    if "missing_local" in statuses:
        return "missing_local"
    return statuses[0]


class FulltextStore:
    """Project-scoped storage for the seven P4 additive tables."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            self._ensure_columns(db)

    def connect(self):
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def transaction(self, *, write=False):
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def ensure_schema(self):
        """Idempotently apply the P4 additive schema (safe to call repeatedly)."""
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA)
            self._ensure_columns(db)
        return {"tables": list(TABLES), "version": "p4-v1"}

    def clear_collection_cache(self, project_id):
        _require_project(project_id)
        with self.transaction(write=True) as db:
            count = db.execute(
                "DELETE FROM zotero_item_cache WHERE project_id=?", (project_id,)
            ).rowcount
            return {"projectId": project_id, "cleared": int(count)}

    def _ensure_columns(self, db):
        """Repair additive columns if an older partial P4 schema exists."""
        expected = {
            "zotero_bindings": {
                "server_id": "TEXT NOT NULL DEFAULT ''",
                "library_type": "TEXT NOT NULL DEFAULT 'user'",
                "library_id": "INTEGER NOT NULL DEFAULT 0",
                "library_name": "TEXT NOT NULL DEFAULT ''",
                "collection_key": "TEXT NOT NULL DEFAULT ''",
                "collection_name": "TEXT NOT NULL DEFAULT ''",
                "allowed_linked_dirs_json": "TEXT NOT NULL DEFAULT '[]'",
                "auto_index": "INTEGER NOT NULL DEFAULT 1",
                "writeback_default": "INTEGER NOT NULL DEFAULT 0",
                "status": "TEXT NOT NULL DEFAULT 'active'",
                "last_checked_at": "TEXT",
                "created_at": "TEXT NOT NULL DEFAULT ''",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
            },
            "zotero_item_cache": {
                "server_id": "TEXT NOT NULL DEFAULT ''",
                "library_id": "INTEGER NOT NULL DEFAULT 0",
                "collection_key": "TEXT NOT NULL DEFAULT ''",
                "item_version": "TEXT",
                "item_type": "TEXT",
                "title": "TEXT",
                "authors_json": "TEXT NOT NULL DEFAULT '[]'",
                "year": "TEXT",
                "doi": "TEXT",
                "doi_norm": "TEXT NOT NULL DEFAULT ''",
                "url": "TEXT",
                "attachments_json": "TEXT NOT NULL DEFAULT '[]'",
                "local_pdf_status": "TEXT",
                "raw_json": "TEXT",
                "cached_at": "TEXT NOT NULL DEFAULT ''",
            },
            "fulltext_mappings": {
                "report_id": "TEXT NOT NULL DEFAULT ''",
                "server_id": "TEXT NOT NULL DEFAULT ''",
                "library_id": "INTEGER NOT NULL DEFAULT 0",
                "item_key": "TEXT NOT NULL DEFAULT ''",
                "attachment_key": "TEXT NOT NULL DEFAULT ''",
                "document_id": "TEXT",
                "match_method": "TEXT NOT NULL DEFAULT 'manual'",
                "match_status": "TEXT NOT NULL DEFAULT 'unmatched'",
                "confidence": "REAL NOT NULL DEFAULT 0",
                "reason": "TEXT NOT NULL DEFAULT ''",
                "manual_confirmed": "INTEGER NOT NULL DEFAULT 0",
                "created_at": "TEXT NOT NULL DEFAULT ''",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
            },
            "fulltext_jobs": {
                "project_version": "INTEGER",
                "request_id": "TEXT",
                "mode": "TEXT NOT NULL DEFAULT 'local'",
                "status": "TEXT NOT NULL DEFAULT 'queued'",
                "options_json": "TEXT NOT NULL DEFAULT '{}'",
                "selected_row_ids_json": "TEXT NOT NULL DEFAULT '[]'",
                "total_items": "INTEGER NOT NULL DEFAULT 0",
                "processed_items": "INTEGER NOT NULL DEFAULT 0",
                "succeeded_items": "INTEGER NOT NULL DEFAULT 0",
                "failed_items": "INTEGER NOT NULL DEFAULT 0",
                "manual_required_items": "INTEGER NOT NULL DEFAULT 0",
                "index_job_id": "TEXT",
                "index_status": "TEXT NOT NULL DEFAULT 'pending'",
                "error_code": "TEXT",
                "error_message": "TEXT",
                "cancelled": "INTEGER NOT NULL DEFAULT 0",
                "created_at": "TEXT NOT NULL DEFAULT ''",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
            },
            "fulltext_job_items": {
                "report_id": "TEXT NOT NULL DEFAULT ''",
                "title": "TEXT NOT NULL DEFAULT ''",
                "doi": "TEXT NOT NULL DEFAULT ''",
                "row_version": "TEXT",
                "zotero_item_key": "TEXT",
                "attachment_key": "TEXT",
                "document_id": "TEXT",
                "source": "TEXT NOT NULL DEFAULT 'none'",
                "download_status": "TEXT NOT NULL DEFAULT 'pending'",
                "ingest_status": "TEXT NOT NULL DEFAULT 'pending'",
                "link_status": "TEXT NOT NULL DEFAULT 'pending'",
                "index_status": "TEXT NOT NULL DEFAULT 'pending'",
                "writeback_status": "TEXT NOT NULL DEFAULT 'pending'",
                "overall_status": "TEXT NOT NULL DEFAULT 'pending'",
                "needs_ocr": "INTEGER NOT NULL DEFAULT 0",
                "attempts": "INTEGER NOT NULL DEFAULT 0",
                "reason": "TEXT NOT NULL DEFAULT ''",
                "manual_url": "TEXT",
                "error_code": "TEXT",
                "error_message": "TEXT",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
            },
            "fulltext_writeback_records": {
                "job_id": "TEXT",
                "screening_row_id": "TEXT",
                "document_id": "TEXT",
                "server_id": "TEXT NOT NULL DEFAULT ''",
                "library_id": "INTEGER NOT NULL DEFAULT 0",
                "collection_key": "TEXT NOT NULL DEFAULT ''",
                "target_collection_key": "TEXT NOT NULL DEFAULT ''",
                "parent_item_key": "TEXT",
                "attachment_item_key": "TEXT",
                "action": "TEXT NOT NULL DEFAULT 'upload_attachment'",
                "upload_key": "TEXT",
                "md5": "TEXT",
                "status": "TEXT NOT NULL DEFAULT 'pending'",
                "error_code": "TEXT",
                "error_message": "TEXT",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
            },
            "fulltext_schedules": {
                "enabled": "INTEGER NOT NULL DEFAULT 0",
                "collection_key": "TEXT NOT NULL DEFAULT ''",
                "interval_minutes": "INTEGER NOT NULL DEFAULT 1440",
                "interval_seconds": "REAL",
                "mode": "TEXT NOT NULL DEFAULT 'local'",
                "local_only": "INTEGER NOT NULL DEFAULT 1",
                "check_local": "INTEGER NOT NULL DEFAULT 1",
                "allow_oa_download": "INTEGER NOT NULL DEFAULT 0",
                "allow_writeback": "INTEGER NOT NULL DEFAULT 0",
                "auto_index": "INTEGER NOT NULL DEFAULT 1",
                "last_run_at": "TEXT",
                "last_job_id": "TEXT",
                "last_status": "TEXT",
                "last_error": "TEXT",
                "next_run_at": "TEXT",
                "running": "INTEGER NOT NULL DEFAULT 0",
                "updated_at": "TEXT NOT NULL DEFAULT ''",
            },
        }
        for table, columns in expected.items():
            existing = {
                row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if not existing:
                continue
            for column, definition in columns.items():
                if column not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # ------------------------------------------------------------------
    # Zotero bindings
    # ------------------------------------------------------------------
    def save_binding(self, project_id, data=None, **kwargs):
        _require_project(project_id)
        payload = dict(data or {})
        payload.update(kwargs)
        timestamp = now()
        with self.transaction(write=True) as db:
            existing = db.execute(
                "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
            ).fetchone()
            server_id = _first(payload, "serverId", "server_id",
                               default=existing["server_id"] if existing else "")
            library_type = _first(payload, "libraryType", "library_type",
                                  default=existing["library_type"] if existing else "user")
            library_id = _first(payload, "libraryId", "library_id",
                                default=existing["library_id"] if existing else 0)
            try:
                library_id = int(library_id or 0)
            except (TypeError, ValueError):
                library_id = 0
            library_name = _first(payload, "libraryName", "library_name",
                                  default=existing["library_name"] if existing else "")
            collection_key = _first(payload, "collectionKey", "collection_key",
                                    default=existing["collection_key"] if existing else "")
            collection_name = _first(payload, "collectionName", "collection_name",
                                     default=existing["collection_name"] if existing else "")
            if not str(server_id or "").strip():
                raise ApiError(400, "绑定 Zotero 收藏夹需要 Zotero-Server-ID。", "VALIDATION_ERROR")
            if not str(collection_key or "").strip():
                raise ApiError(400, "请选择要绑定的 Zotero 收藏夹。", "VALIDATION_ERROR")
            allowed_dirs = _first(payload, "allowedLinkedDirs", "allowed_linked_dirs",
                                  "allowedLinkedDirsJson", "allowed_linked_dirs_json",
                                  default=_loads(existing["allowed_linked_dirs_json"], []) if existing else [])
            if isinstance(allowed_dirs, str):
                try:
                    allowed_dirs = json.loads(allowed_dirs)
                    if not isinstance(allowed_dirs, list):
                        allowed_dirs = [allowed_dirs]
                except ValueError:
                    allowed_dirs = [allowed_dirs] if allowed_dirs.strip() else []
            auto_index = _bool_int(_first(payload, "autoIndex", "auto_index",
                                          default=existing["auto_index"] if existing else 1), 1)
            writeback_default = _bool_int(_first(
                payload, "writebackDefault", "writeback_default",
                default=existing["writeback_default"] if existing else 0), 0)
            if "status" in payload:
                status = payload.get("status") or "active"
            elif existing is not None and (
                existing["status"] == "server_changed"
                or (existing["server_id"] and server_id and existing["server_id"] != server_id)
            ):
                status = "active"
            else:
                status = existing["status"] if existing else "active"
            last_checked_at = _first(payload, "lastCheckedAt", "last_checked_at",
                                     default=existing["last_checked_at"] if existing else None)
            # A new server id invalidates cached collection items of the old instance.
            if existing and existing["server_id"] and server_id and existing["server_id"] != server_id:
                db.execute("DELETE FROM zotero_item_cache WHERE project_id=?", (project_id,))
            if existing:
                db.execute("""
                    UPDATE zotero_bindings SET
                        server_id=?, library_type=?, library_id=?, library_name=?,
                        collection_key=?, collection_name=?, allowed_linked_dirs_json=?,
                        auto_index=?, writeback_default=?, status=?, last_checked_at=?,
                        updated_at=?
                    WHERE project_id=?
                """, (server_id, library_type, library_id, library_name, collection_key,
                      collection_name, _dumps(allowed_dirs), auto_index, writeback_default,
                      status, last_checked_at, timestamp, project_id))
            else:
                db.execute("""
                    INSERT INTO zotero_bindings
                    (project_id, server_id, library_type, library_id, library_name,
                     collection_key, collection_name, allowed_linked_dirs_json,
                     auto_index, writeback_default, status, last_checked_at,
                     created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (project_id, server_id, library_type, library_id, library_name,
                      collection_key, collection_name, _dumps(allowed_dirs), auto_index,
                      writeback_default, status, last_checked_at, timestamp, timestamp))
            row = db.execute(
                "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
            ).fetchone()
            return _binding_view(row)

    upsert_binding = save_binding
    bind_project = save_binding

    def get_binding(self, project_id):
        _require_project(project_id)
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
            ).fetchone()
            return _binding_view(row)

    def unbind(self, project_id):
        """Remove only the binding row; never delete documents, rows or mappings."""
        _require_project(project_id)
        with self.transaction(write=True) as db:
            cursor = db.execute("DELETE FROM zotero_bindings WHERE project_id=?", (project_id,))
            return {"projectId": project_id, "unbound": cursor.rowcount > 0,
                    "binding": None, "removed": cursor.rowcount}

    unbind_project = unbind
    delete_binding = unbind

    # ------------------------------------------------------------------
    # Zotero collection cache
    # ------------------------------------------------------------------
    def cache_items(self, project_id, server_id, library_id, collection_key, items,
                    *, replace=False):
        _require_project(project_id)
        if not isinstance(items, list):
            raise ApiError(400, "收藏夹条目须为数组。", "VALIDATION_ERROR")
        timestamp = now()
        cached_ids = []
        with self.transaction(write=True) as db:
            if replace:
                db.execute("""
                    DELETE FROM zotero_item_cache
                    WHERE project_id=? AND server_id=? AND library_id=? AND collection_key=?
                """, (project_id, server_id, str(library_id), collection_key))
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                item = self._normalize_cache_item(raw_item)
                item_key = item["itemKey"]
                if not item_key:
                    continue
                cache_id = uuid4().hex
                try:
                    from workbench.services.paper_search import doi_key
                    doi_norm = doi_key(item.get("doi") or "")
                except Exception:  # pragma: no cover - defensive only
                    doi_norm = str(item.get("doi") or "").strip().lower()
                authors = item.get("authors") or []
                db.execute("""
                    INSERT INTO zotero_item_cache
                    (id, project_id, server_id, library_id, collection_key, item_key,
                     item_version, item_type, title, authors_json, year, doi, doi_norm,
                     url, attachments_json, local_pdf_status, raw_json, cached_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(project_id, server_id, library_id, collection_key, item_key)
                    DO UPDATE SET
                        item_version=excluded.item_version, item_type=excluded.item_type,
                        title=excluded.title, authors_json=excluded.authors_json,
                        year=excluded.year, doi=excluded.doi, doi_norm=excluded.doi_norm,
                        url=excluded.url, attachments_json=excluded.attachments_json,
                        local_pdf_status=excluded.local_pdf_status,
                        raw_json=excluded.raw_json, cached_at=excluded.cached_at
                """, (cache_id, project_id, server_id, int(library_id or 0), collection_key,
                      item_key, str(item.get("itemVersion")) if item.get("itemVersion") is not None else None,
                      item.get("itemType") or "", item.get("title") or "",
                      _dumps(authors if isinstance(authors, list) else [authors]),
                      str(item.get("year") or ""), item.get("doi") or "", doi_norm,
                      item.get("url") or "", _dumps(item.get("attachments") or []),
                      item.get("localPdfStatus") or "none",
                      _dumps(raw_item), timestamp))
                cached_ids.append(item_key)
        return {"projectId": project_id, "cached": len(cached_ids), "itemKeys": cached_ids,
                "serverId": server_id, "libraryId": int(library_id or 0),
                "collectionKey": collection_key}

    def replace_collection_cache(self, project_id, server_id, library_id, collection_key, items):
        return self.cache_items(project_id, server_id, library_id, collection_key, items,
                                replace=True)

    save_collection_items = cache_items

    def _normalize_cache_item(self, raw):
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        item_key = _first(raw, "itemKey", "key", "item_key") or _first(data, "key", "itemKey")
        title = _first(raw, "title", default=_first(data, "title", default=""))
        item_type = _first(raw, "itemType", "item_type", default=_first(data, "itemType", default=""))
        version = _first(raw, "itemVersion", "version", "item_version",
                         default=_first(data, "version"))
        year = _first(raw, "year", "date", default=_first(data, "date", default=""))
        if isinstance(year, str):
            import re
            found = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", year)
            year = found.group(1) if found else year[:4]
        doi = _first(raw, "doi", "DOI", default=_first(data, "DOI", "doi", default=""))
        url = _first(raw, "url", "URL", default=_first(data, "url", "URL", default=""))
        authors = _first(raw, "authors", "creators", default=_first(data, "creators", default=[]))
        if isinstance(authors, list):
            normalized_authors = []
            for author in authors:
                if isinstance(author, dict):
                    name = author.get("name") or " ".join(
                        part for part in (author.get("firstName"), author.get("lastName")) if part
                    ) or author.get("lastName") or author.get("firstName") or ""
                    if name:
                        normalized_authors.append(name)
                elif author:
                    normalized_authors.append(str(author))
            authors = normalized_authors
        elif isinstance(authors, str):
            authors = [authors] if authors.strip() else []
        else:
            authors = []
        attachments = _first(raw, "attachments", "children", default=[])
        if isinstance(attachments, dict) and isinstance(attachments.get("items"), list):
            attachments = attachments["items"]
        if not isinstance(attachments, list):
            attachments = []
        pdf_status = _cache_local_pdf_status(raw, attachments)
        return {
            "itemKey": str(item_key or "").strip(),
            "itemVersion": version,
            "itemType": item_type or "",
            "title": title or "",
            "authors": authors,
            "year": str(year or "").strip(),
            "doi": doi or "",
            "url": url or "",
            "attachments": attachments,
            "localPdfStatus": pdf_status,
        }

    def get_cached_items(self, project_id, server_id=None, library_id=None,
                         collection_key=None):
        _require_project(project_id)
        with closing(self.connect()) as db:
            binding = db.execute(
                "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
            ).fetchone()
            clauses = ["project_id=?"]
            params = [project_id]
            if server_id is None and binding is not None:
                server_id = binding["server_id"]
            if library_id is None and binding is not None:
                library_id = binding["library_id"]
            if collection_key is None and binding is not None:
                collection_key = binding["collection_key"]
            if server_id is not None:
                clauses.append("server_id=?")
                params.append(server_id)
            if library_id is not None:
                clauses.append("library_id=?")
                params.append(int(library_id or 0))
            if collection_key is not None:
                clauses.append("collection_key=?")
                params.append(collection_key)
            rows = db.execute(
                "SELECT * FROM zotero_item_cache WHERE " + " AND ".join(clauses) +
                " ORDER BY item_key",
                params,
            ).fetchall()
            return [_cache_view(row) for row in rows]

    list_cached_items = get_cached_items

    def invalidate_for_server_change(self, project_id, new_server_id):
        _require_project(project_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            binding = db.execute(
                "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
            ).fetchone()
            changed = bool(
                binding is not None and binding["server_id"]
                and new_server_id and binding["server_id"] != new_server_id
            )
            if not changed:
                return {
                    "projectId": project_id,
                    "changed": False,
                    "serverChanged": False,
                    "code": None,
                    "binding": _binding_view(binding),
                    "clearedCacheCount": 0,
                    "cancelledJobs": [],
                }
            cleared = db.execute(
                "DELETE FROM zotero_item_cache WHERE project_id=?", (project_id,)
            ).rowcount
            db.execute("""
                UPDATE zotero_bindings SET status='server_changed', updated_at=?
                WHERE project_id=?
            """, (timestamp, project_id))
            active_jobs = db.execute("""
                SELECT job_id FROM fulltext_jobs
                WHERE project_id=? AND status IN ('queued', 'running')
            """, (project_id,)).fetchall()
            cancelled_jobs = [row["job_id"] for row in active_jobs]
            for job_id in cancelled_jobs:
                db.execute("""
                    UPDATE fulltext_jobs SET status='cancelled', cancelled=1,
                        error_code='ZOTERO_SERVER_CHANGED',
                        error_message='Zotero 实例已变化，请重新绑定收藏夹。',
                        updated_at=?
                    WHERE job_id=? AND project_id=?
                """, (timestamp, job_id, project_id))
                db.execute("""
                    UPDATE fulltext_job_items SET overall_status='cancelled',
                        error_code='ZOTERO_SERVER_CHANGED',
                        error_message='Zotero 实例已变化，任务已停止。',
                        updated_at=?
                    WHERE job_id=? AND project_id=? AND overall_status IN ('pending', 'running')
                """, (timestamp, job_id, project_id))
            binding = db.execute(
                "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
            ).fetchone()
            return {
                "projectId": project_id,
                "changed": True,
                "serverChanged": True,
                "code": "ZOTERO_SERVER_CHANGED",
                "binding": _binding_view(binding),
                "clearedCacheCount": int(cleared),
                "cancelledJobs": cancelled_jobs,
            }

    # ------------------------------------------------------------------
    # Full-text mappings
    # ------------------------------------------------------------------
    def save_mapping(self, project_id, data=None, **kwargs):
        _require_project(project_id)
        payload = dict(data or {})
        payload.update(kwargs)
        screening_row_id = _first(payload, "screeningRowId", "screening_row_id")
        if not isinstance(screening_row_id, str) or not screening_row_id.strip():
            raise ApiError(400, "映射需要有效的 screeningRowId。", "VALIDATION_ERROR")
        item_key = str(_first(payload, "itemKey", "item_key", default="") or "").strip()
        report_id = str(_first(payload, "reportId", "report_id", default="") or "")
        manual_confirmed = _bool_int(
            _first(payload, "manualConfirmed", "manual_confirmed", default=0), 0
        )
        match_method = _first(payload, "matchMethod", "match_method")
        match_status = _first(payload, "matchStatus", "match_status")
        if match_method not in MATCH_METHODS:
            match_method = "manual" if manual_confirmed else "doi"
        if manual_confirmed:
            match_status = "confirmed"
            if _first(payload, "matchMethod", "match_method") is None:
                match_method = "manual"
        if match_status not in MATCH_STATUSES:
            match_status = "matched" if item_key else "unmatched"
        confidence = _first(payload, "confidence", default=1.0 if manual_confirmed else 0.8)
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 0.0
        reason = str(_first(payload, "reason", default="") or "")
        attachment_key = str(_first(payload, "attachmentKey", "attachment_key", default="") or "")
        document_id = _first(payload, "documentId", "document_id")
        server_id = str(_first(payload, "serverId", "server_id", default="") or "")
        library_id = _first(payload, "libraryId", "library_id", default=0)
        try:
            library_id = int(library_id or 0)
        except (TypeError, ValueError):
            library_id = 0
        timestamp = now()
        with self.transaction(write=True) as db:
            if not server_id:
                binding = db.execute(
                    "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
                ).fetchone()
                if binding is not None:
                    server_id = binding["server_id"]
                    if not library_id:
                        library_id = binding["library_id"]
            existing = db.execute("""
                SELECT * FROM fulltext_mappings
                WHERE project_id=? AND screening_row_id=? AND item_key=?
            """, (project_id, screening_row_id, item_key)).fetchone()
            # Human-confirmed mappings always win over automatic re-matching.
            if existing is not None and existing["manual_confirmed"] and not manual_confirmed:
                view = _mapping_view(existing)
                view["preserved"] = True
                return view
            if manual_confirmed:
                # Confirming a corrected mapping detaches other automatic candidates
                # for the same screening row without touching documents.
                db.execute("""
                    UPDATE fulltext_mappings
                    SET match_status='detached', manual_confirmed=0, updated_at=?
                    WHERE project_id=? AND screening_row_id=? AND item_key<>?
                      AND match_status<>'detached'
                """, (timestamp, project_id, screening_row_id, item_key))
            if existing is not None:
                db.execute("""
                    UPDATE fulltext_mappings SET
                        report_id=?, server_id=?, library_id=?, attachment_key=?,
                        document_id=?, match_method=?, match_status=?, confidence=?,
                        reason=?, manual_confirmed=?, updated_at=?
                    WHERE project_id=? AND screening_row_id=? AND item_key=?
                """, (report_id or existing["report_id"],
                      server_id or existing["server_id"],
                      library_id or existing["library_id"],
                      attachment_key, document_id, match_method, match_status,
                      confidence, reason, int(manual_confirmed), timestamp,
                      project_id, screening_row_id, item_key))
            else:
                db.execute("""
                    INSERT INTO fulltext_mappings
                    (mapping_id, project_id, screening_row_id, report_id, server_id,
                     library_id, item_key, attachment_key, document_id, match_method,
                     match_status, confidence, reason, manual_confirmed, created_at,
                     updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (uuid4().hex, project_id, screening_row_id, report_id, server_id,
                      library_id, item_key, attachment_key, document_id, match_method,
                      match_status, confidence, reason, int(manual_confirmed),
                      timestamp, timestamp))
            row = db.execute("""
                SELECT * FROM fulltext_mappings
                WHERE project_id=? AND screening_row_id=? AND item_key=?
            """, (project_id, screening_row_id, item_key)).fetchone()
            view = _mapping_view(row)
            view["preserved"] = False
            return view

    upsert_mapping = save_mapping

    def confirm_mapping(self, project_id, data=None, **kwargs):
        payload = dict(data or {})
        payload.update(kwargs)
        payload["manualConfirmed"] = True
        payload["manual_confirmed"] = True
        if not _first(payload, "matchMethod", "match_method"):
            payload["matchMethod"] = "manual"
        return self.save_mapping(project_id, payload)

    def get_mapping(self, project_id, screening_row_id=None, item_key=None, mapping_id=None):
        _require_project(project_id)
        with closing(self.connect()) as db:
            if mapping_id:
                row = db.execute(
                    "SELECT * FROM fulltext_mappings WHERE mapping_id=?", (mapping_id,)
                ).fetchone()
                if row is None or row["project_id"] != project_id:
                    raise ApiError(404, "找不到该映射。", "MAPPING_NOT_FOUND")
                return _mapping_view(row)
            if screening_row_id is None:
                raise ApiError(400, "需要 mappingId 或 screeningRowId。", "VALIDATION_ERROR")
            if item_key is None:
                row = db.execute("""
                    SELECT * FROM fulltext_mappings
                    WHERE project_id=? AND screening_row_id=?
                      AND match_status<>'detached'
                    ORDER BY manual_confirmed DESC, updated_at DESC, rowid DESC LIMIT 1
                """, (project_id, screening_row_id)).fetchone()
            else:
                row = db.execute("""
                    SELECT * FROM fulltext_mappings
                    WHERE project_id=? AND screening_row_id=? AND item_key=?
                """, (project_id, screening_row_id, item_key)).fetchone()
            return _mapping_view(row)

    def detach_mapping(self, project_id, data=None, **kwargs):
        _require_project(project_id)
        payload = dict(data or {})
        payload.update(kwargs)
        mapping_id = _first(payload, "mappingId", "mapping_id")
        screening_row_id = _first(payload, "screeningRowId", "screening_row_id")
        item_key = _first(payload, "itemKey", "item_key")
        timestamp = now()
        with self.transaction(write=True) as db:
            if mapping_id:
                row = db.execute(
                    "SELECT * FROM fulltext_mappings WHERE mapping_id=?", (mapping_id,)
                ).fetchone()
                if row is None or row["project_id"] != project_id:
                    raise ApiError(404, "找不到该映射。", "MAPPING_NOT_FOUND")
            else:
                if not screening_row_id:
                    raise ApiError(400, "解除映射需要 mappingId 或 screeningRowId。", "VALIDATION_ERROR")
                if item_key is not None:
                    row = db.execute("""
                        SELECT * FROM fulltext_mappings
                        WHERE project_id=? AND screening_row_id=? AND item_key=?
                    """, (project_id, screening_row_id, item_key)).fetchone()
                else:
                    row = db.execute("""
                        SELECT * FROM fulltext_mappings
                        WHERE project_id=? AND screening_row_id=?
                          AND match_status<>'detached'
                        ORDER BY manual_confirmed DESC, updated_at DESC, rowid DESC LIMIT 1
                    """, (project_id, screening_row_id)).fetchone()
                if row is None:
                    raise ApiError(404, "找不到该映射。", "MAPPING_NOT_FOUND")
            db.execute("""
                UPDATE fulltext_mappings
                SET match_status='detached', manual_confirmed=0, updated_at=?
                WHERE project_id=? AND mapping_id=?
            """, (timestamp, project_id, row["mapping_id"]))
            row = db.execute(
                "SELECT * FROM fulltext_mappings WHERE mapping_id=?", (row["mapping_id"],)
            ).fetchone()
            view = _mapping_view(row)
            view["detached"] = True
            return view

    remove_mapping = detach_mapping

    def list_mappings(self, project_id, *, include_detached=False, screening_row_id=None):
        _require_project(project_id)
        with closing(self.connect()) as db:
            clauses = ["project_id=?"]
            params = [project_id]
            if not include_detached:
                clauses.append("match_status<>'detached'")
            if screening_row_id is not None:
                clauses.append("screening_row_id=?")
                params.append(screening_row_id)
            rows = db.execute(
                "SELECT * FROM fulltext_mappings WHERE " + " AND ".join(clauses) +
                " ORDER BY created_at, rowid", params,
            ).fetchall()
            return [_mapping_view(row) for row in rows]

    def mappings_by_row(self, project_id):
        result = {}
        for mapping in self.list_mappings(project_id):
            if mapping["manualConfirmed"] or mapping["matchStatus"] in ("matched", "confirmed"):
                result[mapping["screeningRowId"]] = mapping
        return result

    # ------------------------------------------------------------------
    # Full-text jobs and items
    # ------------------------------------------------------------------
    def create_job(self, project_id, items=None, *, rows=None, selected_row_ids=None,
                   options=None, mode="local", request_id=None, project_version=None):
        _require_project(project_id)
        if mode not in JOB_MODES:
            raise ApiError(400, "mode 仅支持 local 或 n8n。", "INVALID_MODE")
        if request_id is not None:
            if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
                raise ApiError(400, "requestId 格式无效。", "INVALID_REQUEST")
        raw_items = items if items is not None else rows
        normalized = []
        for entry in raw_items or []:
            if not isinstance(entry, dict):
                continue
            screening_row_id = _first(entry, "screeningRowId", "screening_row_id", "id")
            if not isinstance(screening_row_id, str) or not screening_row_id.strip():
                continue
            if screening_row_id in [item["screeningRowId"] for item in normalized]:
                continue
            report_id = str(_first(entry, "reportId", "report_id", default="") or "")
            title = str(_first(entry, "title", default="") or "")
            doi = str(_first(entry, "doi", "DOI", default="") or "")
            row_version = _first(entry, "rowVersion", "row_version")
            if row_version is None and _first(entry, "id") is not None:
                row_version = fingerprint(entry)
            normalized.append({
                "screeningRowId": screening_row_id,
                "reportId": report_id,
                "title": title,
                "doi": doi,
                "rowVersion": row_version,
                "zoteroItemKey": _first(entry, "zoteroItemKey", "itemKey", "zotero_item_key"),
                "attachmentKey": _first(entry, "attachmentKey", "attachment_key"),
                "documentId": _first(entry, "documentId", "document_id"),
                "source": _first(entry, "source", default="none"),
            })
        selected_ids = list(dict.fromkeys(
            [item["screeningRowId"] for item in normalized]
            if selected_row_ids is None else
            [str(value) for value in selected_row_ids]
        ))
        options = dict(options or {})
        timestamp = now()
        with self.transaction(write=True) as db:
            if request_id:
                existing = db.execute("""
                    SELECT * FROM fulltext_jobs WHERE project_id=? AND request_id=?
                """, (project_id, request_id)).fetchone()
                if existing is not None:
                    existing_options = _loads(existing["options_json"], {})
                    if isinstance(existing_options, dict):
                        existing_options = {
                            key: value for key, value in existing_options.items()
                            if not str(key).startswith("_")
                        }
                    if (existing["mode"] != mode
                            or existing_options != options
                            or _loads(existing["selected_row_ids_json"], []) != selected_ids):
                        raise ApiError(409, "该 requestId 已被不同参数使用。", "REQUEST_ID_CONFLICT")
                    view = _job_view(db, existing, include_items=True)
                    view["reused"] = True
                    return view
            job_id = uuid4().hex
            db.execute("""
                INSERT INTO fulltext_jobs
                (job_id, project_id, project_version, request_id, mode, status,
                 options_json, selected_row_ids_json, total_items, processed_items,
                 succeeded_items, failed_items, manual_required_items, index_job_id,
                 index_status, error_code, error_message, cancelled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, 0, 0, 0, 0, NULL, 'pending',
                        NULL, NULL, 0, ?, ?)
            """, (job_id, project_id, project_version, request_id, mode, _dumps(options),
                  _dumps(selected_ids), len(normalized), timestamp, timestamp))
            for entry in normalized:
                db.execute("""
                    INSERT INTO fulltext_job_items
                    (item_id, job_id, project_id, screening_row_id, report_id, title, doi,
                     row_version, zotero_item_key, attachment_key, document_id, source,
                     download_status, ingest_status, link_status, index_status,
                     writeback_status, overall_status, needs_ocr, attempts, reason,
                     manual_url, error_code, error_message, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'pending',
                            'pending', 'pending', 'pending', 'pending', 0, 0, '', NULL,
                            NULL, NULL, ?)
                """, (uuid4().hex, job_id, project_id, entry["screeningRowId"],
                      entry["reportId"], entry["title"], entry["doi"],
                      entry["rowVersion"], entry["zoteroItemKey"], entry["attachmentKey"],
                      entry["documentId"], entry["source"] if entry["source"] in SOURCES else "none",
                      timestamp))
            row = db.execute("SELECT * FROM fulltext_jobs WHERE job_id=?", (job_id,)).fetchone()
            view = _job_view(db, row, include_items=True)
            view["reused"] = False
            return view

    def find_job_by_request(self, project_id, request_id):
        _require_project(project_id)
        with closing(self.connect()) as db:
            row = db.execute("""
                SELECT * FROM fulltext_jobs WHERE project_id=? AND request_id=?
                ORDER BY rowid DESC LIMIT 1
            """, (project_id, request_id)).fetchone()
            return _job_view(db, row, include_items=True) if row is not None else None

    def get_job(self, job_id, project_id, *, include_items=True):
        _require_project(project_id)
        with closing(self.connect()) as db:
            row = _require_job(db, job_id, project_id)
            return _job_view(db, row, include_items=include_items)

    def list_jobs(self, project_id, *, limit=None, include_items=False):
        _require_project(project_id)
        with closing(self.connect()) as db:
            sql = """
                SELECT * FROM fulltext_jobs WHERE project_id=?
                ORDER BY created_at DESC, rowid DESC
            """
            params = [project_id]
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            rows = db.execute(sql, params).fetchall()
            return [_job_view(db, row, include_items=include_items) for row in rows]

    def _require_item(self, db, item_id, job_id, project_id):
        job = _require_job(db, job_id, project_id)
        if not isinstance(item_id, str) or not item_id:
            raise ApiError(404, "找不到该任务条目。", "ITEM_NOT_FOUND")
        row = db.execute(
            "SELECT * FROM fulltext_job_items WHERE item_id=? AND job_id=?",
            (item_id, job["job_id"]),
        ).fetchone()
        if row is None or row["project_id"] != project_id:
            raise ApiError(404, "找不到该任务条目。", "ITEM_NOT_FOUND")
        return job, row

    def get_job_item(self, job_id, item_id, project_id):
        _require_project(project_id)
        with closing(self.connect()) as db:
            _, row = self._require_item(db, item_id, job_id, project_id)
            return _job_item_view(row)

    def list_job_items(self, job_id, project_id):
        _require_project(project_id)
        with closing(self.connect()) as db:
            _require_job(db, job_id, project_id)
            rows = db.execute(
                "SELECT * FROM fulltext_job_items WHERE job_id=? AND project_id=? ORDER BY rowid",
                (job_id, project_id),
            ).fetchall()
            return [_job_item_view(row) for row in rows]

    def pending_item_ids(self, job_id, project_id):
        _require_project(project_id)
        with closing(self.connect()) as db:
            _require_job(db, job_id, project_id)
            rows = db.execute("""
                SELECT item_id, overall_status FROM fulltext_job_items
                WHERE job_id=? AND project_id=?
                  AND overall_status IN ('pending', 'running')
                ORDER BY rowid
            """, (job_id, project_id)).fetchall()
            return [row["item_id"] for row in rows]

    def claim_item(self, job_id, item_id, project_id):
        """Atomically mark a pending item as running and increment attempts."""
        _require_project(project_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            job, row = self._require_item(db, item_id, job_id, project_id)
            updated = db.execute("""
                UPDATE fulltext_job_items
                SET overall_status='running', attempts=attempts+1, updated_at=?
                WHERE item_id=? AND job_id=? AND project_id=?
                  AND overall_status='pending'
            """, (timestamp, item_id, job_id, project_id))
            if updated.rowcount:
                db.execute("""
                    UPDATE fulltext_jobs SET status='running', updated_at=?
                    WHERE job_id=? AND project_id=? AND status='queued'
                """, (timestamp, job_id, project_id))
            row = db.execute(
                "SELECT * FROM fulltext_job_items WHERE item_id=?", (item_id,)
            ).fetchone()
            view = _job_item_view(row)
            view["claimed"] = updated.rowcount > 0
            return view

    def update_item(self, job_id, item_id, project_id, data=None, **kwargs):
        _require_project(project_id)
        payload = dict(data or {})
        payload.update(kwargs)
        mapping = {
            "zoteroItemKey": "zotero_item_key", "zotero_item_key": "zotero_item_key",
            "attachmentKey": "attachment_key", "attachment_key": "attachment_key",
            "documentId": "document_id", "document_id": "document_id",
            "source": "source",
            "downloadStatus": "download_status", "download_status": "download_status",
            "ingestStatus": "ingest_status", "ingest_status": "ingest_status",
            "linkStatus": "link_status", "link_status": "link_status",
            "indexStatus": "index_status", "index_status": "index_status",
            "writebackStatus": "writeback_status", "writeback_status": "writeback_status",
            "overallStatus": "overall_status", "overall_status": "overall_status",
            "needsOcr": "needs_ocr", "needs_ocr": "needs_ocr",
            "attempts": "attempts", "reason": "reason",
            "manualUrl": "manual_url", "manual_url": "manual_url",
            "errorCode": "error_code", "error_code": "error_code",
            "errorMessage": "error_message", "error_message": "error_message",
        }
        updates = {}
        for key, value in payload.items():
            column = mapping.get(key)
            if column is None:
                continue
            if column == "source" and value not in SOURCES:
                value = "none"
            if column == "needs_ocr":
                value = _bool_int(value, 0)
            if column in ("attempts",):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    continue
            updates[column] = value
        if not updates:
            return self.get_job_item(job_id, item_id, project_id)
        updates["updated_at"] = now()
        with self.transaction(write=True) as db:
            self._require_item(db, item_id, job_id, project_id)
            assignments = ", ".join(f"{column}=?" for column in updates)
            params = list(updates.values()) + [item_id, job_id, project_id]
            db.execute(
                f"UPDATE fulltext_job_items SET {assignments} "
                "WHERE item_id=? AND job_id=? AND project_id=?",
                params,
            )
            self._recompute_job(db, job_id)
            row = db.execute(
                "SELECT * FROM fulltext_job_items WHERE item_id=?", (item_id,)
            ).fetchone()
            return _job_item_view(row)

    def update_job(self, job_id, project_id, data=None, **kwargs):
        _require_project(project_id)
        payload = dict(data or {})
        payload.update(kwargs)
        mapping = {
            "projectVersion": "project_version", "project_version": "project_version",
            "mode": "mode", "status": "status", "options": "options_json",
            "optionsJson": "options_json", "options_json": "options_json",
            "indexJobId": "index_job_id", "index_job_id": "index_job_id",
            "indexStatus": "index_status", "index_status": "index_status",
            "errorCode": "error_code", "error_code": "error_code",
            "errorMessage": "error_message", "error_message": "error_message",
            "cancelled": "cancelled",
        }
        updates = {}
        for key, value in payload.items():
            column = mapping.get(key)
            if column is None:
                continue
            if column == "options_json":
                if not isinstance(value, dict):
                    continue
                value = _dumps(value)
            elif column == "cancelled":
                value = _bool_int(value, 0)
            elif column == "status" and value not in JOB_STATUSES:
                raise ApiError(400, "任务状态无效。", "VALIDATION_ERROR")
            elif column == "index_status" and value not in (
                "pending", "triggering", "triggered", "completed", "failed", "skipped"
            ):
                raise ApiError(400, "索引状态无效。", "VALIDATION_ERROR")
            updates[column] = value
        if not updates:
            return self.get_job(job_id, project_id)
        updates["updated_at"] = now()
        with self.transaction(write=True) as db:
            _require_job(db, job_id, project_id)
            assignments = ", ".join(f"{column}=?" for column in updates)
            params = list(updates.values()) + [job_id, project_id]
            db.execute(
                f"UPDATE fulltext_jobs SET {assignments} WHERE job_id=? AND project_id=?",
                params,
            )
            self._recompute_job(db, job_id)
            row = db.execute("SELECT * FROM fulltext_jobs WHERE job_id=?", (job_id,)).fetchone()
            return _job_view(db, row, include_items=True)

    def _recompute_job(self, db, job_id):
        job = db.execute("SELECT * FROM fulltext_jobs WHERE job_id=?", (job_id,)).fetchone()
        if job is None:
            return
        counts = _item_counts(db, job_id)
        db.execute("""
            UPDATE fulltext_jobs SET
                total_items=?, processed_items=?, succeeded_items=?, failed_items=?,
                manual_required_items=?, updated_at=?
            WHERE job_id=?
        """, (counts["total"],
              counts["completed"] + counts["failed"] + counts["manual_required"] +
              counts["skipped"] + counts["cancelled"],
              counts["completed"], counts["failed"], counts["manual_required"],
              now(), job_id))

    recompute_job = _recompute_job

    def cancel_job(self, job_id, project_id):
        _require_project(project_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            job = _require_job(db, job_id, project_id)
            if job["status"] == "cancelled":
                return _job_view(db, job, include_items=True)
            if job["status"] in ("completed", "partial_success", "failed"):
                raise ApiError(409, "任务已结束，无法取消。", "JOB_FINISHED")
            db.execute("""
                UPDATE fulltext_jobs SET cancelled=1, status='cancelled',
                    error_code=COALESCE(error_code, 'JOB_CANCELLED'),
                    error_message=COALESCE(error_message, '任务已取消。'), updated_at=?
                WHERE job_id=? AND project_id=?
            """, (timestamp, job_id, project_id))
            cancelled_items = db.execute("""
                SELECT item_id FROM fulltext_job_items
                WHERE job_id=? AND project_id=? AND overall_status IN ('pending', 'running')
            """, (job_id, project_id)).fetchall()
            db.execute("""
                UPDATE fulltext_job_items SET
                    overall_status='cancelled',
                    download_status=CASE WHEN download_status IN ('pending','running')
                        THEN 'cancelled' ELSE download_status END,
                    ingest_status=CASE WHEN ingest_status IN ('pending','running')
                        THEN 'cancelled' ELSE ingest_status END,
                    link_status=CASE WHEN link_status IN ('pending','running')
                        THEN 'cancelled' ELSE link_status END,
                    index_status=CASE WHEN index_status IN ('pending','running')
                        THEN 'cancelled' ELSE index_status END,
                    writeback_status=CASE WHEN writeback_status IN ('pending','running')
                        THEN 'cancelled' ELSE writeback_status END,
                    error_code='JOB_CANCELLED',
                    error_message='任务已取消，未处理该项。', updated_at=?
                WHERE job_id=? AND project_id=? AND overall_status IN ('pending', 'running')
            """, (timestamp, job_id, project_id))
            self._recompute_job(db, job_id)
            job = db.execute("SELECT * FROM fulltext_jobs WHERE job_id=?", (job_id,)).fetchone()
            view = _job_view(db, job, include_items=True)
            view["cancelledItemIds"] = [row["item_id"] for row in cancelled_items]
            return view

    def retry_failed(self, job_id, project_id):
        """Reset only failed/cancelled items; completed items are never re-run."""
        _require_project(project_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            job = _require_job(db, job_id, project_id)
            active = db.execute("""
                SELECT COUNT(*) AS c FROM fulltext_job_items
                WHERE job_id=? AND project_id=? AND overall_status IN ('pending', 'running')
            """, (job_id, project_id)).fetchone()["c"]
            if job["status"] in ("queued", "running") and active:
                raise ApiError(409, "任务仍在进行中，无法重试。", "JOB_RUNNING")
            failed = db.execute("""
                SELECT item_id FROM fulltext_job_items
                WHERE job_id=? AND project_id=?
                  AND overall_status IN ('failed', 'cancelled')
                ORDER BY rowid
            """, (job_id, project_id)).fetchall()
            if not failed:
                raise ApiError(409, "没有失败或已取消的任务项可重试。", "NO_FAILED_ITEMS")
            db.execute("""
                UPDATE fulltext_job_items SET
                    overall_status='pending', source=CASE WHEN source='existing_doc'
                        THEN source ELSE 'none' END,
                    download_status='pending', ingest_status='pending',
                    link_status='pending', index_status='pending',
                    writeback_status='pending', needs_ocr=0,
                    reason='', error_code=NULL, error_message=NULL, updated_at=?
                WHERE job_id=? AND project_id=?
                  AND overall_status IN ('failed', 'cancelled')
            """, (timestamp, job_id, project_id))
            options = _loads(job["options_json"], {})
            if isinstance(options, dict):
                options.pop("_indexSkipReason", None)
            db.execute("""
                UPDATE fulltext_jobs SET
                    status='queued', cancelled=0, error_code=NULL, error_message=NULL,
                    index_status='pending', index_job_id=NULL, options_json=?, updated_at=?
                WHERE job_id=? AND project_id=?
            """, (_dumps(options), timestamp, job_id, project_id))
            self._recompute_job(db, job_id)
            job = db.execute("SELECT * FROM fulltext_jobs WHERE job_id=?", (job_id,)).fetchone()
            view = _job_view(db, job, include_items=True)
            item_ids = [row["item_id"] for row in failed]
            view["retriedItems"] = item_ids
            view["retriedItemIds"] = item_ids
            return view

    def claim_index_trigger(self, job_id, project_id):
        """Atomically grant the single right to trigger project incremental indexing."""
        _require_project(project_id)
        with self.transaction(write=True) as db:
            _require_job(db, job_id, project_id)
            cursor = db.execute("""
                UPDATE fulltext_jobs SET index_status='triggering', updated_at=?
                WHERE job_id=? AND project_id=?
                  AND (index_status IS NULL OR index_status IN ('pending', ''))
            """, (now(), job_id, project_id))
            return cursor.rowcount > 0

    def set_index_result(self, job_id, project_id, *, index_job_id=None, index_status,
                         skip_reason=None):
        view = self.update_job(
            job_id, project_id,
            indexJobId=index_job_id, indexStatus=index_status,
        )
        if skip_reason is not None:
            with self.transaction(write=True) as db:
                job = _require_job(db, job_id, project_id)
                options = _loads(job["options_json"], {})
                if not isinstance(options, dict):
                    options = {}
                options["_indexSkipReason"] = skip_reason
                db.execute("""
                    UPDATE fulltext_jobs SET options_json=?, updated_at=?
                    WHERE job_id=? AND project_id=?
                """, (_dumps(options), now(), job_id, project_id))
                job = db.execute(
                    "SELECT * FROM fulltext_jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                view = _job_view(db, job, include_items=True)
        return view

    # ------------------------------------------------------------------
    # Writeback records
    # ------------------------------------------------------------------
    def create_writeback_record(self, project_id, data=None, **kwargs):
        _require_project(project_id)
        payload = dict(data or {})
        payload.update(kwargs)
        action = _first(payload, "action", default="upload_attachment")
        if action not in WRITEBACK_ACTIONS:
            action = "upload_attachment"
        status = _first(payload, "status", default="pending")
        if status not in WRITEBACK_STATUSES:
            status = "pending"
        record_id = _first(payload, "recordId", "record_id") or uuid4().hex
        job_id = _first(payload, "jobId", "job_id")
        screening_row_id = _first(payload, "screeningRowId", "screening_row_id")
        document_id = _first(payload, "documentId", "document_id")
        server_id = str(_first(payload, "serverId", "server_id", default="") or "")
        library_id = _first(payload, "libraryId", "library_id", default=0)
        try:
            library_id = int(library_id or 0)
        except (TypeError, ValueError):
            library_id = 0
        collection_key = str(_first(payload, "collectionKey", "collection_key", default="") or "")
        target_collection_key = str(_first(
            payload, "targetCollectionKey", "target_collection_key", default=""
        ) or "")
        parent_item_key = _first(payload, "parentItemKey", "parent_item_key")
        attachment_item_key = _first(payload, "attachmentItemKey", "attachment_item_key")
        upload_key = _first(payload, "uploadKey", "upload_key")
        md5 = _first(payload, "md5", "md5Hex")
        error_code = _first(payload, "errorCode", "error_code")
        error_message = _first(payload, "errorMessage", "error_message")
        timestamp = now()
        with self.transaction(write=True) as db:
            db.execute("""
                INSERT INTO fulltext_writeback_records
                (record_id, job_id, project_id, screening_row_id, document_id, server_id,
                 library_id, collection_key, target_collection_key, parent_item_key,
                 attachment_item_key, action, upload_key, md5, status, error_code,
                 error_message, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (record_id, job_id, project_id, screening_row_id, document_id,
                  server_id, library_id, collection_key, target_collection_key,
                  parent_item_key, attachment_item_key, action, upload_key, md5,
                  status, error_code, error_message, timestamp))
            row = db.execute(
                "SELECT * FROM fulltext_writeback_records WHERE record_id=?", (record_id,)
            ).fetchone()
            return _record_view(row)

    def update_writeback_record(self, record_id, project_id, data=None, **kwargs):
        _require_project(project_id)
        payload = dict(data or {})
        payload.update(kwargs)
        mapping = {
            "parentItemKey": "parent_item_key", "parent_item_key": "parent_item_key",
            "attachmentItemKey": "attachment_item_key",
            "attachment_item_key": "attachment_item_key",
            "targetCollectionKey": "target_collection_key",
            "target_collection_key": "target_collection_key",
            "uploadKey": "upload_key", "upload_key": "upload_key",
            "md5": "md5", "status": "status", "action": "action",
            "errorCode": "error_code", "error_code": "error_code",
            "errorMessage": "error_message", "error_message": "error_message",
            "jobId": "job_id", "job_id": "job_id",
        }
        updates = {}
        for key, value in payload.items():
            column = mapping.get(key)
            if column is None:
                continue
            if column == "status" and value not in WRITEBACK_STATUSES:
                raise ApiError(400, "写回状态无效。", "VALIDATION_ERROR")
            if column == "action" and value not in WRITEBACK_ACTIONS:
                raise ApiError(400, "写回动作无效。", "VALIDATION_ERROR")
            updates[column] = value
        if not updates:
            return self.get_writeback_record(record_id, project_id)
        updates["updated_at"] = now()
        with self.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM fulltext_writeback_records WHERE record_id=?", (record_id,)
            ).fetchone()
            if row is None or row["project_id"] != project_id:
                raise ApiError(404, "找不到该写回记录。", "WRITEBACK_NOT_FOUND")
            assignments = ", ".join(f"{column}=?" for column in updates)
            db.execute(
                f"UPDATE fulltext_writeback_records SET {assignments} "
                "WHERE record_id=? AND project_id=?",
                list(updates.values()) + [record_id, project_id],
            )
            row = db.execute(
                "SELECT * FROM fulltext_writeback_records WHERE record_id=?", (record_id,)
            ).fetchone()
            return _record_view(row)

    def get_writeback_record(self, record_id, project_id):
        _require_project(project_id)
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM fulltext_writeback_records WHERE record_id=?", (record_id,)
            ).fetchone()
            if row is None or row["project_id"] != project_id:
                raise ApiError(404, "找不到该写回记录。", "WRITEBACK_NOT_FOUND")
            return _record_view(row)

    def list_writeback_records(self, project_id, *, job_id=None, screening_row_id=None,
                               document_id=None):
        _require_project(project_id)
        with closing(self.connect()) as db:
            clauses = ["project_id=?"]
            params = [project_id]
            if job_id is not None:
                clauses.append("job_id=?")
                params.append(job_id)
            if screening_row_id is not None:
                clauses.append("screening_row_id=?")
                params.append(screening_row_id)
            if document_id is not None:
                clauses.append("document_id=?")
                params.append(document_id)
            rows = db.execute(
                "SELECT * FROM fulltext_writeback_records WHERE " + " AND ".join(clauses) +
                " ORDER BY rowid", params,
            ).fetchall()
            return [_record_view(row) for row in rows]

    def find_writeback_record(self, project_id, **filters):
        _require_project(project_id)
        alias = {
            "jobId": "job_id", "job_id": "job_id",
            "screeningRowId": "screening_row_id", "screening_row_id": "screening_row_id",
            "documentId": "document_id", "document_id": "document_id",
            "parentItemKey": "parent_item_key", "parent_item_key": "parent_item_key",
            "attachmentItemKey": "attachment_item_key",
            "attachment_item_key": "attachment_item_key",
            "uploadKey": "upload_key", "upload_key": "upload_key",
            "md5": "md5", "action": "action", "status": "status",
        }
        clauses = ["project_id=?"]
        params = [project_id]
        for key, value in filters.items():
            column = alias.get(key)
            if column is None or value is None or value == "":
                continue
            clauses.append(f"{column}=?")
            params.append(value)
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM fulltext_writeback_records WHERE " + " AND ".join(clauses) +
                " ORDER BY rowid DESC LIMIT 1", params,
            ).fetchone()
            return _record_view(row)

    def has_completed_writeback(self, project_id, **filters):
        criteria = dict(filters)
        criteria["status"] = "completed"
        return self.find_writeback_record(project_id, **criteria) is not None

    # ------------------------------------------------------------------
    # Schedules
    # ------------------------------------------------------------------
    def save_schedule(self, project_id, config=None, **kwargs):
        _require_project(project_id)
        payload = dict(config or {})
        payload.update(kwargs)
        timestamp = now()
        with self.transaction(write=True) as db:
            schedule_id = _first(payload, "scheduleId", "schedule_id")
            existing = None
            if schedule_id:
                existing = db.execute(
                    "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
                ).fetchone()
                if existing is not None and existing["project_id"] != project_id:
                    raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
                if existing is None:
                    raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
            binding = db.execute(
                "SELECT * FROM zotero_bindings WHERE project_id=?", (project_id,)
            ).fetchone()
            default_collection = binding["collection_key"] if binding is not None else ""
            collection_key = str(_first(
                payload, "collectionKey", "collection_key",
                default=existing["collection_key"] if existing else default_collection,
            ) or "")
            if existing is None and not schedule_id:
                # Idempotent: saving without scheduleId updates the existing plan
                # for the same (projectId, collectionKey) instead of duplicating.
                existing = db.execute(
                    "SELECT * FROM fulltext_schedules WHERE project_id=? AND collection_key=?",
                    (project_id, collection_key),
                ).fetchone()
            interval_value = _first(
                payload, "intervalMinutes", "interval_minutes",
                default=existing["interval_minutes"] if existing else 1440,
            )
            try:
                interval_minutes = int(interval_value)
                if isinstance(interval_value, float) and interval_value != interval_minutes:
                    raise ValueError
            except (TypeError, ValueError):
                raise ApiError(400, "同步周期须为正整数分钟。", "VALIDATION_ERROR")
            if interval_minutes < 1 or interval_minutes > 60 * 24 * 30:
                raise ApiError(400, "同步周期须在 1 分钟至 30 天之间。", "VALIDATION_ERROR")
            # Internal/test-only short-cycle override; production uses intervalMinutes.
            interval_seconds = _first(
                payload, "intervalSeconds", "interval_seconds",
                default=existing["interval_seconds"] if existing else None,
            )
            if interval_seconds is not None:
                try:
                    interval_seconds = float(interval_seconds)
                except (TypeError, ValueError):
                    raise ApiError(400, "intervalSeconds 须为正数。", "VALIDATION_ERROR")
                if interval_seconds <= 0 or interval_seconds > 60 * 60 * 24 * 30:
                    raise ApiError(400, "intervalSeconds 须为正数。", "VALIDATION_ERROR")
            mode = _first(payload, "mode",
                          default=existing["mode"] if existing else "local") or "local"
            if mode not in JOB_MODES:
                raise ApiError(400, "mode 仅支持 local 或 n8n。", "INVALID_MODE")
            local_only = _bool_int(_first(
                payload, "localOnly", "local_only",
                default=existing["local_only"] if existing else 1
            ), 1)
            enabled = _bool_int(_first(
                payload, "enabled", default=existing["enabled"] if existing else 0
            ), 0)
            check_local = _bool_int(_first(
                payload, "checkLocal", "check_local",
                default=existing["check_local"] if existing else 1
            ), 1)
            allow_oa = _bool_int(_first(
                payload, "allowOaDownload", "allow_oa_download",
                default=existing["allow_oa_download"] if existing else 0
            ), 0)
            if local_only:
                allow_oa = 0
            allow_writeback = _bool_int(_first(
                payload, "allowWriteback", "allow_writeback",
                default=existing["allow_writeback"] if existing else 0
            ), 0)
            auto_index = _bool_int(_first(
                payload, "autoIndex", "auto_index",
                default=existing["auto_index"] if existing else 1
            ), 1)
            last_run_at = _first(
                payload, "lastRunAt", "last_run_at",
                default=existing["last_run_at"] if existing else None)
            last_job_id = _first(
                payload, "lastJobId", "last_job_id",
                default=existing["last_job_id"] if existing else None)
            last_status = _first(
                payload, "lastStatus", "last_status",
                default=existing["last_status"] if existing else None)
            last_error = _first(
                payload, "lastError", "last_error",
                default=existing["last_error"] if existing else None)
            if enabled:
                schedule_changed = (
                    existing is None or not existing["enabled"]
                    or existing["interval_minutes"] != interval_minutes
                    or existing["interval_seconds"] != interval_seconds
                    or not existing["next_run_at"]
                )
                if interval_seconds is not None:
                    default_next = (datetime.now(timezone.utc)
                                    + timedelta(seconds=interval_seconds)
                                    ).isoformat(timespec="seconds")
                else:
                    default_next = timestamp
                next_run_at = _first(
                    payload, "nextRunAt", "next_run_at",
                    default=default_next if schedule_changed else existing["next_run_at"],
                )
            else:
                next_run_at = None
            running = _bool_int(_first(
                payload, "running", default=existing["running"] if existing else 0
            ), 0)
            if existing is not None:
                schedule_id = existing["schedule_id"]
                db.execute("""
                    UPDATE fulltext_schedules SET
                        enabled=?, collection_key=?, interval_minutes=?, interval_seconds=?,
                        mode=?, local_only=?, check_local=?,
                        allow_oa_download=?, allow_writeback=?, auto_index=?,
                        last_run_at=?, last_job_id=?, last_status=?, last_error=?,
                        next_run_at=?, running=?, updated_at=?
                    WHERE schedule_id=? AND project_id=?
                """, (enabled, collection_key, interval_minutes, interval_seconds,
                      mode, local_only, check_local, allow_oa,
                      allow_writeback, auto_index, last_run_at, last_job_id, last_status,
                      last_error, next_run_at, running, timestamp, schedule_id, project_id))
            else:
                schedule_id = schedule_id or uuid4().hex
                db.execute("""
                    INSERT INTO fulltext_schedules
                    (schedule_id, project_id, enabled, collection_key, interval_minutes,
                     interval_seconds, mode, local_only,
                     check_local, allow_oa_download, allow_writeback, auto_index,
                     last_run_at, last_job_id, last_status, last_error, next_run_at,
                     running, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (schedule_id, project_id, enabled, collection_key, interval_minutes,
                      interval_seconds, mode, local_only,
                      check_local, allow_oa, allow_writeback, auto_index, last_run_at,
                      last_job_id, last_status, last_error, next_run_at, running,
                      timestamp))
            row = db.execute(
                "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
            ).fetchone()
            return _schedule_view(row)

    update_schedule = save_schedule

    def get_schedule(self, schedule_id, project_id=None):
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
            if project_id is not None and row["project_id"] != project_id:
                raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
            return _schedule_view(row)

    def list_schedules(self, project_id):
        _require_project(project_id)
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT * FROM fulltext_schedules WHERE project_id=?
                ORDER BY updated_at DESC, rowid DESC
            """, (project_id,)).fetchall()
            return [_schedule_view(row) for row in rows]

    def delete_schedule(self, schedule_id, project_id):
        _require_project(project_id)
        with self.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
            ).fetchone()
            if row is None or row["project_id"] != project_id:
                raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
            db.execute(
                "DELETE FROM fulltext_schedules WHERE schedule_id=? AND project_id=?",
                (schedule_id, project_id),
            )
            return {"scheduleId": schedule_id, "projectId": project_id, "deleted": True}

    def due_schedules(self, current_time=None):
        reference = str(current_time or now())
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT * FROM fulltext_schedules
                WHERE enabled=1 AND running=0
                  AND (next_run_at IS NULL OR next_run_at='' OR next_run_at<=?)
                ORDER BY next_run_at, rowid
            """, (reference,)).fetchall()
            return [_schedule_view(row) for row in rows]

    def normalize_schedules_for_startup(self):
        """Startup-only repair: never catch up runs missed while shutdown.

        - Clears stale ``running`` locks left by an interrupted process.
        - Advances ``next_run_at`` that is overdue by more than one full
          interval to ``now + interval`` (missed history is skipped, not run).
        """
        reference = datetime.now(timezone.utc)
        timestamp = reference.isoformat(timespec="seconds")
        advanced = []
        with self.transaction(write=True) as db:
            db.execute(
                "UPDATE fulltext_schedules SET running=0, updated_at=? WHERE running=1",
                (timestamp,),
            )
            rows = db.execute(
                "SELECT * FROM fulltext_schedules WHERE enabled=1"
            ).fetchall()
            for row in rows:
                next_run = _parse_time(row["next_run_at"])
                if next_run is None:
                    continue
                if row["interval_seconds"] is not None:
                    interval = timedelta(seconds=float(row["interval_seconds"]))
                else:
                    interval = timedelta(minutes=max(1, int(row["interval_minutes"] or 1440)))
                if reference - next_run > interval:
                    new_next = (reference + interval).isoformat(timespec="seconds")
                    db.execute(
                        "UPDATE fulltext_schedules SET next_run_at=?, updated_at=? "
                        "WHERE schedule_id=?",
                        (new_next, timestamp, row["schedule_id"]),
                    )
                    advanced.append(row["schedule_id"])
        return {"advanced": advanced, "advancedCount": len(advanced)}

    def try_acquire_schedule_lock(self, schedule_id, project_id=None):
        with self.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
            ).fetchone()
            # Tolerate callers passing (project_id, schedule_id) instead of
            # (schedule_id, project_id): both ids are 32-char hex strings.
            if row is None and project_id is not None:
                swapped = db.execute(
                    "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (project_id,)
                ).fetchone()
                if swapped is not None:
                    row = swapped
                    if row["project_id"] != schedule_id:
                        raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
                    schedule_id, project_id = project_id, schedule_id
                else:
                    return False
            if row is None:
                return False
            if project_id is not None and row["project_id"] != project_id:
                raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
            cursor = db.execute("""
                UPDATE fulltext_schedules SET running=1, updated_at=?
                WHERE schedule_id=? AND running=0
            """, (now(), schedule_id))
            return cursor.rowcount > 0

    def release_schedule_lock(self, schedule_id, project_id=None):
        with self.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
            ).fetchone()
            if row is None:
                return False
            if project_id is not None and row["project_id"] != project_id:
                raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
            db.execute("""
                UPDATE fulltext_schedules SET running=0, updated_at=?
                WHERE schedule_id=?
            """, (now(), schedule_id))
            return True

    def mark_schedule_result(self, schedule_id, project_id, *, job_id=None, status=None,
                             error=None, next_run_at=None, run_at=None):
        timestamp = now()
        with self.transaction(write=True) as db:
            row = db.execute(
                "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
            ).fetchone()
            if row is None or row["project_id"] != project_id:
                raise ApiError(404, "找不到该定时同步配置。", "SCHEDULE_NOT_FOUND")
            db.execute("""
                UPDATE fulltext_schedules SET
                    last_run_at=?, last_job_id=?, last_status=?, last_error=?,
                    next_run_at=?, running=0, updated_at=?
                WHERE schedule_id=? AND project_id=?
            """, (run_at or timestamp, job_id, status, error, next_run_at, timestamp,
                  schedule_id, project_id))
            row = db.execute(
                "SELECT * FROM fulltext_schedules WHERE schedule_id=?", (schedule_id,)
            ).fetchone()
            return _schedule_view(row)


def migrate(db_path):
    """Idempotently create/migrate the seven additive P4 tables."""
    store = FulltextStore(db_path)
    return {"dbPath": str(store.db_path), "tables": list(TABLES),
            "applied": True, "version": "p4-v1"}
