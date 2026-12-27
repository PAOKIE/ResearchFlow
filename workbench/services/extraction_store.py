"""P3 durable storage: extraction jobs, canonical fields/evidence and comparison runs.

Eight SQLite tables share the workbench projects.sqlite3 database. All rows carry
project_id and every read is project-scoped. Canonical field identity is
(project_id, document_id, experiment_label, field_name); rows whose
verification_status != 'pending' are human-owned and never overwritten by reruns.
"""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from workbench.services.tasks import ApiError, fingerprint, now, require_id


JOB_STATUSES = ("queued", "running", "completed", "partial", "failed", "cancelled")
DOC_TERMINAL = frozenset({"completed", "pending_review", "failed", "cancelled"})
DOC_DONE = frozenset({"completed", "pending_review"})
REVIEW_STATUSES = ("pending", "accepted", "modified", "rejected", "conflicted")
REVIEW_ACTIONS = {
    "accept": "accepted",
    "edit": "modified",
    "modify": "modified",
    "reject": "rejected",
    "dispute": "conflicted",
    "conflict": "conflicted",
    "reset": "pending",
}
# Cache entries older than this are re-extracted even when the key matches.
CACHE_TTL_SECONDS = 7 * 24 * 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS extraction_jobs (
    job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
    request_id TEXT, mode TEXT NOT NULL, template_id TEXT NOT NULL,
    model_name TEXT NOT NULL, prompt_version TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued', use_workflow INTEGER NOT NULL DEFAULT 0,
    field_groups TEXT NOT NULL DEFAULT '[]', requested_fields TEXT,
    document_ids TEXT NOT NULL DEFAULT '[]',
    total_documents INTEGER NOT NULL DEFAULT 0,
    processed_documents INTEGER NOT NULL DEFAULT 0,
    failed_documents INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    workflow_error_code TEXT, workflow_error TEXT,
    started_at TEXT, completed_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(project_id, request_id)
);
CREATE TABLE IF NOT EXISTS extraction_documents (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES extraction_jobs(job_id),
    project_id TEXT NOT NULL, document_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    content_hash TEXT, template_id TEXT, model_name TEXT, prompt_version TEXT,
    cache_hit INTEGER NOT NULL DEFAULT 0, stale INTEGER NOT NULL DEFAULT 0,
    warnings_count INTEGER NOT NULL DEFAULT 0, field_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT, error_message TEXT, payload TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(job_id, document_id)
);
CREATE TABLE IF NOT EXISTS extraction_experiments (
    experiment_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    document_id TEXT NOT NULL, job_id TEXT NOT NULL,
    experiment_label TEXT NOT NULL, template_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '', experiment_type TEXT NOT NULL DEFAULT 'unknown',
    conditions TEXT NOT NULL DEFAULT '{}', evidence_keys TEXT NOT NULL DEFAULT '[]',
    field_count INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL DEFAULT '{}',
    stale INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(project_id, document_id, experiment_label)
);
CREATE TABLE IF NOT EXISTS extraction_fields (
    field_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    document_id TEXT NOT NULL, job_id TEXT NOT NULL, template_id TEXT NOT NULL,
    experiment_label TEXT NOT NULL DEFAULT '', field_name TEXT NOT NULL,
    field_label TEXT NOT NULL DEFAULT '', group_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'not_reported',
    verification_status TEXT NOT NULL DEFAULT 'pending',
    payload TEXT NOT NULL, cache_key TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '', model_name TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    manual_value TEXT, manual_unit TEXT, reviewer TEXT NOT NULL DEFAULT '',
    review_note TEXT NOT NULL DEFAULT '', evidence_key TEXT,
    stale INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS extraction_evidence (
    evidence_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    document_id TEXT NOT NULL, job_id TEXT NOT NULL,
    evidence_key TEXT NOT NULL, payload TEXT NOT NULL,
    stale INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(project_id, document_id, evidence_key)
);
CREATE TABLE IF NOT EXISTS extraction_reviews (
    review_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    field_id TEXT NOT NULL, document_id TEXT NOT NULL, job_id TEXT NOT NULL,
    action TEXT NOT NULL, previous_status TEXT NOT NULL, new_status TEXT NOT NULL,
    manual_value TEXT, manual_unit TEXT,
    reviewer TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comparison_runs (
    run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
    request_id TEXT, status TEXT NOT NULL DEFAULT 'queued',
    document_ids TEXT NOT NULL DEFAULT '[]', use_workflow INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '', error_code TEXT, error_message TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT,
    UNIQUE(project_id, request_id)
);
CREATE TABLE IF NOT EXISTS comparison_results (
    result_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE REFERENCES comparison_runs(run_id),
    payload TEXT NOT NULL, document_ids TEXT NOT NULL DEFAULT '[]',
    comparability_counts TEXT NOT NULL DEFAULT '{}',
    ranking_allowed INTEGER NOT NULL DEFAULT 0,
    warnings_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS extraction_jobs_project ON extraction_jobs(project_id, status);
CREATE INDEX IF NOT EXISTS extraction_documents_project ON extraction_documents(project_id, document_id);
CREATE INDEX IF NOT EXISTS extraction_documents_job ON extraction_documents(job_id, status);
CREATE INDEX IF NOT EXISTS extraction_experiments_project ON extraction_experiments(project_id, document_id);
CREATE INDEX IF NOT EXISTS extraction_fields_project ON extraction_fields(project_id, document_id);
-- Only active rows are unique; stale (superseded) rows keep their identity for audit.
CREATE UNIQUE INDEX IF NOT EXISTS extraction_fields_active
    ON extraction_fields(project_id, document_id, experiment_label, field_name) WHERE stale=0;
CREATE INDEX IF NOT EXISTS extraction_fields_job ON extraction_fields(job_id);
CREATE INDEX IF NOT EXISTS extraction_evidence_project ON extraction_evidence(project_id, document_id);
CREATE INDEX IF NOT EXISTS extraction_reviews_field ON extraction_reviews(project_id, field_id);
CREATE INDEX IF NOT EXISTS comparison_runs_project ON comparison_runs(project_id, status);
CREATE INDEX IF NOT EXISTS comparison_results_project ON comparison_results(project_id);
"""


def _loads(text, default):
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def _dumps(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _cache_key(project_id, document_id, content_hash, template_id, model_name, prompt_version):
    return fingerprint([project_id, document_id, content_hash, template_id,
                        model_name, prompt_version])


def _expired(timestamp):
    if not timestamp:
        return True
    try:
        created = datetime.fromisoformat(timestamp)
    except ValueError:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - created).total_seconds()
    return age > CACHE_TTL_SECONDS


class ExtractionStore:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    def connect(self):
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def transaction(self, *, write=False):
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    # -- jobs ---------------------------------------------------------------

    def create_job(self, project_id, *, mode, template_id, model_name, prompt_version,
                   document_ids, request_id=None, field_groups=None, requested_fields=None,
                   use_workflow=False):
        require_id(project_id)
        document_ids = list(dict.fromkeys(document_ids))
        for document_id in document_ids:
            require_id(document_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            if request_id:
                existing = db.execute(
                    "SELECT * FROM extraction_jobs WHERE project_id=? AND request_id=?",
                    (project_id, request_id)).fetchone()
                if existing is not None:
                    view = _job_view(db, existing)
                    view["reused"] = True
                    return view
            job_id = uuid4().hex
            db.execute("""
                INSERT INTO extraction_jobs
                (job_id, project_id, request_id, mode, template_id, model_name, prompt_version,
                 status, use_workflow, field_groups, requested_fields, document_ids,
                 total_documents, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
            """, (job_id, project_id, request_id, mode, template_id, model_name, prompt_version,
                  int(bool(use_workflow)), _dumps(field_groups or []),
                  _dumps(requested_fields) if requested_fields is not None else None,
                  _dumps(document_ids), len(document_ids), timestamp, timestamp))
            for document_id in document_ids:
                db.execute("""
                    INSERT OR IGNORE INTO extraction_documents
                    (id, job_id, project_id, document_id, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'pending', ?, ?)
                """, (uuid4().hex, job_id, project_id, document_id, timestamp, timestamp))
            row = db.execute("SELECT * FROM extraction_jobs WHERE job_id=?", (job_id,)).fetchone()
            view = _job_view(db, row)
            view["reused"] = False
            return view

    def list_jobs(self, project_id):
        require_id(project_id)
        with self.transaction() as db:
            rows = db.execute(
                "SELECT * FROM extraction_jobs WHERE project_id=? ORDER BY created_at DESC, rowid DESC",
                (project_id,)).fetchall()
            return [_job_view(db, row) for row in rows]

    def get_job(self, job_id, project_id):
        require_id(job_id)
        require_id(project_id)
        with self.transaction() as db:
            row = _require_job(db, job_id, project_id)
            return _job_view(db, row, detail=True)

    def job_document_ids(self, job_id, project_id):
        with self.transaction() as db:
            row = _require_job(db, job_id, project_id)
            return _loads(row["document_ids"], [])

    def get_job_document(self, job_id, document_id, project_id):
        require_id(job_id)
        require_id(document_id)
        require_id(project_id)
        with self.transaction() as db:
            _require_job(db, job_id, project_id)
            row = db.execute(
                "SELECT * FROM extraction_documents WHERE job_id=? AND document_id=?",
                (job_id, document_id)).fetchone()
            if row is None or row["project_id"] != project_id:
                raise ApiError(404, "找不到该抽取文档。", "DOCUMENT_NOT_FOUND")
            return _job_document_view(row)

    def set_job_running(self, job_id):
        timestamp = now()
        with self.transaction(write=True) as db:
            db.execute("""
                UPDATE extraction_jobs SET status='running',
                started_at=COALESCE(started_at, ?), updated_at=?
                WHERE job_id=? AND status IN ('queued', 'running')
            """, (timestamp, timestamp, job_id))

    def set_doc_running(self, job_id, document_id):
        with self.transaction(write=True) as db:
            db.execute("""
                UPDATE extraction_documents SET status='running', attempt_count=attempt_count+1,
                updated_at=? WHERE job_id=? AND document_id=? AND status='pending'
            """, (now(), job_id, document_id))

    def cancel_job(self, job_id, project_id):
        require_id(job_id)
        require_id(project_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            row = _require_job(db, job_id, project_id)
            if row["status"] in ("completed", "partial", "failed", "cancelled"):
                raise ApiError(409, "任务已结束，无法取消。", "JOB_FINISHED")
            db.execute("""
                UPDATE extraction_jobs SET cancel_requested=1, updated_at=? WHERE job_id=?
            """, (timestamp, job_id))
            db.execute("""
                UPDATE extraction_documents SET status='cancelled', error_code='JOB_CANCELLED',
                error_message='任务已取消，未处理该文档。', updated_at=?
                WHERE job_id=? AND status IN ('pending', 'running')
            """, (timestamp, job_id))
            _recompute_job(db, job_id)
            row = db.execute("SELECT * FROM extraction_jobs WHERE job_id=?", (job_id,)).fetchone()
            return _job_view(db, row, detail=True)

    def retry_failed(self, job_id, project_id):
        require_id(job_id)
        require_id(project_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            row = _require_job(db, job_id, project_id)
            if row["status"] in ("queued", "running"):
                raise ApiError(409, "任务仍在进行中，无法重试。", "JOB_RUNNING")
            failed = db.execute(
                "SELECT document_id FROM extraction_documents WHERE job_id=? AND status='failed'",
                (job_id,)).fetchall()
            if not failed:
                raise ApiError(409, "没有失败的文档可重试。", "NO_FAILED_DOCUMENTS")
            db.execute("""
                UPDATE extraction_documents SET status='pending', error_code=NULL,
                error_message=NULL, updated_at=? WHERE job_id=? AND status='failed'
            """, (timestamp, job_id))
            db.execute("""
                UPDATE extraction_jobs SET status='queued', cancel_requested=0,
                workflow_error_code=NULL, workflow_error=NULL, completed_at=NULL, updated_at=?
                WHERE job_id=?
            """, (timestamp, job_id))
            _recompute_job(db, job_id)
            row = db.execute("SELECT * FROM extraction_jobs WHERE job_id=?", (job_id,)).fetchone()
            view = _job_view(db, row, detail=True)
            view["retriedDocuments"] = [r["document_id"] for r in failed]
            return view

    def fail_job_workflow(self, job_id, project_id, code, message):
        timestamp = now()
        with self.transaction(write=True) as db:
            _require_job(db, job_id, project_id)
            db.execute("""
                UPDATE extraction_jobs SET status='failed', workflow_error_code=?,
                workflow_error=?, completed_at=?, updated_at=? WHERE job_id=?
            """, (code, message, timestamp, timestamp, job_id))
            db.execute("""
                UPDATE extraction_documents SET status='failed', error_code=?, error_message=?,
                updated_at=? WHERE job_id=? AND status IN ('pending', 'running')
            """, (code, message, timestamp, job_id))
            _recompute_job(db, job_id)

    def set_comparison_workflow_error(self, run_id, project_id, code, message):
        self.fail_comparison_run(run_id, project_id, code, message)

    # -- cache / staleness ----------------------------------------------------

    def find_cache(self, project_id, document_id, content_hash, template_id,
                   model_name, prompt_version):
        """Return a reusable completed extraction_documents row, or None."""
        with self.transaction() as db:
            rows = db.execute("""
                SELECT * FROM extraction_documents
                WHERE project_id=? AND document_id=? AND content_hash=? AND template_id=?
                  AND model_name=? AND prompt_version=? AND stale=0
                  AND status IN ('completed', 'pending_review')
                ORDER BY updated_at DESC
            """, (project_id, document_id, content_hash, template_id,
                  model_name, prompt_version)).fetchall()
            for row in rows:
                if not _expired(row["updated_at"]):
                    return _job_document_view(row)
        return None

    def mark_cache_hit(self, job_id, project_id, document_id, cached):
        timestamp = now()
        with self.transaction(write=True) as db:
            _require_job(db, job_id, project_id)
            db.execute("""
                UPDATE extraction_documents SET status='pending_review', cache_hit=1,
                content_hash=?, template_id=?, model_name=?, prompt_version=?,
                warnings_count=?, field_count=?, payload=?, error_code=NULL, error_message=NULL,
                updated_at=? WHERE job_id=? AND document_id=?
            """, (cached.get("contentHash"), cached.get("templateId"), cached.get("modelName"),
                  cached.get("promptVersion"), cached.get("warningsCount", 0),
                  cached.get("fieldCount", 0), cached.get("payloadJson"), timestamp,
                  job_id, document_id))
            _recompute_job(db, job_id)

    def mark_document_stale(self, project_id, document_id):
        """Flag superseded auto rows after document content changed.

        Human-reviewed fields (verification_status != 'pending') and evidence
        referenced by them are never marked stale.
        """
        require_id(project_id)
        require_id(document_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            self._mark_stale(db, project_id, document_id, timestamp)

    @staticmethod
    def _mark_stale(db, project_id, document_id, timestamp):
        db.execute("""
            UPDATE extraction_fields SET stale=1, updated_at=?
            WHERE project_id=? AND document_id=? AND verification_status='pending' AND stale=0
        """, (timestamp, project_id, document_id))
        db.execute("""
            UPDATE extraction_experiments SET stale=1, updated_at=?
            WHERE project_id=? AND document_id=? AND stale=0
        """, (timestamp, project_id, document_id))
        db.execute("""
            UPDATE extraction_evidence SET stale=1, updated_at=?
            WHERE project_id=? AND document_id=? AND stale=0 AND evidence_key NOT IN (
                SELECT evidence_key FROM extraction_fields
                WHERE project_id=? AND document_id=? AND verification_status!='pending'
                  AND evidence_key IS NOT NULL)
        """, (timestamp, project_id, document_id, project_id, document_id))
        db.execute("""
            UPDATE extraction_documents SET stale=1, updated_at=?
            WHERE project_id=? AND document_id=? AND stale=0
        """, (timestamp, project_id, document_id))

    # -- extraction results ----------------------------------------------------

    def save_document_result(self, job_id, project_id, document_id, result, *, content_hash):
        """Persist one extract_document() result transactionally.

        Manual rows (verification_status != 'pending') are never overwritten.
        Returns counts for the n8n process callback response.
        """
        require_id(job_id)
        require_id(project_id)
        require_id(document_id)
        template_id = result.get("templateId") or ""
        model_name = result.get("modelName") or ""
        prompt_version = result.get("promptVersion") or ""
        cache_key = _cache_key(project_id, document_id, content_hash, template_id,
                               model_name, prompt_version)
        timestamp = now()
        fields = result.get("fields") or []
        experiments = result.get("experiments") or []
        evidence_map = result.get("evidenceMap") or {}
        warnings = result.get("warnings") or []
        with self.transaction(write=True) as db:
            job = _require_job(db, job_id, project_id)
            doc_row = db.execute(
                "SELECT * FROM extraction_documents WHERE job_id=? AND document_id=?",
                (job_id, document_id)).fetchone()
            if doc_row is None or doc_row["project_id"] != project_id:
                raise ApiError(404, "找不到该抽取文档。", "DOCUMENT_NOT_FOUND")
            if doc_row["status"] == "cancelled" or job["cancel_requested"]:
                return {"documentId": document_id, "status": "cancelled",
                        "verificationStatus": "pending", "warningsCount": len(warnings),
                        "skippedManual": 0, "fieldCount": 0}
            # Content changed since last extraction: retire superseded auto rows.
            changed = db.execute("""
                SELECT 1 FROM extraction_fields WHERE project_id=? AND document_id=?
                  AND stale=0 AND content_hash!='' AND content_hash!=? LIMIT 1
            """, (project_id, document_id, content_hash)).fetchone()
            if changed is not None:
                self._mark_stale(db, project_id, document_id, timestamp)

            for experiment in experiments:
                label = str(experiment.get("experimentId") or "")
                db.execute("""
                    INSERT INTO extraction_experiments
                    (experiment_id, project_id, document_id, job_id, experiment_label,
                     template_id, label, experiment_type, conditions, evidence_keys,
                     field_count, payload, stale, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    ON CONFLICT(project_id, document_id, experiment_label) DO UPDATE SET
                      job_id=excluded.job_id, template_id=excluded.template_id,
                      label=excluded.label, experiment_type=excluded.experiment_type,
                      conditions=excluded.conditions, evidence_keys=excluded.evidence_keys,
                      field_count=excluded.field_count, payload=excluded.payload,
                      stale=0, updated_at=excluded.updated_at
                """, (uuid4().hex, project_id, document_id, job_id, label, template_id,
                      str(experiment.get("label") or ""),
                      str(experiment.get("experimentType") or "unknown"),
                      _dumps(experiment.get("conditions") or {}),
                      _dumps(experiment.get("evidenceIds") or []),
                      int(experiment.get("fieldCount") or 0),
                      _dumps(experiment), timestamp, timestamp))

            manual_evidence_keys = {
                r["evidence_key"] for r in db.execute("""
                    SELECT DISTINCT evidence_key FROM extraction_fields
                    WHERE project_id=? AND document_id=? AND verification_status!='pending'
                      AND evidence_key IS NOT NULL
                """, (project_id, document_id)).fetchall()}
            for key, evidence in evidence_map.items():
                if key in manual_evidence_keys:
                    db.execute("""
                        INSERT OR IGNORE INTO extraction_evidence
                        (evidence_id, project_id, document_id, job_id, evidence_key, payload,
                         stale, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """, (uuid4().hex, project_id, document_id, job_id, key,
                          _dumps(evidence), timestamp, timestamp))
                    continue
                db.execute("""
                    INSERT INTO extraction_evidence
                    (evidence_id, project_id, document_id, job_id, evidence_key, payload,
                     stale, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                    ON CONFLICT(project_id, document_id, evidence_key) DO UPDATE SET
                      job_id=excluded.job_id, payload=excluded.payload, stale=0,
                      updated_at=excluded.updated_at
                """, (uuid4().hex, project_id, document_id, job_id, key,
                      _dumps(evidence), timestamp, timestamp))

            skipped_manual = 0
            seen_keys = set()
            for record in fields:
                experiment_label = str(record.get("experimentId") or "")
                field_name = str(record.get("field") or "")
                if not field_name:
                    continue
                seen_keys.add((experiment_label, field_name))
                existing = db.execute("""
                    SELECT field_id, verification_status FROM extraction_fields
                    WHERE project_id=? AND document_id=? AND experiment_label=? AND field_name=?
                      AND stale=0
                """, (project_id, document_id, experiment_label, field_name)).fetchone()
                if existing is not None and existing["verification_status"] != "pending":
                    skipped_manual += 1
                    db.execute("UPDATE extraction_fields SET stale=0 WHERE field_id=?",
                               (existing["field_id"],))
                    continue
                payload = dict(record)
                payload["verificationStatus"] = "pending"
                values = (project_id, document_id, job_id, template_id, experiment_label,
                          field_name, str(record.get("label") or ""),
                          str(record.get("group") or ""),
                          str(record.get("status") or "not_reported"),
                          _dumps(payload), cache_key, content_hash, model_name, prompt_version,
                          record.get("evidenceId"), timestamp, timestamp)
                if existing is not None:
                    db.execute("""
                        UPDATE extraction_fields SET job_id=?, template_id=?, field_label=?,
                          group_key=?, status=?, payload=?, cache_key=?, content_hash=?,
                          model_name=?, prompt_version=?, evidence_key=?, manual_value=NULL,
                          manual_unit=NULL, reviewer='', review_note='',
                          verification_status='pending', stale=0, updated_at=?
                        WHERE field_id=?
                    """, (job_id, template_id, str(record.get("label") or ""),
                          str(record.get("group") or ""),
                          str(record.get("status") or "not_reported"),
                          _dumps(payload), cache_key, content_hash, model_name, prompt_version,
                          record.get("evidenceId"), timestamp, existing["field_id"]))
                else:
                    db.execute("""
                        INSERT INTO extraction_fields
                        (field_id, project_id, document_id, job_id, template_id,
                         experiment_label, field_name, field_label, group_key, status,
                         payload, cache_key, content_hash, model_name, prompt_version,
                         evidence_key, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (uuid4().hex,) + values)
            # Auto rows from an earlier run that the new result no longer produces.
            current = db.execute("""
                SELECT field_id, experiment_label, field_name FROM extraction_fields
                WHERE project_id=? AND document_id=? AND template_id=?
                  AND verification_status='pending' AND stale=0
            """, (project_id, document_id, template_id)).fetchall()
            for row in current:
                if (row["experiment_label"], row["field_name"]) not in seen_keys:
                    db.execute("DELETE FROM extraction_fields WHERE field_id=?",
                               (row["field_id"],))

            doc_payload = {
                "title": result.get("title") or "",
                "reportId": result.get("reportId") or "",
                "docType": result.get("docType") or "",
                "documentSummary": result.get("documentSummary") or "",
                "extractionSource": result.get("extractionSource") or "",
                "parseQuality": result.get("parseQuality"),
                "warnings": warnings,
                "tokenUsage": result.get("tokenUsage"),
                "latencyMs": result.get("latencyMs"),
            }
            db.execute("""
                UPDATE extraction_documents SET status='pending_review', content_hash=?,
                template_id=?, model_name=?, prompt_version=?, warnings_count=?, field_count=?,
                payload=?, error_code=NULL, error_message=NULL, stale=0, updated_at=?
                WHERE job_id=? AND document_id=?
            """, (content_hash, template_id, model_name, prompt_version, len(warnings),
                  len(fields), _dumps(doc_payload), timestamp, job_id, document_id))
            _recompute_job(db, job_id)
            return {"documentId": document_id, "status": "pending_review",
                    "verificationStatus": "pending", "warningsCount": len(warnings),
                    "skippedManual": skipped_manual, "fieldCount": len(fields)}

    def mark_doc_failed(self, job_id, project_id, document_id, code, message):
        timestamp = now()
        with self.transaction(write=True) as db:
            _require_job(db, job_id, project_id)
            db.execute("""
                UPDATE extraction_documents SET status='failed', error_code=?, error_message=?,
                updated_at=? WHERE job_id=? AND document_id=? AND status NOT IN ('cancelled')
            """, (code, message, timestamp, job_id, document_id))
            _recompute_job(db, job_id)

    def mark_doc_skipped_cancelled(self, job_id, document_id):
        with self.transaction(write=True) as db:
            db.execute("""
                UPDATE extraction_documents SET status='cancelled', error_code='JOB_CANCELLED',
                error_message='任务已取消，未处理该文档。', updated_at=?
                WHERE job_id=? AND document_id=? AND status IN ('pending', 'running')
            """, (now(), job_id, document_id))
            _recompute_job(db, job_id)

    def job_cancel_requested(self, job_id):
        with self.transaction() as db:
            row = db.execute("SELECT cancel_requested, status FROM extraction_jobs WHERE job_id=?",
                             (job_id,)).fetchone()
            return bool(row and (row["cancel_requested"] or row["status"] == "cancelled"))

    def pending_document_ids(self, job_id, project_id):
        with self.transaction() as db:
            _require_job(db, job_id, project_id)
            rows = db.execute("""
                SELECT document_id FROM extraction_documents
                WHERE job_id=? AND status IN ('pending', 'running') ORDER BY rowid
            """, (job_id,)).fetchall()
            return [r["document_id"] for r in rows]

    # -- results / review ------------------------------------------------------

    def list_results(self, project_id, *, job_id=None, document_ids=None, template_id=None):
        require_id(project_id)
        with self.transaction() as db:
            if job_id is not None:
                require_id(job_id)
                job = _require_job(db, job_id, project_id)
                doc_set = _loads(job["document_ids"], [])
            elif document_ids:
                doc_set = list(dict.fromkeys(document_ids))
                for document_id in doc_set:
                    require_id(document_id)
            else:
                doc_set = [r["document_id"] for r in db.execute("""
                    SELECT DISTINCT document_id FROM extraction_fields
                    WHERE project_id=? AND stale=0
                """, (project_id,)).fetchall()]
            doc_info = _doc_info(db, project_id, doc_set)
            fields = []
            experiments = []
            evidence = []
            if doc_set:
                placeholders = ",".join("?" for _ in doc_set)
                params = [project_id] + doc_set
                template_clause = ""
                if template_id:
                    template_clause = " AND template_id=?"
                field_rows = db.execute(
                    f"SELECT * FROM extraction_fields WHERE project_id=? AND stale=0"
                    f" AND document_id IN ({placeholders}){template_clause}"
                    f" ORDER BY document_id, experiment_label, rowid",
                    params + ([template_id] if template_id else [])).fetchall()
                experiment_rows = db.execute(
                    f"SELECT * FROM extraction_experiments WHERE project_id=? AND stale=0"
                    f" AND document_id IN ({placeholders}){template_clause}"
                    f" ORDER BY document_id, experiment_label",
                    params + ([template_id] if template_id else [])).fetchall()
                evidence_rows = db.execute(
                    f"SELECT * FROM extraction_evidence WHERE project_id=? AND stale=0"
                    f" AND document_id IN ({placeholders}) ORDER BY document_id, evidence_key",
                    params).fetchall()
                experiment_conditions = {
                    (r["document_id"], r["experiment_label"]): _loads(r["conditions"], {})
                    for r in experiment_rows}
                fields = [_field_view(r, doc_info, experiment_conditions) for r in field_rows]
                for row in experiment_rows:
                    payload = _loads(row["payload"], {})
                    experiments.append({
                        "experimentId": row["experiment_id"],
                        "experimentLabel": row["experiment_label"],
                        "documentId": row["document_id"],
                        "templateId": row["template_id"],
                        "label": row["label"],
                        "experimentType": row["experiment_type"],
                        "conditions": _loads(row["conditions"], {}),
                        "evidenceKeys": _loads(row["evidence_keys"], []),
                        "fieldCount": row["field_count"],
                        "payload": payload,
                    })
                for row in evidence_rows:
                    payload = _loads(row["payload"], {})
                    evidence.append({
                        "evidenceId": row["evidence_id"],
                        "evidenceKey": row["evidence_key"],
                        "documentId": row["document_id"],
                        **payload,
                    })
            summary = {
                "documentCount": len(doc_set),
                "fieldCount": len(fields),
                "pendingReviewCount": sum(1 for f in fields if f["reviewStatus"] == "pending"),
                "acceptedCount": sum(1 for f in fields if f["reviewStatus"] == "accepted"),
                "modifiedCount": sum(1 for f in fields if f["reviewStatus"] == "modified"),
                "rejectedCount": sum(1 for f in fields if f["reviewStatus"] == "rejected"),
                "conflictedCount": sum(1 for f in fields if f["reviewStatus"] == "conflicted"),
                "missingCount": sum(1 for f in fields if f["extractionStatus"] == "not_reported"),
                "conflictingCount": sum(1 for f in fields if f["extractionStatus"] == "conflicting"),
                "evidenceCount": len(evidence),
            }
            documents = [doc_info.get(d, {"documentId": d}) for d in doc_set]
            return {"fields": fields, "experiments": experiments, "evidence": evidence,
                    "summary": summary, "documents": documents}

    def get_fields_by_ids(self, project_id, field_ids):
        require_id(project_id)
        views = []
        with self.transaction() as db:
            rows = []
            for field_id in field_ids:
                require_id(field_id)
                row = db.execute("SELECT * FROM extraction_fields WHERE field_id=?",
                                 (field_id,)).fetchone()
                if row is None or row["project_id"] != project_id:
                    raise ApiError(404, "找不到该字段。", "FIELD_NOT_FOUND")
                rows.append(row)
            doc_set = list({r["document_id"] for r in rows})
            doc_info = _doc_info(db, project_id, doc_set)
            conditions = {}
            for row in rows:
                exp = db.execute("""
                    SELECT conditions FROM extraction_experiments
                    WHERE project_id=? AND document_id=? AND experiment_label=?
                """, (project_id, row["document_id"], row["experiment_label"])).fetchone()
                conditions[(row["document_id"], row["experiment_label"])] = (
                    _loads(exp["conditions"], {}) if exp else {})
            views = [_field_view(r, doc_info, conditions) for r in rows]
        return views

    def review_field(self, field_id, project_id, *, action, reviewer="", comment="",
                     value=None, unit=None):
        require_id(field_id)
        require_id(project_id)
        if action not in REVIEW_ACTIONS:
            raise ApiError(400, "不支持的复核操作。", "INVALID_REVIEW_ACTION")
        new_status = REVIEW_ACTIONS[action]
        if new_status == "modified" and (value is None or str(value).strip() == ""):
            raise ApiError(400, "修改字段时必须提供新的值。", "MANUAL_VALUE_REQUIRED")
        manual_value = None if value is None else str(value)
        manual_unit = None if unit is None else str(unit)
        timestamp = now()
        with self.transaction(write=True) as db:
            row = db.execute("SELECT * FROM extraction_fields WHERE field_id=?",
                             (field_id,)).fetchone()
            if row is None or row["project_id"] != project_id:
                raise ApiError(404, "找不到该字段。", "FIELD_NOT_FOUND")
            previous = row["verification_status"]
            if new_status == "pending":
                manual_value = None
                manual_unit = None
            elif new_status != "modified":
                manual_value = row["manual_value"]
                manual_unit = row["manual_unit"]
            db.execute("""
                UPDATE extraction_fields SET verification_status=?, manual_value=?,
                manual_unit=?, reviewer=?, review_note=?, updated_at=? WHERE field_id=?
            """, (new_status, manual_value, manual_unit, str(reviewer or ""),
                  str(comment or ""), timestamp, field_id))
            review_id = uuid4().hex
            db.execute("""
                INSERT INTO extraction_reviews
                (review_id, project_id, field_id, document_id, job_id, action,
                 previous_status, new_status, manual_value, manual_unit, reviewer, comment,
                 created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (review_id, project_id, field_id, row["document_id"], row["job_id"],
                  action, previous, new_status, manual_value, manual_unit,
                  str(reviewer or ""), str(comment or ""), timestamp))
            updated = db.execute("SELECT * FROM extraction_fields WHERE field_id=?",
                                 (field_id,)).fetchone()
            doc_info = _doc_info(db, project_id, [updated["document_id"]])
            exp = db.execute("""
                SELECT conditions FROM extraction_experiments
                WHERE project_id=? AND document_id=? AND experiment_label=?
            """, (project_id, updated["document_id"], updated["experiment_label"])).fetchone()
            conditions = {(updated["document_id"], updated["experiment_label"]):
                          _loads(exp["conditions"], {}) if exp else {}}
            view = _field_view(updated, doc_info, conditions)
            view["reviewId"] = review_id
            view["previousStatus"] = previous
            return view

    def list_reviews(self, project_id, field_id):
        require_id(project_id)
        require_id(field_id)
        with self.transaction() as db:
            row = db.execute("SELECT project_id FROM extraction_fields WHERE field_id=?",
                             (field_id,)).fetchone()
            if row is None or row["project_id"] != project_id:
                raise ApiError(404, "找不到该字段。", "FIELD_NOT_FOUND")
            rows = db.execute("""
                SELECT * FROM extraction_reviews WHERE project_id=? AND field_id=?
                ORDER BY created_at, rowid
            """, (project_id, field_id)).fetchall()
            return [{
                "reviewId": r["review_id"], "fieldId": r["field_id"],
                "documentId": r["document_id"], "action": r["action"],
                "previousStatus": r["previous_status"], "newStatus": r["new_status"],
                "manualValue": r["manual_value"], "manualUnit": r["manual_unit"],
                "reviewer": r["reviewer"], "comment": r["comment"],
                "createdAt": r["created_at"],
            } for r in rows]

    # -- comparison -------------------------------------------------------------

    def create_comparison_run(self, project_id, *, document_ids, request_id=None,
                              use_workflow=False, title=""):
        require_id(project_id)
        document_ids = list(dict.fromkeys(document_ids))
        for document_id in document_ids:
            require_id(document_id)
        timestamp = now()
        with self.transaction(write=True) as db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            if request_id:
                existing = db.execute(
                    "SELECT * FROM comparison_runs WHERE project_id=? AND request_id=?",
                    (project_id, request_id)).fetchone()
                if existing is not None:
                    view = _run_view(existing)
                    view["reused"] = True
                    return view
            run_id = uuid4().hex
            db.execute("""
                INSERT INTO comparison_runs
                (run_id, project_id, request_id, status, document_ids, use_workflow, title,
                 created_at, updated_at)
                VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?)
            """, (run_id, project_id, request_id, _dumps(document_ids),
                  int(bool(use_workflow)), str(title or ""), timestamp, timestamp))
            row = db.execute("SELECT * FROM comparison_runs WHERE run_id=?", (run_id,)).fetchone()
            view = _run_view(row)
            view["reused"] = False
            return view

    def set_comparison_running(self, run_id):
        with self.transaction(write=True) as db:
            db.execute("""
                UPDATE comparison_runs SET status='running', updated_at=?
                WHERE run_id=? AND status='queued'
            """, (now(), run_id))

    def set_comparison_result(self, run_id, project_id, result):
        timestamp = now()
        counts = result.get("comparabilityCounts") or {}
        warnings = result.get("warnings") or []
        gaps = result.get("researchGaps") or {}
        gap_warnings = (gaps.get("forbiddenTermCheck") or {}).get("violations") or []
        warnings_count = len(warnings) + len(gap_warnings)
        with self.transaction(write=True) as db:
            row = _require_run(db, run_id, project_id)
            db.execute("""
                INSERT INTO comparison_results
                (result_id, project_id, run_id, payload, document_ids, comparability_counts,
                 ranking_allowed, warnings_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET payload=excluded.payload,
                  document_ids=excluded.document_ids,
                  comparability_counts=excluded.comparability_counts,
                  ranking_allowed=excluded.ranking_allowed,
                  warnings_count=excluded.warnings_count, updated_at=excluded.updated_at
            """, (uuid4().hex, project_id, run_id, _dumps(result), row["document_ids"],
                  _dumps(counts), int(bool(result.get("rankingAllowed"))), warnings_count,
                  timestamp, timestamp))
            db.execute("""
                UPDATE comparison_runs SET status='completed', error_code=NULL,
                error_message=NULL, completed_at=?, updated_at=? WHERE run_id=?
            """, (timestamp, timestamp, run_id))

    def fail_comparison_run(self, run_id, project_id, code, message):
        timestamp = now()
        with self.transaction(write=True) as db:
            _require_run(db, run_id, project_id)
            db.execute("""
                UPDATE comparison_runs SET status='failed', error_code=?, error_message=?,
                completed_at=?, updated_at=? WHERE run_id=?
            """, (code, message, timestamp, timestamp, run_id))

    def list_comparison_runs(self, project_id):
        require_id(project_id)
        with self.transaction() as db:
            rows = db.execute(
                "SELECT * FROM comparison_runs WHERE project_id=? ORDER BY created_at DESC, rowid DESC",
                (project_id,)).fetchall()
            return [_run_view(r) for r in rows]

    def get_comparison_run(self, run_id, project_id):
        require_id(run_id)
        require_id(project_id)
        with self.transaction() as db:
            row = _require_run(db, run_id, project_id)
            view = _run_view(row)
            result = db.execute("SELECT * FROM comparison_results WHERE run_id=?",
                                (run_id,)).fetchone()
            view["payload"] = _loads(result["payload"], {}) if result else None
            view["comparabilityCounts"] = _loads(result["comparability_counts"], {}) if result else {}
            view["rankingAllowed"] = bool(result["ranking_allowed"]) if result else False
            view["warningsCount"] = result["warnings_count"] if result else 0
            return view


# -- helpers ------------------------------------------------------------------


def _require_job(db, job_id, project_id):
    row = db.execute("SELECT * FROM extraction_jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None or row["project_id"] != project_id:
        raise ApiError(404, "找不到该抽取任务。", "JOB_NOT_FOUND")
    return row


def _require_run(db, run_id, project_id):
    row = db.execute("SELECT * FROM comparison_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None or row["project_id"] != project_id:
        raise ApiError(404, "找不到该对比分析。", "COMPARISON_NOT_FOUND")
    return row


def _recompute_job(db, job_id):
    row = db.execute("SELECT * FROM extraction_jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        return
    docs = db.execute("SELECT status FROM extraction_documents WHERE job_id=?",
                      (job_id,)).fetchall()
    statuses = [r["status"] for r in docs]
    done = sum(1 for s in statuses if s in DOC_DONE)
    failed = sum(1 for s in statuses if s == "failed")
    active = sum(1 for s in statuses if s not in DOC_TERMINAL)
    timestamp = now()
    if active:
        status = "running" if row["started_at"] else "queued"
        completed_at = None
    elif row["cancel_requested"]:
        status = "cancelled"
        completed_at = timestamp
    elif failed and done:
        status = "partial"
        completed_at = timestamp
    elif failed and not done:
        status = "failed"
        completed_at = timestamp
    elif statuses and all(s == "cancelled" for s in statuses):
        status = "cancelled"
        completed_at = timestamp
    else:
        status = "completed"
        completed_at = timestamp
    db.execute("""
        UPDATE extraction_jobs SET status=?, processed_documents=?, failed_documents=?,
        completed_at=COALESCE(?, completed_at), updated_at=? WHERE job_id=?
    """, (status, done, failed, completed_at, timestamp, job_id))


def _job_document_view(row):
    return {
        "id": row["id"],
        "jobId": row["job_id"],
        "documentId": row["document_id"],
        "projectId": row["project_id"],
        "status": row["status"],
        "contentHash": row["content_hash"],
        "templateId": row["template_id"],
        "modelName": row["model_name"],
        "promptVersion": row["prompt_version"],
        "cacheHit": bool(row["cache_hit"]),
        "stale": bool(row["stale"]),
        "warningsCount": row["warnings_count"],
        "fieldCount": row["field_count"],
        "errorCode": row["error_code"],
        "errorMessage": row["error_message"],
        "attemptCount": row["attempt_count"],
        "payloadJson": row["payload"],
        "payload": _loads(row["payload"], {}),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _field_counts(db, project_id, doc_set):
    if not doc_set:
        return {"pendingReviewFields": 0, "missingFields": 0, "conflictingFields": 0}
    placeholders = ",".join("?" for _ in doc_set)
    row = db.execute(f"""
        SELECT
          SUM(CASE WHEN verification_status='pending' THEN 1 ELSE 0 END),
          SUM(CASE WHEN status='not_reported' THEN 1 ELSE 0 END),
          SUM(CASE WHEN status='conflicting' OR verification_status='conflicted' THEN 1 ELSE 0 END)
        FROM extraction_fields
        WHERE project_id=? AND stale=0 AND document_id IN ({placeholders})
    """, [project_id] + list(doc_set)).fetchone()
    return {"pendingReviewFields": row[0] or 0, "missingFields": row[1] or 0,
            "conflictingFields": row[2] or 0}


def _job_view(db, row, detail=False):
    document_ids = _loads(row["document_ids"], [])
    view = {
        "jobId": row["job_id"],
        "projectId": row["project_id"],
        "requestId": row["request_id"],
        "status": row["status"],
        "mode": row["mode"],
        "template": row["template_id"],
        "templateId": row["template_id"],
        "model": row["model_name"],
        "modelName": row["model_name"],
        "promptVersion": row["prompt_version"],
        "useWorkflow": bool(row["use_workflow"]),
        "fieldGroups": _loads(row["field_groups"], []),
        "totalDocuments": row["total_documents"],
        "documentCount": row["total_documents"],
        "processedDocuments": row["processed_documents"],
        "processedDocs": row["processed_documents"],
        "failedDocuments": row["failed_documents"],
        "failedDocs": row["failed_documents"],
        "cancelRequested": bool(row["cancel_requested"]),
        "workflowError": row["workflow_error"],
        "workflowErrorCode": row["workflow_error_code"],
        "createdAt": row["created_at"],
        "startedAt": row["started_at"],
        "completedAt": row["completed_at"],
        "updatedAt": row["updated_at"],
    }
    view.update(_field_counts(db, row["project_id"], document_ids))
    if detail:
        docs = db.execute(
            "SELECT * FROM extraction_documents WHERE job_id=? ORDER BY rowid",
            (row["job_id"],)).fetchall()
        doc_views = [_job_document_view(r) for r in docs]
        for doc_view in doc_views:
            doc_view.pop("payloadJson", None)
        view["documents"] = doc_views
        view["documentIds"] = document_ids
        view["pendingDocumentIds"] = [d["document_id"] for d in docs
                                      if d["status"] in ("pending", "running", "queued", "failed")]
        requested = _loads(row["requested_fields"], None)
        if requested is not None:
            view["requestedFields"] = requested
    return view


def _run_view(row):
    return {
        "runId": row["run_id"],
        "id": row["run_id"],
        "projectId": row["project_id"],
        "requestId": row["request_id"],
        "status": row["status"],
        "documentIds": _loads(row["document_ids"], []),
        "useWorkflow": bool(row["use_workflow"]),
        "title": row["title"],
        "errorCode": row["error_code"],
        "errorMessage": row["error_message"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "completedAt": row["completed_at"],
    }


def _doc_info(db, project_id, doc_set):
    info = {}
    for document_id in doc_set:
        entry = {"documentId": document_id, "paperTitle": "", "title": "",
                 "filename": "", "reportId": ""}
        doc = db.execute(
            "SELECT filename FROM documents WHERE document_id=? AND project_id=?",
            (document_id, project_id)).fetchone()
        if doc is not None:
            entry["filename"] = doc["filename"]
        latest = db.execute("""
            SELECT payload FROM extraction_documents
            WHERE project_id=? AND document_id=? AND payload IS NOT NULL
            ORDER BY updated_at DESC LIMIT 1
        """, (project_id, document_id)).fetchone()
        payload = _loads(latest["payload"], {}) if latest else {}
        entry["reportId"] = payload.get("reportId") or ""
        entry["title"] = payload.get("title") or entry["filename"]
        entry["paperTitle"] = entry["title"]
        entry["documentSummary"] = payload.get("documentSummary") or ""
        info[document_id] = entry
    return info


def _field_view(row, doc_info, experiment_conditions):
    payload = _loads(row["payload"], {})
    info = doc_info.get(row["document_id"], {})
    status = row["verification_status"]
    value = payload.get("value")
    unit = payload.get("unit")
    if status == "modified" and row["manual_value"] is not None:
        value = row["manual_value"]
        if row["manual_unit"] is not None:
            unit = row["manual_unit"]
    evidence_key = row["evidence_key"]
    conditions = experiment_conditions.get(
        (row["document_id"], row["experiment_label"]), {})
    view = {
        "fieldId": row["field_id"],
        "id": row["field_id"],
        "jobId": row["job_id"],
        "projectId": row["project_id"],
        "documentId": row["document_id"],
        "paperTitle": info.get("paperTitle") or info.get("filename") or "",
        "title": info.get("title") or "",
        "filename": info.get("filename") or "",
        "reportId": info.get("reportId") or "",
        "templateId": row["template_id"],
        "experimentId": row["experiment_label"],
        "experimentLabel": row["experiment_label"],
        "condition": payload.get("context") or "",
        "conditions": conditions,
        "groupKey": row["group_key"],
        "group": row["group_key"],
        "fieldKey": row["field_name"],
        "field": row["field_name"],
        "fieldLabel": row["field_label"],
        "label": row["field_label"],
        "valueType": payload.get("valueType") or "",
        "isMetric": bool(payload.get("isMetric")),
        "value": value,
        "rawValue": payload.get("rawValue") if payload.get("rawValue") is not None else value,
        "rawUnit": payload.get("unit"),
        "unit": unit,
        "numericValue": payload.get("numericValue"),
        "normalizedValue": payload.get("normalizedValue"),
        "normalizedUnit": payload.get("normalizedUnit"),
        "extractionStatus": row["status"],
        "status": row["status"],
        "extractionSource": payload.get("extractionSource") or payload.get("source") or "",
        "reviewStatus": status,
        "verificationStatus": status,
        "evidenceId": evidence_key,
        "evidenceKey": evidence_key,
        "pageNumber": payload.get("pageNumber"),
        "quote": payload.get("quote") or "",
        "confidence": payload.get("confidence"),
        "note": row["review_note"],
        "reviewer": row["reviewer"],
        "manualValue": row["manual_value"],
        "manualUnit": row["manual_unit"],
        "autoValue": payload.get("value"),
        "autoUnit": payload.get("unit"),
        "modelName": row["model_name"],
        "promptVersion": row["prompt_version"],
        "contentHash": row["content_hash"],
        "stale": bool(row["stale"]),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if status == "modified" and row["manual_value"] is not None:
        view["rawValue"] = row["manual_value"]
        view["rawUnit"] = unit
    for key in ("range", "values", "candidates", "context", "tokens"):
        if key in payload:
            view[key] = payload[key]
    return view