"""SQLite persistence for search strategies, runs and candidates (same DB as projects)."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3
from uuid import uuid4

from workbench.services import search_strategy
from workbench.services.paper_search import doi_key, reference_key, screening_row_matches
from workbench.services.tasks import ApiError, require_id


SCHEMA = """
CREATE TABLE IF NOT EXISTS search_strategies (
    strategy_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    question TEXT NOT NULL,
    mode TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    strategy_json TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS search_runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    strategy_id TEXT,
    batch_id TEXT NOT NULL,
    query_en TEXT NOT NULL,
    query_zh TEXT NOT NULL,
    status TEXT NOT NULL,
    stats_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS search_run_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    source TEXT NOT NULL,
    query TEXT NOT NULL,
    limit_count INTEGER NOT NULL,
    offset_count INTEGER NOT NULL,
    next_cursor TEXT,
    total_hits INTEGER NOT NULL,
    fetched_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    error_message TEXT,
    retrieved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS search_candidates (
    candidate_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    title TEXT NOT NULL,
    authors TEXT NOT NULL,
    year TEXT NOT NULL,
    doi TEXT NOT NULL,
    abstract_text TEXT NOT NULL,
    journal TEXT NOT NULL,
    source_database TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    source_url TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    raw_query TEXT NOT NULL,
    source_map_json TEXT NOT NULL,
    fulltext_status TEXT NOT NULL,
    abstract_status TEXT NOT NULL,
    dedupe_status TEXT NOT NULL,
    matched_record_id TEXT,
    matched_report_id TEXT,
    imported INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS search_runs_project ON search_runs(project_id, created_at);
CREATE INDEX IF NOT EXISTS search_candidates_run ON search_candidates(run_id);
"""

_REPORT_ID = re.compile(r"R(\d{1,9})")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _strategy_response(row):
    stored = json.loads(row["strategy_json"])
    return {
        "strategyId": row["strategy_id"], "projectId": row["project_id"],
        "question": row["question"], "mode": row["mode"], "model": row["model"],
        "promptVersion": row["prompt_version"],
        "strategy": stored["strategy"], "fieldSources": stored.get("fieldSources"),
        "confirmed": bool(row["confirmed"]),
        "createdAt": row["created_at"], "updatedAt": row["updated_at"],
    }


def _run_summary(row):
    return {
        "runId": row["run_id"], "projectId": row["project_id"],
        "strategyId": row["strategy_id"], "batchId": row["batch_id"],
        "queryEn": row["query_en"], "queryZh": row["query_zh"],
        "status": row["status"], "stats": json.loads(row["stats_json"]),
        "createdAt": row["created_at"],
    }


def _source_response(row):
    return {
        "source": row["source"], "query": row["query"], "limit": row["limit_count"],
        "offset": row["offset_count"], "nextCursor": row["next_cursor"],
        "totalHits": row["total_hits"], "fetchedCount": row["fetched_count"],
        "status": row["status"], "errorCode": row["error_code"], "error": row["error_message"],
        "retrievedAt": row["retrieved_at"],
    }


def _candidate_response(row):
    doi = row["doi"]
    return {
        "candidateId": row["candidate_id"], "title": row["title"], "authors": row["authors"],
        "year": row["year"], "doi": doi, "abstractText": row["abstract_text"],
        "journal": row["journal"], "sourceDatabase": row["source_database"],
        "sources": json.loads(row["sources_json"]), "sourceUrl": row["source_url"],
        "retrievedAt": row["retrieved_at"], "batchId": row["batch_id"],
        "rawQuery": row["raw_query"], "sourceMap": json.loads(row["source_map_json"]),
        "fulltextStatus": row["fulltext_status"],
        "hasAbstract": bool(row["abstract_text"].strip()),
        "abstractEnriched": row["abstract_status"] == "enriched",
        "abstractStatus": row["abstract_status"], "dedupeStatus": row["dedupe_status"],
        "dedupeKey": doi or reference_key(row["title"], row["year"]),
        "matchedRecordId": row["matched_record_id"], "matchedReportId": row["matched_report_id"],
        "selected": not row["imported"] and row["dedupe_status"] != "existing_project_match",
        "imported": bool(row["imported"]),
    }


def _next_report_id(rows):
    used = {row.get("reportId", "") for row in rows}
    numbers = [int(match.group(1)) for row in rows
               if (match := _REPORT_ID.fullmatch(row.get("reportId", "") or ""))]
    number = max(numbers, default=0)
    while True:
        number += 1
        report_id = f"R{number:04d}"
        if report_id not in used:
            return report_id


class SearchStore:
    def __init__(self, db_path):
        self.path = db_path
        with closing(self.connect()) as db, db:
            db.executescript(SCHEMA)

    def connect(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    # ---- strategies ----

    def save_strategy(self, project_id, *, question, mode, model, prompt_version, strategy,
                      field_sources=None, confirmed=False):
        require_id(project_id)
        strategy_id, timestamp = uuid4().hex, now()
        stored = json.dumps({"strategy": strategy, "fieldSources": field_sources}, ensure_ascii=False)
        with closing(self.connect()) as db, db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            db.execute("""
                INSERT INTO search_strategies
                (strategy_id, project_id, question, mode, model, prompt_version, strategy_json,
                 confirmed, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (strategy_id, project_id, question, mode, model, prompt_version, stored,
                  int(confirmed), timestamp, timestamp))
            row = db.execute("SELECT * FROM search_strategies WHERE strategy_id=?", (strategy_id,)).fetchone()
        return _strategy_response(row)

    def get_strategy(self, strategy_id, project_id=None):
        require_id(strategy_id)
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM search_strategies WHERE strategy_id=?", (strategy_id,)).fetchone()
        if row is None:
            raise ApiError(404, "找不到该检索策略。")
        if project_id is not None and row["project_id"] != project_id:
            raise ApiError(409, "该检索策略不属于当前项目。", "PROJECT_MISMATCH")
        return _strategy_response(row)

    def update_strategy(self, strategy_id, project_id, strategy, confirmed):
        require_id(strategy_id)
        require_id(project_id)
        normalized = search_strategy.validate_strategy_payload(strategy)
        if not isinstance(confirmed, bool):
            raise ApiError(400, "confirmed 须为布尔值。")
        timestamp = now()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM search_strategies WHERE strategy_id=?", (strategy_id,)).fetchone()
            if row is None:
                raise ApiError(404, "找不到该检索策略。")
            if row["project_id"] != project_id:
                raise ApiError(409, "该检索策略不属于当前项目。", "PROJECT_MISMATCH")
            stored = json.dumps({"strategy": normalized,
                                 "fieldSources": {key: "manual" for key in search_strategy.STRATEGY_FIELDS}},
                                ensure_ascii=False)
            db.execute("""
                UPDATE search_strategies SET strategy_json=?, confirmed=?, updated_at=? WHERE strategy_id=?
            """, (stored, int(confirmed), timestamp, strategy_id))
            row = db.execute("SELECT * FROM search_strategies WHERE strategy_id=?", (strategy_id,)).fetchone()
        return _strategy_response(row)

    # ---- runs ----

    def save_run(self, project_id, *, strategy_id, batch_id, query_en, query_zh, status,
                 stats, sources, candidates):
        require_id(project_id)
        run_id, timestamp = uuid4().hex, now()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            db.execute("""
                INSERT INTO search_runs
                (run_id, project_id, strategy_id, batch_id, query_en, query_zh, status, stats_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (run_id, project_id, strategy_id, batch_id, query_en, query_zh, status,
                  json.dumps(stats, ensure_ascii=False), timestamp))
            for meta in sources:
                db.execute("""
                    INSERT INTO search_run_sources
                    (run_id, source, query, limit_count, offset_count, next_cursor, total_hits,
                     fetched_count, status, error_code, error_message, retrieved_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (run_id, meta["source"], meta["query"], meta["limit"], meta.get("offset", 0),
                      meta.get("nextCursor"), meta["totalHits"], meta["fetchedCount"],
                      meta["status"], meta.get("errorCode"), meta.get("error"),
                      meta.get("retrievedAt") or timestamp))
            for candidate in candidates:
                db.execute("""
                    INSERT INTO search_candidates
                    (candidate_id, run_id, project_id, title, authors, year, doi, abstract_text,
                     journal, source_database, sources_json, source_url, retrieved_at, batch_id,
                     raw_query, source_map_json, fulltext_status, abstract_status, dedupe_status,
                     matched_record_id, matched_report_id, imported, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (candidate["candidateId"], run_id, project_id, candidate["title"],
                      candidate["authors"], candidate["year"], candidate["doi"],
                      candidate["abstractText"], candidate["journal"], candidate["sourceDatabase"],
                      json.dumps(candidate["sources"], ensure_ascii=False), candidate["sourceUrl"],
                      candidate["retrievedAt"], candidate["batchId"], candidate["rawQuery"],
                      json.dumps(candidate["sourceMap"], ensure_ascii=False),
                      candidate["fulltextStatus"], candidate["abstractStatus"],
                      candidate["dedupeStatus"], candidate["matchedRecordId"],
                      candidate["matchedReportId"], int(candidate["imported"]), timestamp))
        return run_id

    def list_runs(self, project_id):
        require_id(project_id)
        with closing(self.connect()) as db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            rows = db.execute("""
                SELECT * FROM search_runs WHERE project_id=? ORDER BY created_at DESC, rowid DESC
            """, (project_id,)).fetchall()
        return {"runs": [_run_summary(row) for row in rows]}

    def get_run(self, run_id):
        require_id(run_id)
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM search_runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise ApiError(404, "找不到该检索批次。")
            result = _run_summary(row)
            result["sources"] = [
                _source_response(source) for source in db.execute(
                    "SELECT * FROM search_run_sources WHERE run_id=? ORDER BY id", (run_id,))
            ]
            result["candidates"] = [
                _candidate_response(candidate) for candidate in db.execute(
                    "SELECT * FROM search_candidates WHERE run_id=? ORDER BY rowid", (run_id,))
            ]
        return result

    # ---- import ----

    def import_candidates(self, project_id, run_id, revision, candidate_ids):
        require_id(project_id)
        require_id(run_id)
        if type(revision) is not int:
            raise ApiError(400, "导入时需要当前项目版本。")
        if (not isinstance(candidate_ids, list) or not candidate_ids
                or not all(isinstance(value, str) and value for value in candidate_ids)):
            raise ApiError(400, "candidateIds 须为非空的候选 ID 数组。")
        candidate_ids = list(dict.fromkeys(candidate_ids))
        added = merged = conflicts = skipped = searches_added = 0
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            project_row = db.execute("SELECT revision, payload FROM projects WHERE id=?",
                                     (project_id,)).fetchone()
            if project_row is None:
                raise ApiError(404, "找不到该项目。")
            if project_row["revision"] != revision:
                raise ApiError(409, "项目版本已变化，请刷新后再导入。", "REVISION_CONFLICT")
            run_row = db.execute("SELECT * FROM search_runs WHERE run_id=?", (run_id,)).fetchone()
            if run_row is None:
                raise ApiError(404, "找不到该检索批次。")
            if run_row["project_id"] != project_id:
                raise ApiError(409, "该检索批次不属于当前项目。", "PROJECT_MISMATCH")
            payload = json.loads(project_row["payload"])
            screening = payload.setdefault("screening", [])
            searches = payload.setdefault("searches", [])
            batch_id = run_row["batch_id"]

            for candidate_id in candidate_ids:
                row = db.execute("""
                    SELECT * FROM search_candidates WHERE candidate_id=? AND run_id=?
                """, (candidate_id, run_id)).fetchone()
                if row is None or row["imported"]:
                    skipped += 1
                    continue
                candidate = _candidate_response(row)
                doi = doi_key(candidate["doi"])
                title = (candidate["title"] or "").strip()
                ref = reference_key(title, candidate["year"]) if title else ""
                matched, conflict = None, False
                for existing in screening:
                    if screening_row_matches(doi, ref, existing):
                        matched = existing
                        break
                    existing_doi = doi_key(existing.get("identifier", ""))
                    if (doi and existing_doi and doi != existing_doi and ref
                            and ref == reference_key(existing.get("title", ""), existing.get("year", ""))):
                        conflict = True
                if matched is not None:
                    # Only fill empty fields; NEVER touch human review fields or non-empty values.
                    if not (matched.get("abstractText") or "").strip() and candidate["abstractText"]:
                        matched["abstractText"] = candidate["abstractText"]
                    if not (matched.get("identifier") or "").strip():
                        identifier = candidate["doi"] or candidate["sourceUrl"]
                        if identifier:
                            matched["identifier"] = identifier
                    batches = [part for part in re.split(r"\s*,\s*", matched.get("batch", "") or "") if part]
                    if batch_id not in batches:
                        batches.append(batch_id)
                        matched["batch"] = ", ".join(batches)
                    merged += 1
                else:
                    screening.append({
                        "id": uuid4().hex,
                        "reportId": _next_report_id(screening),
                        "title": title,
                        "identifier": candidate["doi"] or candidate["sourceUrl"] or "",
                        "year": candidate["year"] or "",
                        "batch": batch_id,
                        "retrieval": "待获取",
                        "abstractText": candidate["abstractText"] or "",
                    })
                    added += 1
                    if conflict:
                        conflicts += 1
                db.execute("UPDATE search_candidates SET imported=1 WHERE candidate_id=?", (candidate_id,))

            if added > 0 or merged > 0:
                platforms = {"openalex": "OpenAlex API", "crossref": "Crossref API", "ris": "RIS 导入"}
                for source in db.execute("SELECT * FROM search_run_sources WHERE run_id=? ORDER BY id",
                                         (run_id,)).fetchall():
                    if source["status"] == "failed":
                        continue
                    database = source["source"]
                    if any(item.get("batchId") == batch_id and item.get("database") == database
                           for item in searches):
                        continue
                    searches.append({
                        "id": uuid4().hex,
                        "batchId": batch_id,
                        "database": database,
                        "platform": platforms.get(database, database),
                        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        "query": source["query"] or "",
                        "limits": "",
                        "hits": str(source["total_hits"] or 0),
                        "export": "",
                        "operator": "ResearchFlow",
                        "alert": "",
                    })
                    searches_added += 1

            updated = db.execute("""
                UPDATE projects SET payload=?, revision=revision+1, updated=? WHERE id=? AND revision=?
            """, (json.dumps(payload, ensure_ascii=False), now(), project_id, revision))
            if updated.rowcount == 0:
                raise ApiError(409, "项目版本已变化，请刷新后再导入。", "REVISION_CONFLICT")
        return {"added": added, "merged": merged, "doiConflicts": conflicts, "skipped": skipped,
                "revision": revision + 1, "searchRecordsAdded": searches_added}