"""P4 full-text batch orchestration.

``FulltextOrchestrator`` glues together the full-text store, the deterministic
matcher, ``DocumentStore`` ingestion, project-level incremental indexing,
optional Zotero write-back and the scheduled sync runner.

Models/network clients are injected lazily so tests can supply local fakes and
production never needs to persist a write key or front-end URLs.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import md5
from importlib import import_module
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from workbench.services import fulltext_matcher as matcher
from workbench.services.documents import DEFAULT_MAX_BYTES
from workbench.services.fulltext_store import FulltextStore, _loads
from workbench.services.oa_downloader import oa_row_fields
from workbench.services.paper_search import doi_key
from workbench.services.tasks import ApiError, fingerprint, now, require_id, REQUEST_ID


DEFAULT_FULLTEXT_WEBHOOK_URL = "http://127.0.0.1:5678/webhook/researchflow-fulltext-sync"
OA_SOURCE_ORDER = ("direct_url", "openalex", "unpaywall", "pmc", "arxiv", "repository")
OA_SUCCESS_SOURCES = frozenset(OA_SOURCE_ORDER)
MANUAL_OA_CODES = frozenset({
    "OA_PAYWALL_OR_MANUAL", "OA_IDENTITY_MISMATCH", "OA_ENCRYPTED_PDF",
    "OA_LOGIN_REQUIRED", "OA_CAPTCHA_REQUIRED",
})
EXCLUDED_DECISIONS = ("排除",)


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _next_run_at(minutes, seconds=None):
    if seconds is not None:
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None and seconds > 0:
            return (datetime.now(timezone.utc)
                    + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    try:
        minutes = max(1, int(minutes or 1440))
    except (TypeError, ValueError):
        minutes = 1440
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _bool_option(options, *keys, default=False):
    for key in keys:
        if key in options:
            value = options.get(key)
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def _normalize_batch_options(data=None, **overrides):
    """Single option snapshot shared by preview_batch and start_batch (P4.7 §8).

    Explicit values (including ``False``) always win over defaults;
    ``localOnly=True`` forces ``allowOaDownload=False``.
    """
    payload = dict(data or {})
    payload.update({key: value for key, value in overrides.items() if value is not None})
    check_local = _bool_option(payload, "checkLocal", "check_local", default=True)
    local_only = _bool_option(payload, "localOnly", "local_only", default=False)
    allow_oa = _bool_option(payload, "allowOaDownload", "allow_oa_download", default=True)
    auto_index = _bool_option(payload, "autoIndex", "auto_index", default=True)
    writeback_enabled = _bool_option(payload, "writebackEnabled", "writeback_enabled",
                                     default=False)
    include_excluded = _bool_option(payload, "includeExcluded", "include_excluded",
                                    default=False)
    if local_only:
        allow_oa = False
    return {
        "checkLocal": check_local,
        "localOnly": local_only,
        "allowOaDownload": allow_oa,
        "autoIndex": auto_index,
        "writebackEnabled": writeback_enabled,
        "includeExcluded": include_excluded,
    }


def _row_is_excluded(row):
    return (row.get("abstractDecision") in EXCLUDED_DECISIONS
            or row.get("fullDecision") in EXCLUDED_DECISIONS)


def _first_key(container, *keys, default=None):
    if not isinstance(container, dict):
        return default
    for key in keys:
        if key in container and container[key] is not None:
            return container[key]
    return default


def _extract_key(value):
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict):
        return ""
    for key in ("itemKey", "key", "item_key", "parentItemKey",
                "attachmentItemKey", "attachmentKey", "attachment_key"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    data = value.get("data")
    if isinstance(data, dict):
        candidate = data.get("key")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    item = value.get("item")
    if isinstance(item, dict):
        return _extract_key(item)
    return ""


def _attachment_key(attachment):
    if not isinstance(attachment, dict):
        return ""
    return str(_first_key(attachment, "itemKey", "key", "attachmentKey", "attachment_key",
                          default="") or "").strip()


class FulltextOrchestrator:
    """Batch preview/execution, write-back preview/run and schedule runner."""

    def __init__(self, store, documents, retrieval, zotero_client=None,
                 oa_downloader=None, project_loader=None, project_saver=None):
        self.store = store if isinstance(store, FulltextStore) else FulltextStore(store)
        self.documents = documents
        self.retrieval = retrieval
        self.zotero_client = zotero_client
        self.oa_downloader = oa_downloader
        self.project_loader = project_loader
        self.project_saver = project_saver
        self._lock = threading.Lock()
        self._threads = {}

    # ------------------------------------------------------------------
    # Lazy / optional dependencies
    # ------------------------------------------------------------------
    def _get_zotero_client(self):
        if self.zotero_client is not None:
            return self.zotero_client
        try:
            module = import_module("workbench.services.zotero_client")
            client_cls = getattr(module, "ZoteroLocalClient")
            self.zotero_client = client_cls()
            return self.zotero_client
        except Exception as exc:  # noqa: BLE001 - dependency may not be installed yet
            raise ApiError(503, "Zotero 本地客户端不可用。", "ZOTERO_OFFLINE") from exc

    def _get_oa_downloader(self):
        if self.oa_downloader is not None:
            return self.oa_downloader
        try:
            module = import_module("workbench.services.oa_downloader")
            downloader_cls = getattr(module, "OADownloader")
            email = (
                os.getenv("RESEARCHFLOW_UNPAYWALL_EMAIL", "").strip()
                or os.getenv("UNPAYWALL_EMAIL", "").strip()
                or None
            )
            try:
                self.oa_downloader = downloader_cls(unpaywall_email=email)
            except TypeError:
                self.oa_downloader = downloader_cls()
            return self.oa_downloader
        except Exception as exc:  # noqa: BLE001
            raise ApiError(503, "开放全文下载服务不可用。", "OA_UNAVAILABLE") from exc

    def _get_retrieval(self):
        if self.retrieval is not None:
            return self.retrieval
        db_path = getattr(self.store, "db_path", None) or getattr(self.documents, "db_path", None)
        if db_path is None:
            raise ApiError(503, "增量索引服务尚未就绪。", "INDEX_UNAVAILABLE")
        try:
            module = import_module("workbench.services.retrieval")
            service_cls = getattr(module, "RetrievalService")
            self.retrieval = service_cls(db_path)
            return self.retrieval
        except Exception as exc:  # noqa: BLE001
            raise ApiError(503, "增量索引服务尚未就绪。", "INDEX_UNAVAILABLE") from exc

    # ------------------------------------------------------------------
    # Project access
    # ------------------------------------------------------------------
    def _load_project(self, project_id):
        require_id(project_id)
        loader = self.project_loader
        project = None
        if loader is not None:
            if hasattr(loader, "get") and callable(getattr(loader, "get")) and not callable(loader):
                project = loader.get(project_id)
            elif callable(loader):
                project = loader(project_id)
        else:
            try:
                with closing(self.store.connect()) as db:
                    row = db.execute(
                        "SELECT id, title, updated, revision, payload FROM projects WHERE id=?",
                        (project_id,),
                    ).fetchone()
                if row is not None:
                    payload = _loads(row["payload"], {})
                    if isinstance(payload, dict):
                        project = {
                            **payload,
                            "id": row["id"],
                            "title": row["title"],
                            "updated": row["updated"],
                            "revision": row["revision"],
                        }
            except Exception:  # noqa: BLE001 - a missing projects table behaves as not found
                project = None
        if project is None:
            raise ApiError(404, "找不到该项目。", "PROJECT_NOT_FOUND")
        if not isinstance(project, dict):
            project = dict(project)
        if not project.get("id"):
            project["id"] = project_id
        try:
            project["revision"] = int(project.get("revision") or 0)
        except (TypeError, ValueError):
            project["revision"] = 0
        return project

    def _project_rows(self, project):
        rows = project.get("screening") if isinstance(project, dict) else None
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def _rows_by_id(self, project):
        result = {}
        for row in self._project_rows(project):
            row_id = row.get("id")
            if isinstance(row_id, str) and row_id:
                result[row_id] = row
        return result

    def _linked_docs_by_row(self, project_id):
        try:
            documents = self.documents.list_documents(project_id)
        except Exception:  # noqa: BLE001
            return {}
        linked = {}
        if not isinstance(documents, list):
            return linked
        for doc in documents:
            if not isinstance(doc, dict):
                continue
            document_id = doc.get("documentId") or doc.get("document_id")
            links = doc.get("links") or []
            if not isinstance(links, list):
                continue
            for link in links:
                if not isinstance(link, dict):
                    continue
                row_id = link.get("screeningRowId") or link.get("screening_row_id")
                if row_id and str(row_id) not in linked:
                    linked[str(row_id)] = {
                        **doc, "documentId": document_id,
                    }
        return linked

    def _select_rows(self, project, row_ids, include_excluded):
        rows_by_id = self._rows_by_id(project)
        if row_ids is None:
            selected = list(rows_by_id.values())
        else:
            if isinstance(row_ids, str):
                row_ids = [row_ids]
            if not isinstance(row_ids, (list, tuple)):
                raise ApiError(400, "rowIds 须为数组。", "VALIDATION_ERROR")
            selected = []
            seen = set()
            for raw_id in row_ids:
                if not isinstance(raw_id, str) or not raw_id.strip():
                    raise ApiError(400, "筛选行 ID 无效。", "VALIDATION_ERROR")
                row_id = raw_id.strip()
                if row_id in seen:
                    continue
                seen.add(row_id)
                row = rows_by_id.get(row_id)
                if row is None:
                    raise ApiError(404, "找不到该筛选行。", "ROW_NOT_FOUND")
                selected.append(row)
        included, excluded = [], []
        for row in selected:
            if _row_is_excluded(row) and not include_excluded:
                excluded.append(row)
            else:
                included.append(row)
        return selected, included, excluded

    def _document_max_bytes(self):
        value = getattr(self.documents, "max_bytes", None)
        try:
            value = int(value) if value else DEFAULT_MAX_BYTES
        except (TypeError, ValueError):
            value = DEFAULT_MAX_BYTES
        return value

    def _fallback_manual_url(self, row):
        if not isinstance(row, dict):
            return None
        doi = doi_key(row.get("doi") or row.get("DOI") or "")
        if not doi:
            identifier = row.get("identifier")
            if isinstance(identifier, str) and (
                identifier.strip().lower().startswith("http")
                or identifier.strip().lower().startswith("doi:")
                or "10." in identifier
            ):
                doi = doi_key(identifier)
        if doi:
            return f"https://doi.org/{doi}"
        for key in ("pdfUrl", "pdf_url", "url", "fulltextUrl", "fulltext_url", "identifier"):
            value = row.get(key)
            if isinstance(value, str) and value.strip().lower().startswith("http"):
                return value.strip()
        return None

    # ------------------------------------------------------------------
    # Zotero collection reading
    # ------------------------------------------------------------------
    def _call_list_items(self, client, collection_key, binding, start=0, limit=100):
        library_type = binding.get("libraryType") or "user"
        library_id = binding.get("libraryId")
        if library_id is None:
            library_id = 0
        method = getattr(client, "list_collection_items", None)
        if method is None:
            raise ApiError(503, "Zotero 客户端暂不支持读取收藏夹。", "ZOTERO_OFFLINE")
        attempts = (
            {"library_type": library_type, "library_id": library_id, "start": start,
             "limit": limit, "fetch_attachments": True},
            {"library_type": library_type, "library_id": library_id},
            {},
        )
        last_error = None
        for kwargs in attempts:
            try:
                return method(collection_key, **kwargs)
            except TypeError as exc:
                last_error = exc
                continue
        raise last_error or TypeError("list_collection_items signature unsupported")

    def _fetch_all_collection_items(self, client, binding):
        collection_key = binding.get("collectionKey")
        if not collection_key:
            return []
        first = self._call_list_items(client, collection_key, binding, start=0, limit=100)
        if isinstance(first, list):
            return first
        if not isinstance(first, dict):
            return []
        items = list(first.get("items") or [])
        total = first.get("totalResults")
        has_more = first.get("hasMore")
        start = len(items)
        seen_keys = set()
        for item in items:
            key = matcher._item_key(item)
            if key:
                seen_keys.add(key.upper())
        pages = 0
        while pages < 50:
            if has_more is False:
                break
            if has_more is None:
                if not isinstance(total, int) or start >= total or not items:
                    break
            if not items:
                break
            pages += 1
            try:
                page = self._call_list_items(
                    client, collection_key, binding, start=start, limit=100
                )
            except Exception:  # noqa: BLE001 - partial first page is still useful
                break
            if isinstance(page, list):
                page_items = page
                page_has_more = False
                page_total = None
            elif isinstance(page, dict):
                page_items = list(page.get("items") or [])
                page_has_more = page.get("hasMore")
                page_total = page.get("totalResults")
            else:
                break
            new_items = 0
            for item in page_items:
                key = matcher._item_key(item)
                if key and key.upper() in seen_keys:
                    continue
                if key:
                    seen_keys.add(key.upper())
                items.append(item)
                new_items += 1
            start += len(page_items)
            has_more = page_has_more
            if page_total is not None:
                total = page_total
            if new_items == 0:
                break
        return items

    def _load_zotero_items(self, project_id, binding=None, *, prefer_live=True):
        binding = binding or self.store.get_binding(project_id)
        if not binding or not binding.get("collectionKey"):
            return [], {"status": "unbound", "errorCode": "ZOTERO_NOT_BOUND", "error": None}
        if binding.get("status") == "server_changed":
            return [], {"status": "server_changed", "errorCode": "ZOTERO_SERVER_CHANGED",
                        "error": "Zotero 实例已变化，请重新绑定收藏夹。"}
        error_code = None
        error_message = None
        cached = None
        # Without an injected client (tests may only seed the cache), prefer the
        # already cached collection over touching a real local Zotero instance.
        if prefer_live and self.zotero_client is None:
            cached = self.store.get_cached_items(project_id)
            if cached:
                return cached, {"status": "cache", "errorCode": None, "error": None}
        if prefer_live:
            try:
                client = self._get_zotero_client()
                items = self._fetch_all_collection_items(client, binding)
                return items, {"status": "live", "errorCode": None, "error": None}
            except ApiError as exc:
                error_code = exc.code or "ZOTERO_OFFLINE"
                error_message = str(exc)
            except Exception:  # noqa: BLE001
                error_code = "ZOTERO_OFFLINE"
                error_message = "Zotero 本地服务不可用。"
        if cached is None:
            cached = self.store.get_cached_items(project_id)
        status = "cache" if cached else ("offline" if error_code else "empty")
        return cached, {"status": status, "errorCode": error_code, "error": error_message}

    # ------------------------------------------------------------------
    # Matching preview
    # ------------------------------------------------------------------
    def _match_context(self, project_id, binding=None, *, prefer_live=True):
        items, zotero_status = self._load_zotero_items(
            project_id, binding, prefer_live=prefer_live
        )
        mappings = self.store.list_mappings(project_id)
        linked = self._linked_docs_by_row(project_id)
        return items, zotero_status, mappings, linked

    def _oa_source_plan(self, row, allow_oa_download):
        if not allow_oa_download:
            return [], {"requested": False, "reason": "未开启开放全文下载"}
        fields = oa_row_fields(row)
        row_doi = fields["doi"]
        direct = bool(fields["direct"])
        has_pmc = any(
            isinstance(row.get(key), str) and row.get(key).strip()
            for key in ("pmcid", "pmcId", "pmc_id")
        )
        has_arxiv = any(
            isinstance(row.get(key), str) and row.get(key).strip()
            for key in ("arxiv", "arxivId", "arxiv_id")
        )
        has_repo = any(
            isinstance(row.get(key), str) and row.get(key).strip().lower().startswith("http")
            for key in ("repository_url", "repositoryUrl", "repository_pdf_url",
                        "repositoryPdfUrl")
        )
        flags = {
            "direct_url": direct,
            "openalex": bool(row_doi),
            "unpaywall": bool(row_doi),
            "pmc": has_pmc or bool(row_doi),
            "arxiv": has_arxiv or bool(row_doi),
            "repository": has_repo or bool(row_doi),
        }
        sources = [source for source in OA_SOURCE_ORDER if flags.get(source)]
        return sources, {
            "requested": True,
            "unpaywallEmailConfigured": bool(self._unpaywall_email_configured()),
        }

    def _unpaywall_email_configured(self):
        if self.oa_downloader is not None:
            email = getattr(self.oa_downloader, "unpaywall_email", None)
            if email:
                return True
        return any(
            str(os.getenv(name, "")).strip()
            for name in ("RESEARCHFLOW_UNPAYWALL_EMAIL", "UNPAYWALL_EMAIL")
        )

    def _preview_item_for_match(self, row, match, *, allow_oa_download):
        row_id = str(row.get("id"))
        report_id = str(row.get("reportId") or "")
        status = match.get("matchStatus")
        method = match.get("matchMethod")
        attachment_key = match.get("attachmentKey")
        local_status = match.get("localPdfStatus") or "none"
        attachment = match.get("attachment")
        document_id = match.get("documentId")
        item = {
            "screeningRowId": row_id,
            "reportId": report_id,
            "title": matcher._clean_text(row.get("title")),
            "year": str(row.get("year") or ""),
            "doi": doi_key(row.get("doi") or row.get("DOI") or ""),
            "matchStatus": status,
            "matchMethod": method,
            "matchReason": match.get("reason") or "",
            "confidence": match.get("confidence", 0),
            "itemKey": match.get("itemKey"),
            "zoteroItemKey": match.get("zoteroItemKey"),
            "attachmentKey": attachment_key,
            "documentId": document_id,
            "attachmentStatus": match.get("attachmentStatus") or "none",
            "localPdfStatus": local_status,
            "candidates": match.get("candidates") or [],
            "attachmentCandidates": match.get("attachmentCandidates") or [],
            "manualConfirmed": bool(match.get("manualConfirmed")),
            "manualUrl": self._fallback_manual_url(row),
        }
        if method == "existing_doc" and document_id:
            item.update({
                "status": "already_linked",
                "action": "reuse_existing_doc",
                "hasLocalPdf": True,
                "zoteroLocalPdf": False,
                "reusableLocal": True,
                "needsDownload": False,
                "needsManual": False,
                "source": "existing_doc",
                "externalSources": [],
            })
            return item
        if status == "conflict":
            item.update({
                "status": "conflict",
                "action": "manual_confirm",
                "hasLocalPdf": False,
                "zoteroLocalPdf": False,
                "reusableLocal": False,
                "needsDownload": False,
                "needsManual": True,
                "source": "none",
                "externalSources": [],
            })
            return item
        if status in ("matched", "confirmed") and attachment_key:
            reusable = local_status in ("available", "local", "downloaded", "linked_external",
                                        "linked", "external")
            if not reusable and isinstance(attachment, dict):
                for key in ("path", "filePath", "localPath"):
                    if isinstance(attachment.get(key), str) and attachment.get(key):
                        reusable = True
                        break
            if reusable:
                item.update({
                    "status": "matched_local",
                    "action": "reuse_zotero_pdf",
                    "hasLocalPdf": True,
                    "zoteroLocalPdf": True,
                    "reusableLocal": True,
                    "needsDownload": False,
                    "needsManual": False,
                    "source": "zotero_local",
                    "externalSources": [],
                })
                return item
        # Matched/confirmed without a landed local attachment, or unmatched -> missing.
        sources, source_info = self._oa_source_plan(row, allow_oa_download)
        needs_download = bool(allow_oa_download and sources)
        item.update({
            "status": "missing_fulltext",
            "action": "download_oa" if needs_download else "manual_required",
            "hasLocalPdf": False,
            "zoteroLocalPdf": False,
            "reusableLocal": False,
            "needsDownload": needs_download,
            "needsManual": not needs_download,
            "source": "none",
            "externalSources": sources,
            "sourcePlan": source_info,
            "reason": (
                "缺少本地全文，将尝试开放全文来源" if needs_download
                else ("缺少本地全文，且未开启开放全文下载" if not allow_oa_download
                      else "缺少可用的公开全文查询标识，需人工获取")
            ),
        })
        return item

    def preview_batch(self, project_id, row_ids, *, allow_oa_download=None,
                      auto_index=None, writeback_enabled=None,
                      include_excluded=None, writeback_target_subpath=None,
                      check_local=None, local_only=None, options=None):
        # Strict scope: an empty/missing selection never expands to the ledger.
        if row_ids is None or (isinstance(row_ids, (list, tuple)) and not row_ids):
            raise ApiError(400, "请先勾选要处理的筛选行。", "NO_ROWS_SELECTED")
        normalized = _normalize_batch_options(
            options,
            allowOaDownload=allow_oa_download, autoIndex=auto_index,
            writebackEnabled=writeback_enabled, includeExcluded=include_excluded,
            checkLocal=check_local, localOnly=local_only,
        )
        allow_oa_download = normalized["allowOaDownload"]
        auto_index = normalized["autoIndex"]
        writeback_enabled = normalized["writebackEnabled"]
        include_excluded = normalized["includeExcluded"]
        if writeback_target_subpath is None and isinstance(options, dict):
            writeback_target_subpath = _first_key(
                options, "writebackTargetSubpath", "writeback_target_subpath"
            )
        project = self._load_project(project_id)
        selected_rows, included_rows, excluded_rows = self._select_rows(
            project, row_ids, include_excluded
        )
        binding = self.store.get_binding(project_id)
        items, zotero_status, mappings, linked = self._match_context(project_id, binding)
        match_result = matcher.match_rows_to_zotero(
            included_rows, items, existing_mappings=mappings,
            linked_docs_by_row=linked, include_excluded=True,
        )
        match_by_row = {entry["screeningRowId"]: entry for entry in match_result["items"]}
        preview_items = []
        for row in included_rows:
            match = match_by_row.get(str(row.get("id"))) or {
                "matchStatus": "unmatched", "matchMethod": "doi",
                "reason": "未找到可靠匹配", "confidence": 0,
            }
            preview_items.append(self._preview_item_for_match(
                row, match, allow_oa_download=allow_oa_download
            ))
        excluded_preview = []
        for row in excluded_rows:
            excluded_preview.append({
                "screeningRowId": str(row.get("id")),
                "reportId": str(row.get("reportId") or ""),
                "title": matcher._clean_text(row.get("title")),
                "status": "excluded",
                "action": "skip_excluded",
                "excluded": True,
                "reason": "已排除记录默认不处理",
                "needsManual": False,
                "needsDownload": False,
            })
        all_preview = preview_items + excluded_preview
        already_linked = [entry for entry in preview_items if entry["status"] == "already_linked"]
        local_zotero = [entry for entry in preview_items if entry["source"] == "zotero_local"]
        conflicts = [entry for entry in preview_items if entry["status"] == "conflict"]
        missing = [entry for entry in preview_items
                   if entry["status"] == "missing_fulltext"]
        to_download = [entry for entry in missing if entry["needsDownload"]]
        manual_required = [entry for entry in preview_items if entry["needsManual"]]
        unpaywall_configured = self._unpaywall_email_configured()
        summary = {
            "totalSelected": len(selected_rows),
            "selectedCount": len(selected_rows),
            "processableCount": len(included_rows),
            "includedCount": len(included_rows),
            "excludedCount": len(excluded_rows),
            "alreadyLinkedCount": len(already_linked),
            "existingDocumentCount": len(already_linked),
            "localZoteroPdfCount": len(local_zotero),
            "reusableLocalCount": len(already_linked) + len(local_zotero),
            "linkedCount": len(already_linked),
            "localPdfCount": len(local_zotero),
            "missingCount": len(missing),
            "missingFulltextCount": len(missing),
            "downloadCandidateCount": len(to_download),
            "downloadCount": len(to_download),
            "conflictCount": len(conflicts),
            "unmatchedCount": len(match_result["unmatched"]),
            "manualRequiredCount": len(manual_required),
            "needsManualCount": len(manual_required),
        }
        external_notes = [
            "仅对缺少本地全文的行尝试开放全文来源。",
            "外部查询仅发送 DOI 或公开检索标识，不发送整套台账或全文。",
            "尝试顺序：已有公开 PDF 直链、OpenAlex、Unpaywall、PMC、arXiv、公开机构库。",
        ]
        if not unpaywall_configured:
            external_notes.append(
                "未配置 RESEARCHFLOW_UNPAYWALL_EMAIL / UNPAYWALL_EMAIL，将显式跳过 Unpaywall（OA_UNPAYWALL_NO_EMAIL）。"
            )
        if not allow_oa_download:
            external_notes.append("本次未开启开放全文下载，缺失项将标记为待人工获取。")
        binding_view = None
        if binding:
            binding_view = {
                "serverId": binding.get("serverId"),
                "libraryId": binding.get("libraryId"),
                "collectionKey": binding.get("collectionKey"),
                "collectionName": binding.get("collectionName"),
                "status": binding.get("status"),
            }
        result = {
            "projectId": project_id,
            "totalRows": len(selected_rows),
            "selectedRowIds": [str(row.get("id")) for row in selected_rows],
            "items": preview_items,
            "preview": preview_items,
            "previewItems": preview_items,
            "processableItems": preview_items,
            "allItems": all_preview,
            "excluded": excluded_preview,
            "excludedItems": excluded_preview,
            "matches": match_result["items"],
            "matchSummary": match_result["summary"],
            "summary": summary,
            "counts": summary,
            "conflicts": conflicts,
            "missing": missing,
            "alreadyLinked": already_linked,
            "reusableLocal": already_linked + local_zotero,
            "zotero": {
                "binding": binding_view,
                "status": zotero_status.get("status"),
                "errorCode": zotero_status.get("errorCode"),
                "error": zotero_status.get("error"),
                "itemCount": len(items),
            },
            "externalSources": {
                "requested": bool(allow_oa_download),
                "order": list(OA_SOURCE_ORDER),
                "unpaywallEmailConfigured": unpaywall_configured,
                "notes": external_notes,
                "policy": "外部查询仅发送 DOI 或公开标识，不发送整套台账或全文。",
                "missingCount": len(missing),
                "downloadCandidateCount": len(to_download),
            },
            "options": dict(normalized),
            "generatedAt": now(),
        }
        if writeback_enabled:
            try:
                result["writeback"] = self.preview_writeback(
                    project_id,
                    [str(row.get("id")) for row in included_rows],
                    target_subpath=writeback_target_subpath,
                )
            except ApiError as exc:
                result["writeback"] = {
                    "available": False, "errorCode": exc.code, "error": str(exc),
                }
            result["writebackPreview"] = result["writeback"]
        return result

    # ------------------------------------------------------------------
    # Batch start / local thread / n8n trigger
    # ------------------------------------------------------------------
    def start_batch(self, project_id, row_ids, *, mode="local", allow_oa_download=None,
                    auto_index=None, writeback_enabled=None, writeback_confirmed=None,
                    include_excluded=None, request_id=None, run_async=True,
                    n8n_trigger=None, check_local=None, local_only=None,
                    writeback_target_subpath=None, options=None):
        require_id(project_id)
        if mode not in ("local", "n8n"):
            raise ApiError(400, "mode 仅支持 local 或 n8n。", "INVALID_MODE")
        # Strict scope: an empty/missing selection never expands to the ledger.
        if row_ids is None or (isinstance(row_ids, (list, tuple)) and not row_ids):
            raise ApiError(400, "请先勾选要处理的筛选行。", "NO_ROWS_SELECTED")
        raw_options = dict(options or {})
        if writeback_confirmed is not None:
            raw_options["writebackConfirmed"] = writeback_confirmed
        if writeback_target_subpath is not None:
            raw_options["writebackTargetSubpath"] = writeback_target_subpath
        normalized = _normalize_batch_options(
            raw_options,
            allowOaDownload=allow_oa_download, autoIndex=auto_index,
            writebackEnabled=writeback_enabled, includeExcluded=include_excluded,
            checkLocal=check_local, localOnly=local_only,
        )
        writeback_enabled = normalized["writebackEnabled"]
        include_excluded = normalized["includeExcluded"]
        writeback_confirmed = _bool_option(raw_options, "writebackConfirmed",
                                           "writeback_confirmed", default=False)
        writeback_target_subpath = _first_key(
            raw_options, "writebackTargetSubpath", "writeback_target_subpath"
        )
        if writeback_enabled and writeback_confirmed is not True:
            raise ApiError(400, "写回 Zotero 默认关闭，必须先预览并获得明确确认。",
                           "WRITEBACK_CONFIRM_REQUIRED")
        if request_id is not None:
            if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
                raise ApiError(400, "requestId 格式无效。", "INVALID_REQUEST")
        project = self._load_project(project_id)
        selected_rows, included_rows, excluded_rows = self._select_rows(
            project, row_ids, include_excluded
        )
        if not included_rows:
            raise ApiError(400, "没有可处理的筛选行。", "NO_ROWS_SELECTED")
        job_items = []
        for row in included_rows:
            job_items.append({
                "screeningRowId": str(row.get("id")),
                "reportId": str(row.get("reportId") or ""),
                "title": str(row.get("title") or ""),
                "doi": doi_key(row.get("doi") or row.get("DOI") or ""),
                "rowVersion": fingerprint(row),
            })
        options = {
            **normalized,
            "writebackConfirmed": bool(writeback_confirmed),
            "writebackTargetSubpath": writeback_target_subpath,
        }
        job = self.store.create_job(
            project_id, items=job_items, options=options, mode=mode,
            request_id=request_id, project_version=project.get("revision"),
        )
        job_id = job["jobId"]
        reused = bool(job.get("reused"))
        if reused:
            if mode == "local" and job.get("status") in ("queued", "running"):
                if self.store.pending_item_ids(job_id, project_id):
                    job = self._launch_local_job(job_id, project_id, run_async=run_async)
            elif mode == "n8n":
                job["n8nStatus"] = "reused"
            job["reused"] = True
            job["executionPath"] = job.get("mode") or mode
            return job
        if mode == "local":
            job = self._launch_local_job(job_id, project_id, run_async=run_async)
            job["reused"] = False
            job["executionPath"] = "local"
            return job
        # mode == "n8n": trigger external webhook with IDs and counts only.
        try:
            trigger_result = self._trigger_n8n(job, project_id, n8n_trigger)
        except ApiError as exc:
            self.store.update_job(
                job_id, project_id, errorCode=exc.code or "N8N_UNREACHABLE",
                errorMessage=str(exc),
            )
            raise
        job = self.store.get_job(job_id, project_id, include_items=True)
        job["n8nStatus"] = trigger_result.get("status", "triggered")
        job["executionPath"] = "n8n"
        job["reused"] = False
        job["n8nHttpStatus"] = trigger_result.get("httpStatus")
        return job

    def _launch_local_job(self, job_id, project_id, *, run_async):
        if run_async:
            self._spawn_local_thread(job_id, project_id)
            job = self.store.get_job(job_id, project_id, include_items=True)
            job["async"] = True
            job["threadStarted"] = True
            return job
        self._run_local_job(job_id, project_id)
        job = self.store.get_job(job_id, project_id, include_items=True)
        job["async"] = False
        job["threadStarted"] = False
        return job

    def _spawn_local_thread(self, job_id, project_id):
        with self._lock:
            thread = threading.Thread(
                target=self._run_local_job,
                args=(job_id, project_id),
                name=f"fulltext-{job_id[:8]}",
                daemon=True,
            )
            self._threads[job_id] = thread
        thread.start()

    def _run_local_job(self, job_id, project_id):
        try:
            # Recover interrupted "running" items from a previous process before resuming.
            for item in self.store.list_job_items(job_id, project_id):
                if item["overallStatus"] == "running":
                    self.store.update_item(
                        job_id, item["itemId"], project_id,
                        overallStatus="pending", reason="断点恢复，重新处理",
                    )
            for item_id in self.store.pending_item_ids(job_id, project_id):
                job = self.store.get_job(job_id, project_id, include_items=False)
                if job.get("cancelled") or job.get("status") == "cancelled":
                    break
                self.process_item(job_id, item_id, project_id)
                job = self.store.get_job(job_id, project_id, include_items=False)
                if job.get("cancelled") or job.get("status") == "cancelled":
                    break
            final_job = self.store.get_job(job_id, project_id, include_items=False)
            if not final_job.get("cancelled") and final_job.get("status") != "cancelled":
                self.finalize_job(job_id, project_id)
            else:
                # Cancelled jobs still finalize so counters/status stay consistent.
                self.finalize_job(job_id, project_id)
        except Exception as exc:  # noqa: BLE001 - never leak a stuck running job
            try:
                job = self.store.get_job(job_id, project_id, include_items=False)
                if job.get("status") not in ("completed", "partial_success", "failed", "cancelled"):
                    self.store.update_job(
                        job_id, project_id, status="failed",
                        errorCode=getattr(exc, "code", None) or "INTERNAL_ERROR",
                        errorMessage=str(exc) if isinstance(exc, ApiError) else "批量任务执行失败。",
                    )
            except Exception:  # noqa: BLE001
                pass
        finally:
            with self._lock:
                self._threads.pop(job_id, None)

    def _n8n_payload(self, job):
        return {
            "jobId": job["jobId"],
            "projectId": job["projectId"],
            "status": job.get("status") or "queued",
            "counts": {
                "total": int(job.get("totalItems") or 0),
                "pending": int(job.get("pendingItems") or 0),
                "processed": int(job.get("processedItems") or 0),
                "completed": int(job.get("succeededItems") or 0),
                "failed": int(job.get("failedItems") or 0),
                "manualRequired": int(job.get("manualRequiredItems") or 0),
                "cancelled": int(job.get("cancelledItems") or 0),
            },
        }

    def _trigger_n8n(self, job, project_id, n8n_trigger=None):
        payload = self._n8n_payload(job)
        if callable(n8n_trigger):
            return self._call_n8n_trigger_callable(n8n_trigger, payload, job, project_id)
        url = None
        token = os.getenv("RESEARCHFLOW_WEBHOOK_TOKEN", "")
        if isinstance(n8n_trigger, str) and n8n_trigger.strip():
            url = n8n_trigger.strip()
        elif isinstance(n8n_trigger, dict):
            url = str(n8n_trigger.get("url") or "").strip() or None
            token = str(n8n_trigger.get("token") or token)
        if not url:
            url = (
                os.getenv("RESEARCHFLOW_FULLTEXT_WEBHOOK_URL", "").strip()
                or DEFAULT_FULLTEXT_WEBHOOK_URL
            )
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in (
            "127.0.0.1", "localhost", "::1"
        ):
            raise ApiError(503, "n8n Webhook 仅允许本机回环地址。", "N8N_UNREACHABLE")
        if not token:
            raise ApiError(503, "缺少 RESEARCHFLOW_WEBHOOK_TOKEN，无法触发 n8n 全文同步工作流。",
                           "N8N_UNREACHABLE")
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-ResearchFlow-Token": token},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=8) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status in (401, 403):
                raise ApiError(503, "n8n 全文同步 Webhook 鉴权失败，请检查令牌配置。",
                               "N8N_UNREACHABLE") from exc
            if status == 404:
                raise ApiError(503, "n8n 全文同步工作流尚未导入或未激活（workflows/07-fulltext-sync.json）。",
                               "N8N_UNREACHABLE") from exc
            raise ApiError(503, f"n8n 全文同步 Webhook 返回 HTTP {status}。",
                           "N8N_UNREACHABLE") from exc
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            raise ApiError(503, "n8n 服务未启动或不可达，无法执行 n8n 全文同步工作流。",
                           "N8N_UNREACHABLE") from exc
        if status not in (200, 201, 202):
            raise ApiError(503, f"n8n 全文同步 Webhook 返回 HTTP {status}。",
                           "N8N_UNREACHABLE")
        return {"status": "triggered", "httpStatus": status, "payload": payload}

    def _call_n8n_trigger_callable(self, trigger, payload, job, project_id):
        job_id = job["jobId"]
        try:
            signature = inspect.signature(trigger)
            params = list(signature.parameters.values())
            positional = [
                param for param in params
                if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
            ]
            has_varargs = any(param.kind == param.VAR_POSITIONAL for param in params)
            names = [param.name.lower() for param in positional]
        except (TypeError, ValueError):
            positional, names, has_varargs = [], [], False
        if not positional and not has_varargs:
            result = trigger()
        elif len(positional) == 1:
            if "job" in names[0] and "payload" not in names[0]:
                result = trigger(job_id)
            else:
                result = trigger(payload)
        elif len(positional) >= 3:
            result = trigger(job_id, project_id, payload)
        elif "job" in names[0] and "project" in names[1]:
            result = trigger(job_id, project_id)
        elif "job" in names[0] and any(
            token in names[1] for token in ("payload", "body", "data", "event")
        ):
            result = trigger(job_id, payload)
        else:
            try:
                result = trigger(payload)
            except TypeError:
                result = trigger(job_id, project_id)
        if isinstance(result, dict):
            return {
                "status": result.get("status") or "triggered",
                "httpStatus": result.get("httpStatus") or result.get("statusCode"),
                "result": result,
            }
        return {"status": "triggered", "httpStatus": None,
                "result": result}

    def _cancel_requested(self, job_id, project_id):
        try:
            job = self.store.get_job(job_id, project_id, include_items=False)
        except ApiError:
            return True
        return bool(job.get("cancelled") or job.get("status") == "cancelled")

    # ------------------------------------------------------------------
    # Per-item processing
    # ------------------------------------------------------------------
    def _fail_item(self, job_id, item_id, project_id, row, *, error_code, error_message,
                   manual_required=False, download_status=None, reason=None,
                   manual_url=None, source="none", zotero_item_key=None,
                   attachment_key=None):
        overall = "manual_required" if manual_required else "failed"
        self.store.update_item(
            job_id, item_id, project_id,
            overallStatus=overall,
            downloadStatus=download_status or overall,
            ingestStatus="skipped",
            linkStatus="skipped",
            writebackStatus="skipped",
            errorCode=error_code,
            errorMessage=error_message,
            reason=reason or error_message,
            manualUrl=manual_url or self._fallback_manual_url(row),
            source=source,
            zoteroItemKey=zotero_item_key,
            attachmentKey=attachment_key,
        )
        return self.store.get_job_item(job_id, item_id, project_id)

    def _store_mapping(self, project_id, binding, row, match, document_id,
                       attachment_key=None, match_method=None, manual_confirmed=None):
        if not match or not match.get("itemKey"):
            return None
        method = match_method or match.get("matchMethod") or "manual"
        if method not in ("binding_key", "zotero_uri", "doi", "title_year", "manual"):
            method = "manual"
        status = "confirmed" if (
            manual_confirmed if manual_confirmed is not None else match.get("manualConfirmed")
        ) else "matched"
        try:
            return self.store.save_mapping(project_id, {
                "screeningRowId": str(row.get("id")),
                "reportId": str(row.get("reportId") or ""),
                "serverId": binding.get("serverId") if binding else match.get("serverId"),
                "libraryId": binding.get("libraryId") if binding else match.get("libraryId"),
                "itemKey": match.get("itemKey"),
                "attachmentKey": attachment_key if attachment_key is not None
                else (match.get("attachmentKey") or ""),
                "documentId": document_id,
                "matchMethod": method,
                "matchStatus": status,
                "confidence": match.get("confidence", 1.0),
                "reason": match.get("reason") or "",
                "manualConfirmed": bool(manual_confirmed) if manual_confirmed is not None
                else bool(match.get("manualConfirmed")),
            })
        except ApiError:
            return None

    def _upload_document(self, project_id, row, filename, content):
        max_bytes = self._document_max_bytes()
        if len(content) > max_bytes:
            raise ApiError(413, f"PDF 文件超过 {max_bytes // (1024 * 1024)} MB 上限。",
                           "OA_TOO_LARGE")
        if not content.startswith(b"%PDF-"):
            raise ApiError(400, "文件不是有效的 PDF。", "OA_NOT_PDF")
        kwargs = {
            "screening_row_id": str(row.get("id")),
            "report_id": str(row.get("reportId") or ""),
            "content_type": "application/pdf",
        }
        try:
            return self.documents.upload_pdf(
                project_id, filename or "fulltext.pdf", content, **kwargs
            )
        except TypeError:
            kwargs.pop("content_type", None)
            return self.documents.upload_pdf(
                project_id, filename or "fulltext.pdf", content, **kwargs
            )

    def _resolve_zotero_attachment(self, client, binding, attachment):
        resolver = getattr(client, "resolve_attachment_path", None)
        allowed_dirs = binding.get("allowedLinkedDirs") if binding else None
        kwargs = {
            "library_type": (binding or {}).get("libraryType") or "user",
            "library_id": (binding or {}).get("libraryId") if binding else 0,
            "allowed_linked_dirs": allowed_dirs,
        }
        result = None
        if resolver is not None:
            for attempt in (
                {key: value for key, value in kwargs.items() if value is not None},
                {"library_type": kwargs["library_type"], "library_id": kwargs["library_id"]},
                {},
            ):
                try:
                    result = resolver(attachment, **attempt)
                    break
                except TypeError:
                    continue
        else:
            # Test doubles may supply the resolved path directly on the attachment.
            for key in ("path", "filePath", "localPath"):
                value = attachment.get(key) if isinstance(attachment, dict) else None
                if isinstance(value, str) and value:
                    result = {"ok": True, "path": value}
                    break
        if isinstance(result, str):
            result = {"ok": True, "path": result}
        if not isinstance(result, dict):
            return {"ok": False, "errorCode": "ZOTERO_ATTACHMENT_MISSING",
                    "error": "无法解析 Zotero 附件本地路径。"}
        return result

    def _read_local_attachment(self, path_value):
        if not path_value:
            return None, "未找到本地附件路径。", "ZOTERO_ATTACHMENT_MISSING"
        raw = str(path_value)
        if raw.startswith("file://"):
            raw = urllib.request.url2pathname(urllib.parse.urlsplit(raw).path)
        path = Path(raw)
        try:
            if not path.is_file():
                return None, "Zotero 附件尚未下载到本地，标记为待同步。", "ZOTERO_ATTACHMENT_MISSING"
            size = path.stat().st_size
            max_bytes = self._document_max_bytes()
            if size > max_bytes:
                return None, "本地附件超过 PDF 大小上限。", "OA_TOO_LARGE"
            with path.open("rb") as handle:
                content = handle.read(max_bytes + 1)
        except OSError:
            return None, "无法读取 Zotero 本地附件。", "ZOTERO_ATTACHMENT_MISSING"
        if len(content) > max_bytes:
            return None, "本地附件超过 PDF 大小上限。", "OA_TOO_LARGE"
        if not content.startswith(b"%PDF-"):
            return None, "Zotero 附件不是有效 PDF。", "OA_NOT_PDF"
        return content, None, None

    def _mark_document_success(self, job_id, item_id, project_id, row, result,
                               source, reason, match=None, attachment_key=None,
                               binding=None, match_method=None):
        document_id = result.get("documentId") or result.get("document_id")
        needs_ocr = bool(result.get("ocrRequired") or result.get("status") == "needs_ocr")
        deduplicated = bool(result.get("deduplicated"))
        final_reason = reason + ("（按项目与内容哈希去重并补充关联）" if deduplicated else "")
        self.store.update_item(
            job_id, item_id, project_id,
            documentId=document_id,
            source=source,
            downloadStatus="completed",
            ingestStatus="completed",
            linkStatus="completed",
            overallStatus="completed",
            needsOcr=needs_ocr,
            reason=final_reason,
            errorCode=None,
            errorMessage=None,
            manualUrl=None,
            zoteroItemKey=(match or {}).get("itemKey"),
            attachmentKey=attachment_key if attachment_key is not None
            else (match or {}).get("attachmentKey"),
        )
        if match and match.get("itemKey"):
            self._store_mapping(
                project_id, binding, row, match, document_id,
                attachment_key=attachment_key, match_method=match_method,
            )
        job = self.store.get_job(job_id, project_id, include_items=False)
        options = job.get("options") or {}
        if _bool_option(options, "writebackEnabled", "writeback_enabled", default=False):
            self._process_item_writeback(job_id, item_id, project_id, row, document_id)
        return self.store.get_job_item(job_id, item_id, project_id)

    def process_item(self, job_id, item_id, project_id):
        require_id(project_id)
        job = self.store.get_job(job_id, project_id, include_items=False)
        item = self.store.get_job_item(job_id, item_id, project_id)
        if job.get("cancelled") or job.get("status") == "cancelled" \
                or item.get("overallStatus") == "cancelled":
            if item.get("overallStatus") in ("pending", "running"):
                self.store.update_item(
                    job_id, item_id, project_id, overallStatus="cancelled",
                    downloadStatus="cancelled", ingestStatus="cancelled",
                    linkStatus="cancelled", indexStatus="cancelled",
                    writebackStatus="cancelled", errorCode="JOB_CANCELLED",
                    errorMessage="任务已取消。", reason="任务已取消，未处理该项。",
                )
                item = self.store.get_job_item(job_id, item_id, project_id)
            return item
        if item.get("overallStatus") in ("completed", "manual_required", "failed", "skipped"):
            return item
        claimed = self.store.claim_item(job_id, item_id, project_id)
        if not claimed.get("claimed"):
            return self.store.get_job_item(job_id, item_id, project_id)
        item = claimed
        row = None
        try:
            if self._cancel_requested(job_id, project_id):
                self.store.update_item(
                    job_id, item_id, project_id, overallStatus="cancelled",
                    downloadStatus="cancelled", ingestStatus="cancelled",
                    linkStatus="cancelled", indexStatus="cancelled",
                    writebackStatus="cancelled", errorCode="JOB_CANCELLED",
                    errorMessage="任务已取消。", reason="任务已取消，未处理该项。",
                )
                return self.store.get_job_item(job_id, item_id, project_id)
            # 1) Project and row version checks.
            project = self._load_project(project_id)
            job_version = job.get("projectVersion")
            if job_version is not None and int(project.get("revision") or 0) != int(job_version):
                return self._fail_item(
                    job_id, item_id, project_id, row,
                    error_code="VERSION_CONFLICT",
                    error_message="项目版本已变化，请重新预览后再执行。",
                    reason="项目版本已变化，拒绝静默覆盖。",
                )
            rows_by_id = self._rows_by_id(project)
            row = rows_by_id.get(item["screeningRowId"])
            if row is None:
                return self._fail_item(
                    job_id, item_id, project_id, row,
                    error_code="VERSION_CONFLICT",
                    error_message="筛选行已不存在，请重新预览后再执行。",
                    reason="筛选行已不存在。",
                )
            if item.get("rowVersion") is not None and fingerprint(row) != item.get("rowVersion"):
                return self._fail_item(
                    job_id, item_id, project_id, row,
                    error_code="VERSION_CONFLICT",
                    error_message="筛选行内容已变化，请重新预览后再执行。",
                    reason="筛选行版本已变化，拒绝静默覆盖。",
                )
            if self._cancel_requested(job_id, project_id):
                self.store.update_item(
                    job_id, item_id, project_id, overallStatus="cancelled",
                    downloadStatus="cancelled", ingestStatus="cancelled",
                    linkStatus="cancelled", indexStatus="cancelled",
                    writebackStatus="cancelled", errorCode="JOB_CANCELLED",
                    errorMessage="任务已取消。", reason="任务已取消，未处理该项。",
                )
                return self.store.get_job_item(job_id, item_id, project_id)
            options = job.get("options") or {}
            allow_oa = _bool_option(options, "allowOaDownload", "allow_oa_download", default=True)
            if _bool_option(options, "localOnly", "local_only", default=False):
                allow_oa = False
            check_local = _bool_option(options, "checkLocal", "check_local", default=True)

            # 2) Already linked local document -> reuse directly.
            linked = self._linked_docs_by_row(project_id)
            existing_doc = linked.get(str(row.get("id")))
            if existing_doc is not None:
                document_id = existing_doc.get("documentId") or existing_doc.get("document_id")
                needs_ocr = bool(existing_doc.get("ocrRequired") or existing_doc.get("ocr_required"))
                self.store.update_item(
                    job_id, item_id, project_id,
                    documentId=document_id, source="existing_doc",
                    downloadStatus="skipped", ingestStatus="skipped",
                    linkStatus="completed", overallStatus="completed",
                    needsOcr=needs_ocr, reason="复用已关联的本地全文文档",
                    errorCode=None, errorMessage=None, manualUrl=None,
                )
                job = self.store.get_job(job_id, project_id, include_items=False)
                if _bool_option(job.get("options") or {}, "writebackEnabled", "writeback_enabled",
                                default=False):
                    self._process_item_writeback(job_id, item_id, project_id, row, document_id)
                return self.store.get_job_item(job_id, item_id, project_id)

            # 3) Bound Zotero collection with a reliable, conflict-free match.
            binding = self.store.get_binding(project_id)
            match = None
            zotero_missing_reason = (
                "尚未绑定 Zotero 收藏夹"
                if not binding else "已绑定收藏夹中未找到可靠匹配条目"
            )
            if check_local and binding and binding.get("collectionKey") \
                    and binding.get("status") != "server_changed":
                items, _ = self._load_zotero_items(project_id, binding, prefer_live=True)
                if items:
                    try:
                        client = self._get_zotero_client()
                    except ApiError:
                        client = None
                    match_result = matcher.match_rows_to_zotero(
                        [row], items,
                        existing_mappings=self.store.list_mappings(project_id),
                        linked_docs_by_row={}, include_excluded=True,
                    )
                    match = match_result["items"][0] if match_result["items"] else None
                if match and match.get("matchStatus") == "conflict":
                    return self._fail_item(
                        job_id, item_id, project_id, row,
                        error_code="MATCH_CONFLICT",
                        error_message=match.get("reason") or "匹配存在冲突，需人工确认。",
                        manual_required=True, download_status="skipped",
                        reason=match.get("reason") or "匹配存在冲突，需人工确认。",
                        zotero_item_key=match.get("itemKey"),
                        attachment_key=match.get("attachmentKey"),
                    )
                if match and match.get("matchStatus") in ("matched", "confirmed"):
                    self.store.update_item(
                        job_id, item_id, project_id,
                        zoteroItemKey=match.get("itemKey"),
                        attachmentKey=match.get("attachmentKey"),
                    )
                    if match.get("attachmentKey"):
                        attachment = match.get("attachment") or {}
                        resolved = self._resolve_zotero_attachment(
                            client, binding, attachment
                        ) if client is not None else {
                            "ok": False, "errorCode": "ZOTERO_OFFLINE",
                            "error": "Zotero 客户端不可用。",
                        }
                        if resolved.get("ok"):
                            content, read_error, read_code = self._read_local_attachment(
                                resolved.get("path") or resolved.get("filePath")
                            )
                            if content is not None:
                                filename = (
                                    resolved.get("filename")
                                    or (attachment or {}).get("filename")
                                    or (attachment or {}).get("title")
                                    or f"{match.get('itemKey')}.pdf"
                                )
                                try:
                                    result = self._upload_document(
                                        project_id, row, filename, content
                                    )
                                except ApiError as exc:
                                    result = None
                                    upload_error = exc
                                if result is not None:
                                    return self._mark_document_success(
                                        job_id, item_id, project_id, row, result,
                                        "zotero_local", "复用 Zotero 本地 PDF 附件",
                                        match=match,
                                        attachment_key=match.get("attachmentKey"),
                                        binding=binding,
                                    )
                                return self._fail_item(
                                    job_id, item_id, project_id, row,
                                    error_code=upload_error.code or "INGEST_FAILED",
                                    error_message=str(upload_error),
                                    manual_required=False, download_status="failed",
                                    reason="本地附件入库失败。",
                                    source="zotero_local",
                                    zotero_item_key=match.get("itemKey"),
                                    attachment_key=match.get("attachmentKey"),
                                )
                            zotero_missing_reason = read_error or "本地附件不可用。"
                        else:
                            error_code = resolved.get("errorCode") or "ZOTERO_ATTACHMENT_MISSING"
                            zotero_missing_reason = (
                                resolved.get("error") or "Zotero 本地附件无法解析。"
                            )
                            if error_code == "ZOTERO_PATH_FORBIDDEN" and not allow_oa:
                                return self._fail_item(
                                    job_id, item_id, project_id, row,
                                    error_code=error_code,
                                    error_message=zotero_missing_reason,
                                    manual_required=True, download_status="manual_required",
                                    reason=zotero_missing_reason,
                                    zotero_item_key=match.get("itemKey"),
                                    attachment_key=match.get("attachmentKey"),
                                )
                    else:
                        zotero_missing_reason = "匹配到的 Zotero 条目没有正文 PDF 附件。"
                elif match and match.get("matchStatus") == "unmatched":
                    zotero_missing_reason = "未在 Zotero 收藏夹中找到可靠匹配。"
            elif binding and binding.get("status") == "server_changed":
                zotero_missing_reason = "Zotero 实例已变化，需重新绑定收藏夹。"
            elif not check_local:
                zotero_missing_reason = "本次仅联网获取，未检查 Zotero 本地附件。"

            # 4) Missing local full text -> optional OA download.
            if allow_oa:
                if self._cancel_requested(job_id, project_id):
                    self.store.update_item(
                        job_id, item_id, project_id, overallStatus="cancelled",
                        downloadStatus="cancelled", ingestStatus="cancelled",
                        linkStatus="cancelled", indexStatus="cancelled",
                        writebackStatus="cancelled", errorCode="JOB_CANCELLED",
                        errorMessage="任务已取消。", reason="任务已取消，未处理该项。",
                    )
                    return self.store.get_job_item(job_id, item_id, project_id)
                try:
                    downloader = self._get_oa_downloader()
                except ApiError as exc:
                    return self._fail_item(
                        job_id, item_id, project_id, row,
                        error_code=exc.code or "OA_UNAVAILABLE",
                        error_message=str(exc), manual_required=True,
                        download_status="manual_required",
                        reason=zotero_missing_reason + " 开放全文下载服务不可用。",
                        zotero_item_key=(match or {}).get("itemKey"),
                        attachment_key=(match or {}).get("attachmentKey"),
                    )
                return self._process_oa_download(
                    job_id, item_id, project_id, row, downloader, binding,
                    match, zotero_missing_reason,
                )

            # 5) No OA download allowed -> manual required with original link.
            return self._fail_item(
                job_id, item_id, project_id, row,
                error_code="MANUAL_REQUIRED",
                error_message="缺少本地全文，且未开启开放全文下载，请人工补传或添加到 Zotero。",
                manual_required=True, download_status="skipped",
                reason=zotero_missing_reason,
                zotero_item_key=(match or {}).get("itemKey"),
                attachment_key=(match or {}).get("attachmentKey"),
            )
        except ApiError as exc:
            error_code = exc.code or "ITEM_FAILED"
            return self._fail_item(
                job_id, item_id, project_id, row,
                error_code=error_code, error_message=str(exc),
                manual_required=error_code in ("ZOTERO_PATH_FORBIDDEN",),
                reason=str(exc),
            )
        except Exception:  # noqa: BLE001 - a single item must never block the batch
            return self._fail_item(
                job_id, item_id, project_id, row,
                error_code="INTERNAL_ERROR",
                error_message="处理该全文任务项时发生内部错误。",
                reason="处理该全文任务项时发生内部错误。",
            )

    def _cancel_watcher(self, job_id, project_id):
        event = threading.Event()
        stop = threading.Event()

        def watch():
            while not stop.wait(0.5):
                if self._cancel_requested(job_id, project_id):
                    event.set()
                    return

        thread = threading.Thread(target=watch, daemon=True)
        thread.start()
        return event, stop, thread

    def _process_oa_download(self, job_id, item_id, project_id, row, downloader,
                             binding, match, zotero_missing_reason):
        payload = {
            "id": str(row.get("id")),
            "reportId": str(row.get("reportId") or ""),
            "title": str(row.get("title") or ""),
            "doi": str(row.get("doi") or row.get("DOI") or ""),
            "year": str(row.get("year") or ""),
            "authors": str(row.get("authors") or ""),
            "identifier": str(row.get("identifier") or ""),
            "url": str(row.get("url") or ""),
            "pdfUrl": str(row.get("pdfUrl") or row.get("pdf_url") or ""),
        }
        for key in (
            "direct_url", "directUrl", "fulltextUrl", "pmcid", "pmcId", "pmc_id",
            "arxiv", "arxivId", "arxiv_id", "repository_url", "repositoryUrl",
            "repository_pdf_url", "repositoryPdfUrl",
        ):
            value = row.get(key)
            if isinstance(value, str) and value.strip():
                payload[key] = value.strip()
        event, stop, _thread = self._cancel_watcher(job_id, project_id)
        try:
            fetch = getattr(downloader, "fetch_fulltext", None)
            if fetch is None:
                result = {"ok": False, "errorCode": "OA_UNAVAILABLE",
                          "error": "开放全文下载服务不支持 fetch_fulltext。"}
            else:
                try:
                    result = fetch(payload, cancel_event=event)
                except TypeError:
                    result = fetch(payload)
                except Exception as exc:  # noqa: BLE001
                    code = getattr(exc, "code", None) or "OA_DOWNLOAD_FAILED"
                    result = {"ok": False, "errorCode": code,
                              "error": str(exc) if isinstance(exc, ApiError)
                              else "开放全文下载失败。"}
        finally:
            stop.set()
        if event.is_set() or self._cancel_requested(job_id, project_id):
            self.store.update_item(
                job_id, item_id, project_id, overallStatus="cancelled",
                downloadStatus="cancelled", ingestStatus="cancelled",
                linkStatus="cancelled", indexStatus="cancelled",
                writebackStatus="cancelled", errorCode="JOB_CANCELLED",
                errorMessage="任务已取消。", reason="下载过程中任务被取消。",
            )
            return self.store.get_job_item(job_id, item_id, project_id)
        if not isinstance(result, dict):
            result = {"ok": False, "errorCode": "OA_DOWNLOAD_FAILED",
                      "error": "开放全文下载返回格式无效。"}
        if isinstance(result.get("result"), dict):
            merged = {**result, **result["result"]}
            result = merged
        content = None
        for key in ("content", "pdfContent", "pdfBytes", "bytes", "data"):
            value = result.get(key)
            if isinstance(value, (bytes, bytearray, memoryview)):
                content = bytes(value)
                break
        if content is None:
            for key in ("path", "filePath", "tempPath", "tempFile"):
                value = result.get(key)
                if isinstance(value, str) and value:
                    try:
                        path = Path(value)
                        if path.is_file():
                            size = path.stat().st_size
                            if size > self._document_max_bytes():
                                result = {
                                    **result, "ok": False, "errorCode": "OA_TOO_LARGE",
                                    "error": "开放全文文件超过大小上限。",
                                }
                                break
                            content = path.read_bytes()
                            if len(content) > self._document_max_bytes():
                                result = {
                                    **result, "ok": False, "errorCode": "OA_TOO_LARGE",
                                    "error": "开放全文文件超过大小上限。",
                                }
                                content = None
                            break
                    except OSError:
                        continue
        error_code = str(result.get("errorCode") or result.get("code") or "").strip()
        ok = (
            result.get("ok") is True
            or result.get("success") is True
            or result.get("status") in ("ok", "success", "completed", "downloaded", "found")
        )
        if content is not None and not error_code and result.get("ok") is not False:
            ok = True
        if ok and content is not None:
            max_bytes = self._document_max_bytes()
            if len(content) > max_bytes:
                result = {**result, "ok": False, "errorCode": "OA_TOO_LARGE",
                          "error": "开放全文文件超过大小上限。"}
                content = None
            elif not content.startswith(b"%PDF-"):
                result = {**result, "ok": False, "errorCode": "OA_NOT_PDF",
                          "error": "下载内容不是有效 PDF（可能是登录页）。"}
                content = None
        if ok and content is not None:
            raw_source = str(result.get("source") or result.get("sourceDatabase") or "").lower()
            source_alias = {
                "direct_url": "direct_url", "direct-url": "direct_url", "direct": "direct_url",
                "url": "direct_url", "openalex": "openalex", "unpaywall": "unpaywall",
                "pmc": "pmc", "pubmed": "pmc", "pubmed_central": "pmc", "arxiv": "arxiv",
                "repository": "repository", "institutional_repository": "repository",
                "institution": "repository", "institutional": "repository",
            }
            source = source_alias.get(raw_source, "repository")
            filename = (
                result.get("filename") or result.get("fileName")
                or f"{row.get('reportId') or row.get('id') or 'fulltext'}.pdf"
            )
            try:
                upload_result = self._upload_document(project_id, row, filename, content)
            except ApiError as exc:
                code = exc.code or "OA_DOWNLOAD_FAILED"
                if code == "PDF_TOO_LARGE":
                    code = "OA_TOO_LARGE"
                elif code in ("INVALID_PDF", "PDF_CORRUPT"):
                    code = "OA_NOT_PDF"
                manual = code in ("OA_TOO_LARGE", "OA_NOT_PDF", "PDF_TOO_LARGE")
                return self._fail_item(
                    job_id, item_id, project_id, row,
                    error_code=code, error_message=str(exc),
                    manual_required=manual, download_status=manual and "manual_required" or "failed",
                    reason="开放全文入库失败：" + str(exc),
                    manual_url=result.get("manualUrl") or result.get("manual_url"),
                    source=source, zotero_item_key=(match or {}).get("itemKey"),
                    attachment_key=(match or {}).get("attachmentKey"),
                )
            if result.get("needsOcr") or result.get("needs_ocr") or result.get("ocrRequired"):
                upload_result = dict(upload_result)
                upload_result["ocrRequired"] = True
            return self._mark_document_success(
                job_id, item_id, project_id, row, upload_result, source,
                f"通过 {source} 获取开放全文"
                + (f"（{zotero_missing_reason}）" if zotero_missing_reason else ""),
                match=match,
                attachment_key=(match or {}).get("attachmentKey"),
                binding=binding,
            )
        error_code = error_code or "OA_DOWNLOAD_FAILED"
        manual_required = bool(
            result.get("manualRequired") or result.get("requiresManual")
            or result.get("status") == "manual_required"
            or error_code in MANUAL_OA_CODES
        )
        error_message = (
            result.get("error") or result.get("errorMessage") or result.get("message")
            or "没有找到可用的开放全文来源，请人工获取。"
        )
        manual_url = result.get("manualUrl") or result.get("manual_url") \
            or self._fallback_manual_url(row)
        return self._fail_item(
            job_id, item_id, project_id, row,
            error_code=error_code, error_message=str(error_message),
            manual_required=manual_required,
            download_status="manual_required" if manual_required else "failed",
            reason="开放全文获取失败：" + str(error_message),
            manual_url=manual_url,
            zotero_item_key=(match or {}).get("itemKey"),
            attachment_key=(match or {}).get("attachmentKey"),
        )

    def _process_item_writeback(self, job_id, item_id, project_id, row, document_id):
        """Write back one successfully ingested document; failures never roll back."""
        try:
            binding = self.store.get_binding(project_id)
            if not binding or binding.get("status") == "server_changed":
                self.store.update_item(
                    job_id, item_id, project_id, writebackStatus="skipped",
                    reason="写回已跳过：Zotero 未绑定或实例已变化。",
                )
                return
            client = self._get_zotero_client()
            try:
                self._assert_write_authorized(client, binding)
            except ApiError as exc:
                self.store.update_item(
                    job_id, item_id, project_id, writebackStatus="skipped",
                    reason=f"写回已跳过：{exc.code or 'ZOTERO_WRITE_REQUIRED'}（缺少写入授权）。",
                )
                return
            targets = self._resolve_writeback_targets(
                project_id, [document_id], project=None
            )
            job = self.store.get_job(job_id, project_id, include_items=False)
            options = job.get("options") or {}
            items, _ = self._load_zotero_items(project_id, binding, prefer_live=True)
            target_collection = binding.get("collectionKey")
            subpath = _first_key(
                options, "writebackTargetSubpath", "writeback_target_subpath", default=None
            )
            if subpath:
                target_collection, _ = self._ensure_target_collection(
                    client, binding, target_collection, subpath
                )
            results = self._execute_writeback_targets(
                project_id, targets, binding, target_collection, client, items,
                job_id=job_id,
            )
            summary = results["summary"]
            if summary.get("failed") or summary.get("conflict"):
                writeback_status = "failed"
            elif summary.get("uploadedAttachments") or summary.get("existingAttachments") \
                    or summary.get("reusedParents") or summary.get("createdParents"):
                writeback_status = "completed"
            else:
                writeback_status = "skipped"
            self.store.update_item(
                job_id, item_id, project_id, writebackStatus=writeback_status,
                reason=("已写回 Zotero。" if writeback_status == "completed"
                        else "写回 Zotero 失败，但已入库文档保持不变。" if writeback_status == "failed"
                        else "没有需要写回的附件。"),
            )
        except Exception as exc:  # noqa: BLE001 - write-back never rolls back ingestion
            code = getattr(exc, "code", None) or "WRITEBACK_FAILED"
            try:
                self.store.update_item(
                    job_id, item_id, project_id, writebackStatus="failed",
                    reason=f"写回 Zotero 失败：{code}，已入库文档保持不变。",
                )
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # Finalize and indexing
    # ------------------------------------------------------------------
    def finalize_job(self, job_id, project_id):
        require_id(project_id)
        job = self.store.get_job(job_id, project_id, include_items=True)
        items = job.get("items") or []
        pending = [item for item in items
                   if item["overallStatus"] in ("pending", "running")]
        if pending:
            # Items are still queued: report honestly without marking complete.
            result = dict(job)
            result.update({
                "finalized": False,
                "alreadyFinalized": False,
                "pendingItems": len(pending),
                "indexTriggered": False,
            })
            return result
        already_terminal = job.get("status") in ("completed", "partial_success",
                                                 "failed", "cancelled")
        already_index_settled = job.get("indexStatus") in ("completed", "failed",
                                                            "skipped", "triggered")
        if already_terminal and already_index_settled:
            result = dict(job)
            result.update({
                "finalized": True,
                "alreadyFinalized": True,
                "indexTriggered": job.get("indexStatus") in ("completed", "failed", "triggered"),
                "indexScope": ("project_incremental"
                               if job.get("indexStatus") in ("completed", "failed", "triggered")
                               else "none"),
            })
            return result
        if job.get("indexStatus") == "triggering":
            result = dict(job)
            result.update({
                "finalized": already_terminal,
                "alreadyFinalized": True,
                "indexInProgress": True,
                "indexTriggered": True,
                "indexScope": "project_incremental",
            })
            return result

        counts = {
            "completed": 0, "failed": 0, "manual_required": 0,
            "cancelled": 0, "skipped": 0,
        }
        for item in items:
            status = item["overallStatus"]
            if status in counts:
                counts[status] += 1
        total = len(items)
        if job.get("cancelled") or counts["cancelled"] == total and total > 0:
            final_status = "cancelled"
        elif counts["completed"] == total:
            final_status = "completed"
        elif counts["completed"] > 0:
            final_status = "partial_success"
        elif total == 0:
            final_status = "completed"
        else:
            final_status = "failed"
        job = self.store.update_job(job_id, project_id, status=final_status)
        items = job.get("items") or []
        options = job.get("options") or {}
        auto_index = _bool_option(options, "autoIndex", "auto_index", default=False)
        completed_items = [
            item for item in items
            if item["overallStatus"] == "completed" and item.get("documentId")
        ]
        changed_items = [
            item for item in completed_items
            if item.get("source") not in ("existing_doc", None, "")
        ]
        indexable_items = [item for item in changed_items if not item.get("needsOcr")]
        index_triggered = False
        index_result_summary = None
        skip_reason = None
        if not auto_index:
            skip_reason = "auto_index_disabled"
            job = self.store.set_index_result(
                job_id, project_id, index_job_id=None, index_status="skipped",
                skip_reason=skip_reason,
            )
            self._mark_item_index_statuses(items, index_status="skipped")
        elif not changed_items:
            skip_reason = "no_new_or_changed_documents"
            job = self.store.set_index_result(
                job_id, project_id, index_job_id=None, index_status="skipped",
                skip_reason=skip_reason,
            )
            self._mark_item_index_statuses(items, index_status="skipped")
        elif not indexable_items:
            skip_reason = "scanned_only_requires_ocr"
            job = self.store.set_index_result(
                job_id, project_id, index_job_id=None, index_status="skipped",
                skip_reason=skip_reason,
            )
            self._mark_item_index_statuses(
                items, index_status="skipped", only_document_ids={
                    item["documentId"] for item in completed_items
                }
            )
        elif not self.store.claim_index_trigger(job_id, project_id):
            # Another finalize callback already owns the single project index trigger.
            job = self.store.get_job(job_id, project_id, include_items=True)
            result = dict(job)
            result.update({
                "finalized": True,
                "alreadyFinalized": True,
                "indexInProgress": job.get("indexStatus") == "triggering",
                "indexTriggered": job.get("indexStatus") in ("triggering", "triggered", "completed"),
                "indexScope": "project_incremental",
            })
            return result
        else:
            index_triggered = True
            retrieval = None
            index_job_id = None
            index_status = "failed"
            try:
                retrieval = self._get_retrieval()
                index_fn = getattr(retrieval, "index_project", None)
                if index_fn is None:
                    create_fn = getattr(retrieval, "create_index_job", None)
                    if create_fn is None:
                        raise ApiError(503, "增量索引服务不可用。", "INDEX_UNAVAILABLE")
                    index_response = create_fn(
                        project_id, action="incremental", mode="local"
                    )
                else:
                    try:
                        index_response = index_fn(
                            project_id, action="incremental", execution_mode="local"
                        )
                    except TypeError:
                        try:
                            index_response = index_fn(project_id, action="incremental")
                        except TypeError:
                            index_response = index_fn(project_id)
                if isinstance(index_response, dict):
                    index_job_id = (
                        index_response.get("jobId") or index_response.get("job_id")
                        or index_response.get("indexJobId")
                    )
                    response_status = str(index_response.get("status") or "").lower()
                    if response_status in ("completed", "partial", "partial_success",
                                           "success", "queued", "running", "triggered"):
                        index_status = "completed"
                    elif response_status in ("failed", "error"):
                        index_status = "failed"
                    else:
                        index_status = "completed"
                    index_result_summary = {
                        "jobId": index_job_id,
                        "status": response_status or "completed",
                        "counts": {
                            "total": index_response.get("totalDocs")
                            or index_response.get("total_docs") or 0,
                            "processed": index_response.get("processedDocs")
                            or index_response.get("processed_docs") or 0,
                            "skipped": index_response.get("skippedDocs")
                            or index_response.get("skipped_docs") or 0,
                            "failed": index_response.get("failedDocs")
                            or index_response.get("failed_docs") or 0,
                        },
                        "executionPath": index_response.get("executionPath"),
                    }
                else:
                    index_status = "completed"
            except Exception as exc:  # noqa: BLE001 - index failure must not lose results
                index_status = "failed"
                skip_reason = getattr(exc, "code", None) or "INDEX_FAILED"
                index_result_summary = {
                    "status": "failed",
                    "errorCode": skip_reason,
                    "error": str(exc) if isinstance(exc, ApiError) else "增量索引失败。",
                }
            job = self.store.set_index_result(
                job_id, project_id, index_job_id=index_job_id,
                index_status=index_status,
                skip_reason=skip_reason if index_status == "failed" else None,
            )
            if index_status == "completed":
                self._mark_item_index_statuses(
                    items, index_status="completed",
                    only_document_ids={item["documentId"] for item in indexable_items},
                    others_skipped_document_ids={
                        item["documentId"] for item in completed_items
                        if item.get("needsOcr")
                    },
                )
            else:
                self._mark_item_index_statuses(
                    items, index_status="skipped", failed_document_ids={
                        item["documentId"] for item in indexable_items
                    },
                )
        job = self.store.get_job(job_id, project_id, include_items=True)
        result = dict(job)
        result.update({
            "finalized": True,
            "alreadyFinalized": False,
            "indexTriggered": index_triggered,
            "indexScope": "project_incremental" if index_triggered else "none",
            "indexSkipReason": skip_reason,
        })
        if index_result_summary is not None:
            result["indexResult"] = index_result_summary
        return result

    def _mark_item_index_statuses(self, items, *, index_status, only_document_ids=None,
                                  others_skipped_document_ids=None,
                                  failed_document_ids=None):
        if not items:
            return
        # We need a project id; callers pass items from a single job but helper
        # works on the stored row via direct store update in caller context.
        for item in items:
            document_id = item.get("documentId")
            job_id = item.get("jobId")
            project_id = item.get("projectId")
            if not job_id or not project_id:
                continue
            new_status = "skipped"
            if index_status == "completed":
                if only_document_ids is not None and document_id in only_document_ids:
                    new_status = "completed"
                elif others_skipped_document_ids and document_id in others_skipped_document_ids:
                    new_status = "skipped"
                elif only_document_ids is None and item.get("overallStatus") == "completed":
                    new_status = "completed"
            elif index_status == "skipped":
                if failed_document_ids and document_id in failed_document_ids:
                    new_status = "failed"
                elif only_document_ids is not None and document_id in only_document_ids:
                    new_status = "skipped"
                elif only_document_ids is None:
                    new_status = "skipped"
                else:
                    new_status = "skipped"
            elif index_status:
                new_status = index_status
            try:
                self.store.update_item(
                    job_id, item["itemId"], project_id, indexStatus=new_status
                )
            except ApiError:
                continue

    # ------------------------------------------------------------------
    # Retry / cancel
    # ------------------------------------------------------------------
    def retry_failed(self, job_id, project_id, *, run_async=False, n8n_trigger=None):
        require_id(project_id)
        job = self.store.retry_failed(job_id, project_id)
        retried_ids = list(job.get("retriedItemIds") or [])
        if job.get("mode") == "local":
            if run_async:
                self._spawn_local_thread(job_id, project_id)
                job = self.store.get_job(job_id, project_id, include_items=True)
                job["async"] = True
                job["retriedItemIds"] = retried_ids
                job["retriedItems"] = retried_ids
                return job
            self._run_local_job(job_id, project_id)
            job = self.store.get_job(job_id, project_id, include_items=True)
            job["async"] = False
            job["retriedItemIds"] = retried_ids
            job["retriedItems"] = retried_ids
            return job
        job = self.store.get_job(job_id, project_id, include_items=True)
        try:
            trigger_result = self._trigger_n8n(job, project_id, n8n_trigger)
        except ApiError as exc:
            self.store.update_job(
                job_id, project_id, errorCode=exc.code or "N8N_UNREACHABLE",
                errorMessage=str(exc),
            )
            raise
        job = self.store.get_job(job_id, project_id, include_items=True)
        job["n8nStatus"] = trigger_result.get("status", "triggered")
        job["executionPath"] = "n8n"
        job["retriedItemIds"] = retried_ids
        job["retriedItems"] = retried_ids
        return job

    def cancel_job(self, job_id, project_id):
        require_id(project_id)
        job = self.store.cancel_job(job_id, project_id)
        job["cancelled"] = True
        return job

    def resume_job(self, job_id, project_id, *, run_async=True, n8n_trigger=None):
        require_id(project_id)
        job = self.store.get_job(job_id, project_id, include_items=True)
        if job.get("status") in ("completed", "partial_success", "failed"):
            return self.finalize_job(job_id, project_id)
        if job.get("mode") == "local":
            return self._launch_local_job(job_id, project_id, run_async=run_async)
        if n8n_trigger is not None:
            trigger_result = self._trigger_n8n(job, project_id, n8n_trigger)
            job["n8nStatus"] = trigger_result.get("status", "triggered")
        return job

    # ------------------------------------------------------------------
    # Write-back preview and execution
    # ------------------------------------------------------------------
    def _require_binding(self, project_id):
        binding = self.store.get_binding(project_id)
        if not binding:
            raise ApiError(409, "项目尚未绑定 Zotero 收藏夹。", "ZOTERO_NOT_BOUND")
        if binding.get("status") == "server_changed":
            raise ApiError(409, "Zotero 实例已变化，请重新绑定收藏夹。",
                           "ZOTERO_SERVER_CHANGED")
        return binding

    def _assert_write_authorized(self, client, binding, server_id=None):
        state_fn = getattr(client, "get_write_key_state", None)
        if state_fn is None:
            # Injected test doubles may not model key state; production client does.
            return
        try:
            state = state_fn(server_id or binding.get("serverId"))
        except TypeError:
            state = state_fn(binding.get("serverId"))
        if isinstance(state, dict):
            if state.get("authorized") is False or state.get("consumed") is True:
                raise ApiError(403, "尚未获得有效的 Zotero 本地写入授权。",
                               "ZOTERO_WRITE_REQUIRED")

    @staticmethod
    def _normalize_zotero_code(code):
        mapping = {
            "ZOTERO_WRITE_UNAUTHORIZED": "ZOTERO_WRITE_REQUIRED",
            "ZOTERO_UPLOAD_INTERRUPTED": "ZOTERO_UPLOAD_FAILED",
        }
        text = str(code or "").strip()
        return mapping.get(text, text or "ZOTERO_WRITE_FAILED")

    @staticmethod
    def _zotero_error_from_result(result, *, default_code, default_message):
        code = FulltextOrchestrator._normalize_zotero_code(
            result.get("errorCode") or default_code
        )
        message = result.get("error") or result.get("errorMessage") or default_message
        if isinstance(message, str) and message.lower() in ("", "none"):
            message = default_message
        status = 409 if code in ("ZOTERO_VERSION_CONFLICT", "ZOTERO_WRITE_DENIED",
                                 "ZOTERO_WRITE_REQUIRED") else 503
        return ApiError(status, message, code)

    def _parse_target_subpath(self, target_subpath):
        if target_subpath is None:
            return []
        if isinstance(target_subpath, (list, tuple)):
            parts = [str(part).strip() for part in target_subpath]
        elif isinstance(target_subpath, str):
            parts = [part.strip() for part in target_subpath.replace("\\", "/").split("/")]
        else:
            parts = []
        return [part for part in parts if part]

    def _target_collection_info(self, project_id, binding, target_subpath):
        parts = self._parse_target_subpath(target_subpath)
        base_key = binding.get("collectionKey") or ""
        base_name = binding.get("collectionName") or ""
        display = " / ".join(([base_name] if base_name else []) + parts)
        return {
            "collectionKey": base_key,
            "name": base_name,
            "libraryId": binding.get("libraryId"),
            "subpath": parts,
            "displayPath": display,
            "targetSubpath": "/".join(parts) if parts else None,
            "collectionsToCreate": list(parts),
        }

    def _ensure_target_collection(self, client, binding, base_key, target_subpath):
        parts = self._parse_target_subpath(target_subpath)
        if not parts:
            return base_key, []
        ensure = getattr(client, "ensure_collection_path", None)
        if ensure is None:
            raise ApiError(503, "Zotero 客户端不支持创建目标子收藏夹。", "ZOTERO_UNAVAILABLE")
        kwargs = {
            "parent_key": base_key,
            "library_type": binding.get("libraryType") or "user",
            "library_id": binding.get("libraryId") if binding.get("libraryId") is not None else 0,
        }
        try:
            result = ensure(parts, **kwargs)
        except TypeError:
            result = ensure(parts, base_key)
        if isinstance(result, str):
            return result, parts
        if isinstance(result, dict):
            if result.get("ok") is False:
                raise self._zotero_error_from_result(
                    result, default_code="ZOTERO_WRITE_FAILED",
                    default_message="无法创建目标子收藏夹。",
                )
            key = (
                result.get("collectionKey") or result.get("key")
                or result.get("collection_key") or result.get("id")
            )
            if key:
                return str(key), (result.get("createdPaths") or result.get("created")
                                  or parts)
        raise ApiError(503, "无法创建目标子收藏夹。", "ZOTERO_UNAVAILABLE")

    def _documents_map(self, project_id):
        try:
            docs = self.documents.list_documents(project_id)
        except Exception:  # noqa: BLE001
            return {}
        result = {}
        if isinstance(docs, list):
            for doc in docs:
                if isinstance(doc, dict):
                    document_id = doc.get("documentId") or doc.get("document_id")
                    if document_id:
                        result[str(document_id)] = doc
        return result

    def _resolve_writeback_targets(self, project_id, identifiers, *, project=None):
        project = project or self._load_project(project_id)
        rows_by_id = self._rows_by_id(project)
        docs_by_id = self._documents_map(project_id)
        linked = self._linked_docs_by_row(project_id)
        entries = identifiers
        if isinstance(entries, (str, dict)):
            entries = [entries]
        if not isinstance(entries, (list, tuple)):
            raise ApiError(400, "请提供文档或筛选行列表。", "VALIDATION_ERROR")
        targets = []
        seen_docs = set()
        for raw in entries:
            row_id = None
            doc_id = None
            if isinstance(raw, dict):
                row_id = _first_key(raw, "screeningRowId", "screening_row_id", "rowId",
                                    "row_id")
                doc_id = _first_key(raw, "documentId", "document_id")
                if not row_id and not doc_id:
                    raw = _first_key(raw, "id")
            if isinstance(raw, str):
                raw_id = raw.strip()
                if raw_id in rows_by_id:
                    row_id = raw_id
                elif raw_id in docs_by_id:
                    doc_id = raw_id
                else:
                    # Try direct document lookup (raises 404 if absent).
                    try:
                        doc = self.documents.get_document(raw_id, project_id)
                        if isinstance(doc, dict):
                            docs_by_id[raw_id] = doc
                            doc_id = raw_id
                    except ApiError:
                        raise ApiError(404, "找不到文档或筛选行。", "DOCUMENT_NOT_FOUND")
                    except Exception:  # noqa: BLE001
                        raise ApiError(404, "找不到文档或筛选行。", "DOCUMENT_NOT_FOUND")
            if row_id and row_id not in rows_by_id:
                row = None
            else:
                row = rows_by_id.get(row_id) if row_id else None
            if row_id and row is None and not doc_id:
                raise ApiError(404, "找不到该筛选行。", "ROW_NOT_FOUND")
            doc = None
            if doc_id:
                doc = docs_by_id.get(str(doc_id))
                if doc is None:
                    try:
                        doc = self.documents.get_document(str(doc_id), project_id)
                        if isinstance(doc, dict):
                            docs_by_id[str(doc_id)] = doc
                    except ApiError:
                        raise ApiError(404, "找不到该文档。", "DOCUMENT_NOT_FOUND")
            if doc is None and row is not None:
                doc = linked.get(str(row.get("id")))
                if doc is None and row_id:
                    doc = linked.get(row_id)
            if doc is not None:
                doc_id = doc.get("documentId") or doc.get("document_id") or doc_id
            if row is None and doc is not None:
                links = doc.get("links") or []
                if isinstance(links, list):
                    for link in links:
                        if isinstance(link, dict):
                            candidate_row = link.get("screeningRowId") or link.get("screening_row_id")
                            if candidate_row in rows_by_id:
                                row = rows_by_id[candidate_row]
                                row_id = candidate_row
                                break
            if row is None and doc is None:
                raise ApiError(404, "找不到文档或筛选行。", "DOCUMENT_NOT_FOUND")
            filename = ""
            if doc is not None:
                filename = str(doc.get("filename") or "")
                if not filename:
                    try:
                        info = self.documents.get_file_path(doc_id, project_id)
                        if isinstance(info, tuple) and len(info) >= 2:
                            filename = str(info[1] or "")
                    except Exception:  # noqa: BLE001
                        pass
            target = {
                "screeningRowId": str(row.get("id")) if row else (
                    str(row_id) if row_id else ""),
                "reportId": str(row.get("reportId") or "") if row else "",
                "row": row,
                "documentId": str(doc_id) if doc_id else None,
                "doc": doc,
                "filename": filename,
                "md5": None,
            }
            if doc_id and str(doc_id) in seen_docs:
                continue
            if doc_id:
                seen_docs.add(str(doc_id))
            targets.append(target)
        return targets

    def _doc_md5(self, document_id, project_id):
        if not document_id:
            return None, None
        try:
            info = self.documents.get_file_path(document_id, project_id)
        except Exception:  # noqa: BLE001
            return None, None
        if isinstance(info, tuple):
            path_value = info[0]
            filename = info[1] if len(info) > 1 else None
        else:
            path_value, filename = info, None
        try:
            path = Path(str(path_value))
            if not path.is_file():
                return None, filename
            digest = md5()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            return digest.hexdigest(), filename
        except OSError:
            return None, filename

    def _items_by_key(self, zotero_items):
        by_key = {}
        if isinstance(zotero_items, list):
            for item in zotero_items:
                if not isinstance(item, dict):
                    continue
                key = matcher._item_key(item)
                if key:
                    by_key[key] = item
        return by_key

    def _mapping_by_row(self, project_id):
        result = {}
        for mapping in self.store.list_mappings(project_id):
            row_id = mapping.get("screeningRowId")
            if not row_id:
                continue
            rank = 2 if mapping.get("manualConfirmed") else (
                1 if mapping.get("matchStatus") == "confirmed" else 0
            )
            current = result.get(row_id)
            if current is None or rank > current[0]:
                result[row_id] = (rank, mapping)
        return {row_id: entry[1] for row_id, entry in result.items()}

    def _existing_attachment(self, parent_info, filename, md5_hex):
        if not isinstance(parent_info, dict):
            return None
        attachments = parent_info.get("attachments") or []
        if isinstance(attachments, dict):
            attachments = attachments.get("items") or []
        if not isinstance(attachments, list):
            return None
        filename_lower = str(filename or "").strip().lower()
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            if matcher.is_supplementary_attachment(attachment):
                continue
            if not matcher._is_pdf_attachment(attachment):
                continue
            att_md5 = str(
                _first_key(attachment, "md5", "md5Hex", "checksum", default="") or ""
            ).strip().lower()
            if md5_hex and att_md5 and att_md5 == str(md5_hex).lower():
                return attachment
            att_filename = str(
                _first_key(attachment, "filename", "fileName", "title", default="") or ""
            ).strip().lower()
            if filename_lower and att_filename == filename_lower:
                return attachment
        return None

    def _plan_writeback_target(self, project_id, target, mapping, items_by_key,
                               binding, target_collection_key):
        row = target.get("row") or {}
        doc = target.get("doc")
        doc_id = target.get("documentId")
        filename = target.get("filename") or ""
        md5_hex = target.get("md5")
        if doc_id and md5_hex is None:
            md5_hex, info_filename = self._doc_md5(doc_id, project_id)
            target["md5"] = md5_hex
            if info_filename and not filename:
                filename = info_filename
                target["filename"] = filename
        if doc is None:
            return {
                "documentId": None,
                "screeningRowId": target.get("screeningRowId"),
                "reportId": target.get("reportId"),
                "title": row.get("title") or "",
                "filename": filename,
                "md5": md5_hex,
                "parentAction": "skip_exists",
                "attachmentAction": "skip_exists",
                "parentItemKey": None,
                "attachmentItemKey": None,
                "existingParent": False,
                "existingAttachment": False,
                "action": "skip_exists",
                "status": "skipped",
                "reason": "该筛选行尚未关联本地文档，跳过写回。",
                "needsUpload": False,
                "canWrite": False,
            }
        row_id = target.get("screeningRowId")
        # Existing parent from saved mapping / completed parent record / live Zotero match.
        parent_key = None
        mapping_method = "manual"
        if mapping:
            parent_key = mapping.get("itemKey") or None
            if mapping.get("matchMethod"):
                mapping_method = mapping.get("matchMethod")
        if not parent_key:
            parent_record = self.store.find_writeback_record(
                project_id, documentId=doc_id, action="create_parent", status="completed"
            ) or self.store.find_writeback_record(
                project_id, screeningRowId=row_id, action="create_parent", status="completed"
            )
            if parent_record and parent_record.get("parentItemKey"):
                parent_key = parent_record["parentItemKey"]
        matched_method = mapping_method
        if not parent_key and row:
            match_result = matcher.match_rows_to_zotero(
                [row], list(items_by_key.values()),
                existing_mappings=[], linked_docs_by_row={}, include_excluded=True,
            )
            if match_result["items"]:
                match = match_result["items"][0]
                if match.get("matchStatus") == "matched" and match.get("itemKey"):
                    parent_key = match["itemKey"]
                    matched_method = match.get("matchMethod") or "manual"
                elif (
                    match.get("matchMethod") == "title_year"
                    and len(match.get("candidates") or []) == 1
                    and match.get("itemKey")
                ):
                    row_doi = doi_key(row.get("doi") or row.get("DOI") or "")
                    candidate_doi = ""
                    for key in ("doiNorm", "doi"):
                        value = match["candidates"][0].get(key)
                        if isinstance(value, str) and value:
                            candidate_doi = value
                            break
                    if not row_doi or not candidate_doi or row_doi == candidate_doi:
                        parent_key = match["itemKey"]
                        matched_method = "title_year"
        existing_parent = bool(parent_key)
        parent_action = "reuse_parent" if existing_parent else "create_parent"
        plan = {
            "documentId": doc_id,
            "screeningRowId": row_id,
            "reportId": target.get("reportId") or (str(row.get("reportId") or "") if row else ""),
            "title": row.get("title") or "",
            "filename": filename or (doc.get("filename") if isinstance(doc, dict) else "") or "",
            "md5": md5_hex,
            "parentAction": parent_action,
            "attachmentAction": "upload_attachment",
            "parentItemKey": parent_key,
            "attachmentItemKey": None,
            "existingParent": existing_parent,
            "existingAttachment": False,
            "action": "upload_attachment",
            "status": "pending",
            "reason": "",
            "needsUpload": True,
            "canWrite": True,
            "matchMethod": matched_method,
        }
        # Existing attachment via writeback record (dedupe across repeated runs).
        completed_record = None
        if doc_id:
            for action in ("upload_attachment", "skip_exists"):
                completed_record = self.store.find_writeback_record(
                    project_id, documentId=doc_id, action=action, status="completed"
                )
                if completed_record:
                    break
            if not completed_record:
                completed_record = self.store.find_writeback_record(
                    project_id, documentId=doc_id, action="skip_exists", status="skipped"
                )
        if completed_record and (
            not md5_hex or not completed_record.get("md5")
            or str(completed_record.get("md5")).lower() == str(md5_hex).lower()
        ):
            plan.update({
                "existingAttachment": True,
                "attachmentAction": "skip_exists",
                "attachmentItemKey": completed_record.get("attachmentItemKey"),
                "action": "skip_exists",
                "status": "skipped",
                "reason": "该文档已写回（按文档与内容校验去重）。",
                "needsUpload": False,
                "existingRecordId": completed_record.get("recordId"),
            })
            return plan
        parent_info = items_by_key.get(parent_key) if parent_key else None
        existing_attachment = self._existing_attachment(parent_info, filename, md5_hex)
        if existing_attachment is not None:
            plan.update({
                "existingAttachment": True,
                "attachmentAction": "skip_exists",
                "attachmentItemKey": _attachment_key(existing_attachment),
                "action": "skip_exists",
                "status": "skipped",
                "reason": "父条目已有同名/相同内容附件，跳过上传。",
                "needsUpload": False,
            })
            return plan
        plan["status"] = "will_upload"
        if not existing_parent:
            plan["reason"] = "将创建父条目并上传附件"
        else:
            plan["reason"] = "复用已有父条目并上传缺失附件"
        return plan

    def preview_writeback(self, project_id, document_ids_or_row_ids, *,
                          target_subpath=None):
        require_id(project_id)
        if not document_ids_or_row_ids:
            raise ApiError(400, "请先勾选要处理的筛选行。", "NO_ROWS_SELECTED")
        binding = self._require_binding(project_id)
        targets = self._resolve_writeback_targets(project_id, document_ids_or_row_ids)
        items, zotero_status = self._load_zotero_items(project_id, binding, prefer_live=True)
        items_by_key = self._items_by_key(items)
        mappings = self._mapping_by_row(project_id)
        target_collection = self._target_collection_info(project_id, binding, target_subpath)
        plans = []
        for target in targets:
            mapping = mappings.get(target.get("screeningRowId"))
            plan = self._plan_writeback_target(
                project_id, target, mapping, items_by_key, binding,
                target_collection["collectionKey"],
            )
            plan["screeningRowId"] = target.get("screeningRowId") or plan.get("screeningRowId")
            plan["reportId"] = target.get("reportId") or plan.get("reportId")
            plan["documentId"] = target.get("documentId") or plan.get("documentId")
            plans.append(plan)
        summary = {
            "totalDocuments": len(plans),
            "itemCount": len(plans),
            "newItems": sum(1 for plan in plans if plan["parentAction"] == "create_parent"
                            and plan.get("canWrite", True)),
            "newItemCount": sum(1 for plan in plans if plan["parentAction"] == "create_parent"
                                and plan.get("canWrite", True)),
            "reuseParents": sum(1 for plan in plans if plan["parentAction"] == "reuse_parent"
                                and plan.get("canWrite", True)),
            "reuseParentCount": sum(1 for plan in plans if plan["parentAction"] == "reuse_parent"
                                    and plan.get("canWrite", True)),
            "existingParentCount": sum(1 for plan in plans if plan["parentAction"] == "reuse_parent"
                                       and plan.get("canWrite", True)),
            "newAttachments": sum(1 for plan in plans if plan["attachmentAction"] == "upload_attachment"
                                  and plan.get("canWrite", True)),
            "newAttachmentCount": sum(1 for plan in plans if plan["attachmentAction"] == "upload_attachment"
                                      and plan.get("canWrite", True)),
            "existingAttachments": sum(1 for plan in plans if plan["attachmentAction"] == "skip_exists"
                                       and plan.get("canWrite", True)),
            "existingAttachmentCount": sum(1 for plan in plans if plan["attachmentAction"] == "skip_exists"
                                           and plan.get("canWrite", True)),
            "skippedItems": sum(1 for plan in plans if not plan.get("canWrite", True)),
            "collectionCount": len(target_collection["collectionsToCreate"]),
        }
        return {
            "projectId": project_id,
            "targetCollection": target_collection,
            "items": plans,
            "results": plans,
            "summary": summary,
            "counts": summary,
            "requiresConfirmation": True,
            "writebackEnabledByDefault": False,
            "writebackDefault": bool(binding.get("writebackDefault")),
            "zotero": {
                "status": zotero_status.get("status"),
                "errorCode": zotero_status.get("errorCode"),
                "itemCount": len(items),
            },
            "note": "写回默认关闭；此预览不会写入 Zotero，需用户显式确认后才能执行。",
        }

    def _ensure_completed_record(self, project_id, *, job_id, row_id, document_id,
                                 binding, base_collection, target_collection, action,
                                 parent_key=None, attachment_key=None, upload_key=None,
                                 md5_hex=None, status="completed", error_code=None,
                                 error_message=None):
        existing = self.store.find_writeback_record(
            project_id, documentId=document_id, action=action, status="completed",
            parentItemKey=parent_key,
        )
        if existing is not None:
            return existing
        record = self.store.create_writeback_record(project_id, {
            "jobId": job_id,
            "screeningRowId": row_id,
            "documentId": document_id,
            "serverId": binding.get("serverId"),
            "libraryId": binding.get("libraryId"),
            "collectionKey": base_collection,
            "targetCollectionKey": target_collection,
            "parentItemKey": parent_key,
            "attachmentItemKey": attachment_key,
            "action": action,
            "uploadKey": upload_key,
            "md5": md5_hex,
            "status": status,
            "errorCode": error_code,
            "errorMessage": error_message,
        })
        return record

    def _read_document_bytes(self, project_id, document_id):
        if not document_id:
            return None, None, "缺少本地文档。"
        try:
            info = self.documents.get_file_path(document_id, project_id)
        except ApiError as exc:
            return None, None, str(exc)
        except Exception:  # noqa: BLE001
            return None, None, "无法读取本地文档。"
        if isinstance(info, tuple):
            path_value = info[0]
            filename = info[1] if len(info) > 1 else ""
        else:
            path_value, filename = info, ""
        try:
            path = Path(str(path_value))
            size = path.stat().st_size
            if size > self._document_max_bytes():
                return None, filename, "PDF 超过大小上限。"
            content = path.read_bytes()
        except OSError:
            return None, filename, "无法读取本地文档。"
        if len(content) > self._document_max_bytes():
            return None, filename, "PDF 超过大小上限。"
        if not content.startswith(b"%PDF-"):
            return None, filename, "本地文档不是有效 PDF。"
        return content, filename, None

    def _execute_writeback_targets(self, project_id, targets, binding, target_collection_key,
                                   client, zotero_items, *, job_id=None):
        items_by_key = self._items_by_key(zotero_items)
        mappings = self._mapping_by_row(project_id)
        results = []
        base_collection = binding.get("collectionKey") or ""
        library_type = binding.get("libraryType") or "user"
        library_id = binding.get("libraryId") if binding.get("libraryId") is not None else 0
        abort_auth_code = None
        for target in targets:
            row = target.get("row") or {}
            row_id = target.get("screeningRowId")
            doc_id = target.get("documentId")
            report_id = target.get("reportId") or (str(row.get("reportId") or "") if row else "")
            mapping = mappings.get(row_id)
            plan = self._plan_writeback_target(
                project_id, target, mapping, items_by_key, binding, target_collection_key
            )
            base_result = {
                "screeningRowId": row_id,
                "reportId": report_id,
                "documentId": doc_id,
                "title": row.get("title") or "",
                "filename": plan.get("filename") or target.get("filename") or "",
                "md5": plan.get("md5"),
                "parentItemKey": plan.get("parentItemKey"),
                "attachmentItemKey": plan.get("attachmentItemKey"),
                "parentAction": plan.get("parentAction"),
                "attachmentAction": plan.get("attachmentAction"),
                "action": plan.get("action"),
                "status": "skipped",
                "errorCode": None,
                "errorMessage": None,
                "reason": plan.get("reason") or "",
                "uploadKey": None,
            }
            if not doc_id or target.get("doc") is None:
                results.append(base_result)
                continue
            if abort_auth_code:
                base_result.update({
                    "status": "failed", "errorCode": abort_auth_code,
                    "errorMessage": "缺少 Zotero 写入授权，已停止后续写回。",
                })
                results.append(base_result)
                continue
            if plan.get("existingAttachment"):
                record = None
                if doc_id and plan.get("md5") is not None:
                    record = self._ensure_completed_record(
                        project_id, job_id=job_id, row_id=row_id, document_id=doc_id,
                        binding=binding, base_collection=base_collection,
                        target_collection=target_collection_key, action="skip_exists",
                        parent_key=plan.get("parentItemKey"),
                        attachment_key=plan.get("attachmentItemKey"),
                        md5_hex=plan.get("md5"), status="skipped",
                        error_code=None, error_message=None,
                    )
                base_result.update({
                    "status": "skipped",
                    "reason": plan.get("reason") or "附件已存在，跳过重复上传。",
                    "recordId": record.get("recordId") if record else None,
                })
                results.append(base_result)
                continue
            content, filename, read_error = self._read_document_bytes(project_id, doc_id)
            if content is None:
                base_result.update({
                    "status": "failed", "errorCode": "DOCUMENT_NOT_FOUND",
                    "errorMessage": read_error or "无法读取本地文档。",
                })
                results.append(base_result)
                continue
            filename = filename or plan.get("filename") or f"{doc_id}.pdf"
            md5_hex = plan.get("md5")
            if not md5_hex:
                md5_hex = md5(content).hexdigest()
                target["md5"] = md5_hex
                base_result["md5"] = md5_hex
            parent_key = plan.get("parentItemKey")
            parent_action = plan.get("parentAction") or "reuse_parent"
            parent_record = None
            mapping_method = plan.get("matchMethod") or "manual"
            if parent_action == "create_parent" or not parent_key:
                payload = {
                    "itemType": "journalArticle",
                    "title": str(row.get("title") or filename or "未命名文献"),
                    "creators": self._creators_for_row(row),
                    "date": str(row.get("year") or ""),
                    "DOI": str(row.get("doi") or row.get("DOI") or ""),
                    "url": str(row.get("url") or "") or (
                        f"https://doi.org/{doi_key(row.get('doi') or row.get('DOI') or '')}"
                        if doi_key(row.get("doi") or row.get("DOI") or "") else ""
                    ),
                    "collections": [target_collection_key] if target_collection_key else [],
                }
                if row.get("journal") or row.get("publication"):
                    payload["publicationTitle"] = str(
                        row.get("journal") or row.get("publication")
                    )
                parent_record = self.store.create_writeback_record(project_id, {
                    "jobId": job_id, "screeningRowId": row_id, "documentId": doc_id,
                    "serverId": binding.get("serverId"),
                    "libraryId": binding.get("libraryId"),
                    "collectionKey": base_collection,
                    "targetCollectionKey": target_collection_key,
                    "action": "create_parent", "md5": md5_hex, "status": "pending",
                })
                try:
                    create_fn = getattr(client, "create_or_update_item", None)
                    if create_fn is None:
                        raise ApiError(503, "Zotero 客户端不支持创建条目。", "ZOTERO_UNAVAILABLE")
                    try:
                        created = create_fn(
                            payload, library_type=library_type, library_id=library_id
                        )
                    except TypeError:
                        created = create_fn(payload)
                    if isinstance(created, dict) and created.get("ok") is False:
                        raise self._zotero_error_from_result(
                            created, default_code="ZOTERO_WRITE_FAILED",
                            default_message="创建 Zotero 父条目失败。",
                        )
                    parent_key = _extract_key(created)
                    if not parent_key:
                        raise ApiError(502, "Zotero 未返回新建父条目的键。",
                                       "ZOTERO_WRITE_FAILED")
                except Exception as exc:  # noqa: BLE001
                    code = self._normalize_zotero_code(
                        getattr(exc, "code", None) or "ZOTERO_WRITE_FAILED"
                    )
                    message = str(exc) if isinstance(exc, ApiError) else "创建 Zotero 父条目失败。"
                    status = "conflict" if code == "ZOTERO_VERSION_CONFLICT" else "failed"
                    self.store.update_writeback_record(
                        parent_record["recordId"], project_id, status=status,
                        errorCode=code, errorMessage=message,
                    )
                    if code in ("ZOTERO_WRITE_DENIED", "ZOTERO_WRITE_REQUIRED"):
                        abort_auth_code = code
                    base_result.update({
                        "status": status, "errorCode": code, "errorMessage": message,
                        "parentAction": "create_parent", "parentItemKey": None,
                        "recordId": parent_record["recordId"],
                    })
                    results.append(base_result)
                    continue
                parent_record = self.store.update_writeback_record(
                    parent_record["recordId"], project_id,
                    status="completed", parentItemKey=parent_key,
                )
                base_result.update({
                    "parentAction": "create_parent",
                    "parentItemKey": parent_key,
                    "parentRecordId": parent_record["recordId"],
                })
                mapping_method = mapping_method or "manual"
            else:
                existing_parent_record = self._ensure_completed_record(
                    project_id, job_id=job_id, row_id=row_id, document_id=doc_id,
                    binding=binding, base_collection=base_collection,
                    target_collection=target_collection_key, action="reuse_parent",
                    parent_key=parent_key, md5_hex=md5_hex, status="completed",
                )
                parent_record = existing_parent_record
                base_result["parentRecordId"] = parent_record["recordId"]
            # Re-check existing attachment now that the parent exists.
            parent_info = items_by_key.get(parent_key)
            existing_attachment = self._existing_attachment(parent_info, filename, md5_hex)
            if existing_attachment is not None:
                skip_record = self.store.create_writeback_record(project_id, {
                    "jobId": job_id, "screeningRowId": row_id, "documentId": doc_id,
                    "serverId": binding.get("serverId"),
                    "libraryId": binding.get("libraryId"),
                    "collectionKey": base_collection,
                    "targetCollectionKey": target_collection_key,
                    "parentItemKey": parent_key,
                    "attachmentItemKey": _attachment_key(existing_attachment),
                    "action": "skip_exists", "md5": md5_hex, "status": "completed",
                })
                base_result.update({
                    "attachmentAction": "skip_exists", "status": "skipped",
                    "attachmentItemKey": _attachment_key(existing_attachment),
                    "attachmentRecordId": skip_record["recordId"],
                    "action": "skip_exists",
                    "reason": "父条目已有附件，跳过重复上传。",
                })
                results.append(base_result)
                continue
            upload_record = self.store.create_writeback_record(project_id, {
                "jobId": job_id, "screeningRowId": row_id, "documentId": doc_id,
                "serverId": binding.get("serverId"),
                "libraryId": binding.get("libraryId"),
                "collectionKey": base_collection,
                "targetCollectionKey": target_collection_key,
                "parentItemKey": parent_key, "action": "upload_attachment",
                "md5": md5_hex, "status": "pending",
            })
            upload_fn = getattr(client, "upload_attachment_pdf", None)
            upload_error = None
            uploaded = None
            if upload_fn is None:
                upload_error = ApiError(503, "Zotero 客户端不支持上传附件。",
                                        "ZOTERO_UNAVAILABLE")
            else:
                resume_attachment_key = None
                resume_upload_key = None
                for attempt in range(2):
                    try:
                        kwargs = {
                            "collection_keys": [target_collection_key] if target_collection_key else [],
                            "library_type": library_type, "library_id": library_id,
                        }
                        if resume_attachment_key and resume_upload_key:
                            kwargs["attachment_key"] = resume_attachment_key
                            kwargs["resume_upload_key"] = resume_upload_key
                        try:
                            uploaded = upload_fn(parent_key, filename, content, **kwargs)
                        except TypeError:
                            fallback_kwargs = {}
                            if resume_attachment_key and resume_upload_key:
                                fallback_kwargs = {
                                    "attachment_key": resume_attachment_key,
                                    "resume_upload_key": resume_upload_key,
                                }
                            uploaded = upload_fn(parent_key, filename, content,
                                                 **fallback_kwargs)
                        if isinstance(uploaded, dict) and uploaded.get("ok") is False:
                            code = self._normalize_zotero_code(
                                uploaded.get("errorCode") or "ZOTERO_UPLOAD_FAILED"
                            )
                            upload_error = self._zotero_error_from_result(
                                uploaded, default_code="ZOTERO_UPLOAD_FAILED",
                                default_message="Zotero 附件上传失败。",
                            )
                            if (code == "ZOTERO_UPLOAD_FAILED" and attempt == 0
                                    and uploaded.get("attachmentKey")
                                    and uploaded.get("uploadKey")):
                                resume_attachment_key = uploaded.get("attachmentKey")
                                resume_upload_key = uploaded.get("uploadKey")
                                continue
                            break
                        upload_error = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        code = self._normalize_zotero_code(
                            getattr(exc, "code", None) or "ZOTERO_UPLOAD_FAILED"
                        )
                        upload_error = exc
                        # Resume once on an interrupted three-stage upload.
                        if code == "ZOTERO_UPLOAD_FAILED" and attempt == 0:
                            continue
                        break
            if upload_error is not None:
                code = self._normalize_zotero_code(
                    getattr(upload_error, "code", None) or "ZOTERO_UPLOAD_FAILED"
                )
                message = (
                    str(upload_error) if isinstance(upload_error, ApiError)
                    else "Zotero 附件上传失败。"
                )
                status = "conflict" if code == "ZOTERO_VERSION_CONFLICT" else "failed"
                self.store.update_writeback_record(
                    upload_record["recordId"], project_id, status=status,
                    errorCode=code, errorMessage=message,
                    parentItemKey=parent_key,
                )
                if code in ("ZOTERO_WRITE_DENIED", "ZOTERO_WRITE_REQUIRED"):
                    abort_auth_code = code
                base_result.update({
                    "attachmentAction": "upload_attachment", "action": "upload_attachment",
                    "status": status, "errorCode": code, "errorMessage": message,
                    "attachmentRecordId": upload_record["recordId"],
                })
                results.append(base_result)
                continue
            attachment_key = _extract_key(uploaded)
            upload_key = _first_key(uploaded, "uploadKey", "upload_key", default=None) \
                if isinstance(uploaded, dict) else None
            upload_record = self.store.update_writeback_record(
                upload_record["recordId"], project_id,
                status="completed", attachmentItemKey=attachment_key,
                uploadKey=upload_key, parentItemKey=parent_key,
            )
            # Update the mapping so subsequent runs reuse the parent/attachment.
            if row_id:
                try:
                    self.store.save_mapping(project_id, {
                        "screeningRowId": row_id,
                        "reportId": report_id,
                        "serverId": binding.get("serverId"),
                        "libraryId": binding.get("libraryId"),
                        "itemKey": parent_key,
                        "attachmentKey": attachment_key or "",
                        "documentId": doc_id,
                        "matchMethod": (
                            mapping_method if mapping_method in (
                                "binding_key", "zotero_uri", "doi", "title_year", "manual"
                            ) else "manual"
                        ),
                        "matchStatus": "confirmed" if mapping and mapping.get("manualConfirmed")
                        else "matched",
                        "confidence": 1.0,
                        "reason": "Zotero 写回父条目/附件",
                        "manualConfirmed": bool(mapping and mapping.get("manualConfirmed")),
                    })
                except ApiError:
                    pass
            base_result.update({
                "parentAction": parent_action,
                "attachmentAction": "upload_attachment" if not base_result.get("attachmentAction")
                or base_result.get("attachmentAction") == "skip_exists"
                else base_result.get("attachmentAction"),
                "action": "upload_attachment",
                "status": "completed",
                "parentItemKey": parent_key,
                "attachmentItemKey": attachment_key,
                "uploadKey": upload_key,
                "attachmentRecordId": upload_record["recordId"],
                "errorCode": None,
                "errorMessage": None,
                "reason": "已写回 Zotero 附件。",
            })
            results.append(base_result)
        created_parents = sum(1 for item in results
                              if item.get("parentAction") == "create_parent"
                              and item.get("status") == "completed")
        reused_parents = sum(1 for item in results
                             if item.get("parentAction") == "reuse_parent"
                             and item.get("status") in ("completed", "skipped"))
        uploaded_attachments = sum(1 for item in results
                                   if item.get("attachmentAction") == "upload_attachment"
                                   and item.get("status") == "completed")
        existing_attachments = sum(1 for item in results
                                   if item.get("attachmentAction") == "skip_exists")
        failed = sum(1 for item in results if item.get("status") == "failed")
        conflict = sum(1 for item in results if item.get("status") == "conflict")
        skipped = sum(1 for item in results if item.get("status") == "skipped")
        if failed or conflict:
            writeback_status = "partial" if (uploaded_attachments or created_parents
                                              or reused_parents or skipped) else "failed"
        elif uploaded_attachments or created_parents:
            writeback_status = "completed"
        else:
            writeback_status = "skipped"
        summary = {
            "totalDocuments": len(results),
            "createdParents": created_parents,
            "newItems": created_parents,
            "reusedParents": reused_parents,
            "reuseParents": reused_parents,
            "uploadedAttachments": uploaded_attachments,
            "newAttachments": uploaded_attachments,
            "existingAttachments": existing_attachments,
            "skipped": skipped,
            "failed": failed,
            "conflict": conflict,
        }
        return {
            "results": results,
            "items": results,
            "summary": summary,
            "counts": summary,
            "writebackStatus": writeback_status,
        }

    def _creators_for_row(self, row):
        authors = row.get("authors") or ""
        if not isinstance(authors, str):
            authors = str(authors)
        creators = []
        for raw in re.split(r"[;；,，]| and ", authors):
            name = raw.strip()
            if not name:
                continue
            parts = name.split()
            if len(parts) >= 2 and all(ord(ch) < 128 for ch in name):
                creators.append({
                    "creatorType": "author",
                    "firstName": " ".join(parts[:-1]),
                    "lastName": parts[-1],
                })
            else:
                creators.append({"creatorType": "author", "name": name})
        return creators

    def run_writeback(self, project_id, items, *, confirmed=False, target_subpath=None):
        require_id(project_id)
        if confirmed is not True:
            raise ApiError(400, "写回 Zotero 默认关闭，需先预览并显式确认。",
                           "WRITEBACK_CONFIRM_REQUIRED")
        binding = self._require_binding(project_id)
        project = self._load_project(project_id)
        targets = self._resolve_writeback_targets(project_id, items, project=project)
        if not targets:
            return {
                "projectId": project_id, "confirmed": True,
                "targetCollection": self._target_collection_info(
                    project_id, binding, target_subpath
                ),
                "items": [], "results": [],
                "summary": {
                    "totalDocuments": 0, "createdParents": 0, "reusedParents": 0,
                    "uploadedAttachments": 0, "existingAttachments": 0,
                    "skipped": 0, "failed": 0, "conflict": 0,
                },
                "writebackStatus": "skipped",
            }
        client = self._get_zotero_client()
        self._assert_write_authorized(client, binding)
        target_info = self._target_collection_info(project_id, binding, target_subpath)
        target_collection = binding.get("collectionKey")
        created_collections = []
        if target_info["subpath"]:
            target_collection, created_collections = self._ensure_target_collection(
                client, binding, target_collection, target_subpath
            )
        zotero_items, _ = self._load_zotero_items(project_id, binding, prefer_live=True)
        execution = self._execute_writeback_targets(
            project_id, targets, binding, target_collection, client, zotero_items,
            job_id=None,
        )
        target_info = dict(target_info)
        target_info["resolvedCollectionKey"] = target_collection
        target_info["collectionsCreated"] = list(created_collections or [])
        result = {
            "projectId": project_id,
            "confirmed": True,
            "targetCollection": target_info,
            "items": execution["items"],
            "results": execution["results"],
            "summary": execution["summary"],
            "counts": execution["summary"],
            "writebackStatus": execution["writebackStatus"],
        }
        return result

    # ------------------------------------------------------------------
    # Schedules
    # ------------------------------------------------------------------
    def save_schedule(self, project_id, config=None, **kwargs):
        require_id(project_id)
        self._load_project(project_id)
        payload = dict(config or {})
        payload.update(kwargs)
        schedule = self.store.save_schedule(project_id, payload)
        return schedule

    def list_schedules(self, project_id):
        require_id(project_id)
        self._load_project(project_id)
        return self.store.list_schedules(project_id)

    def _writeback_authorized_for_schedule(self, binding):
        if not binding or binding.get("status") == "server_changed":
            return False, "ZOTERO_NOT_BOUND" if not binding else "ZOTERO_SERVER_CHANGED"
        try:
            client = self._get_zotero_client()
        except ApiError as exc:
            return False, exc.code or "ZOTERO_OFFLINE"
        if getattr(client, "get_write_key_state", None) is not None:
            try:
                state = client.get_write_key_state(binding.get("serverId"))
            except TypeError:
                state = client.get_write_key_state(binding.get("serverId"))
            except Exception:  # noqa: BLE001
                return False, "ZOTERO_WRITE_REQUIRED"
            if isinstance(state, dict):
                if state.get("authorized") is False or state.get("consumed") is True:
                    return False, "ZOTERO_WRITE_REQUIRED"
            elif state is None:
                return False, "ZOTERO_WRITE_REQUIRED"
        if getattr(client, "create_or_update_item", None) is None \
                or getattr(client, "upload_attachment_pdf", None) is None:
            return False, "ZOTERO_WRITE_UNAVAILABLE"
        return True, None

    def _oa_available_for_schedule(self):
        try:
            self._get_oa_downloader()
            return True, None
        except ApiError as exc:
            return False, exc.code or "OA_UNAVAILABLE"

    def run_due_schedules(self, *, run_async=False, n8n_trigger=None):
        due = self.store.due_schedules()
        results = []
        for schedule in due:
            schedule_id = schedule["scheduleId"]
            project_id = schedule["projectId"]
            if not self.store.try_acquire_schedule_lock(schedule_id, project_id):
                results.append({
                    "scheduleId": schedule_id,
                    "projectId": project_id,
                    "status": "skipped_running",
                    "reason": "已有同步任务正在运行，跳过本次并发触发。",
                })
                continue
            last_job_id = schedule.get("lastJobId")
            if last_job_id:
                try:
                    last_job = self.store.get_job(last_job_id, project_id, include_items=False)
                except ApiError:
                    last_job = None
                if last_job and last_job.get("status") in ("queued", "running"):
                    try:
                        self.store.release_schedule_lock(schedule_id, project_id)
                    except Exception:  # noqa: BLE001
                        pass
                    results.append({
                        "scheduleId": schedule_id,
                        "projectId": project_id,
                        "status": "skipped_running",
                        "jobId": last_job_id,
                        "reason": "上一次任务尚未结束，跳过本次触发。",
                    })
                    continue
            started_at = now()
            skipped_steps = []
            reasons = []
            next_run = _next_run_at(schedule.get("intervalMinutes"),
                                    seconds=schedule.get("intervalSeconds"))
            try:
                project = self._load_project(project_id)
                binding = self.store.get_binding(project_id)
                rows = [
                    row for row in self._project_rows(project)
                    if isinstance(row, dict) and row.get("id")
                    and not _row_is_excluded(row)
                ]
                mode = schedule.get("mode") or "local"
                local_only = bool(schedule.get("localOnly", True))
                check_local = bool(schedule.get("checkLocal", True))
                allow_oa = bool(schedule.get("allowOaDownload", False))
                allow_writeback = bool(schedule.get("allowWriteback", False))
                auto_index = bool(schedule.get("autoIndex", True))
                if local_only and allow_oa:
                    allow_oa = False
                    skipped_steps.append("oa_download")
                    reasons.append("oa_download: localOnly=True（仅本地模式，已禁用联网下载）")
                if binding is None:
                    check_local = False
                    skipped_steps.append("local_zotero")
                    reasons.append("local_zotero: ZOTERO_NOT_BOUND（项目尚未绑定收藏夹）")
                elif binding.get("status") == "server_changed":
                    check_local = False
                    skipped_steps.append("local_zotero")
                    reasons.append("local_zotero: ZOTERO_SERVER_CHANGED（需重新绑定收藏夹）")
                elif schedule.get("collectionKey") and binding.get("collectionKey") \
                        and schedule.get("collectionKey") != binding.get("collectionKey"):
                    check_local = False
                    skipped_steps.append("local_zotero")
                    reasons.append("local_zotero: 定时配置的收藏夹与当前项目绑定不一致，已跳过本地复用")
                if allow_writeback:
                    authorized, auth_code = self._writeback_authorized_for_schedule(binding)
                    if not authorized:
                        allow_writeback = False
                        skipped_steps.append("writeback")
                        reasons.append(f"writeback: {auth_code}（缺少 Zotero 写入授权，已暂停写回）")
                if allow_oa:
                    available, oa_code = self._oa_available_for_schedule()
                    if not available:
                        allow_oa = False
                        skipped_steps.append("oa_download")
                        reasons.append(f"oa_download: {oa_code}（开放全文下载不可用，已暂停联网下载）")
                if not check_local and not allow_oa and not allow_writeback:
                    status = "skipped"
                    self.store.mark_schedule_result(
                        schedule_id, project_id, job_id=None, status=status,
                        error="；".join(reasons) or "未启用任何操作范围",
                        run_at=started_at, next_run_at=next_run,
                    )
                    results.append({
                        "scheduleId": schedule_id,
                        "projectId": project_id,
                        "status": status,
                        "jobId": None,
                        "skippedSteps": skipped_steps,
                        "reasons": reasons,
                        "startedAt": started_at,
                    })
                    continue
                if not rows:
                    status = "skipped_no_rows"
                    self.store.mark_schedule_result(
                        schedule_id, project_id, job_id=None, status=status,
                        error="没有可同步的筛选行。",
                        run_at=started_at, next_run_at=next_run,
                    )
                    results.append({
                        "scheduleId": schedule_id,
                        "projectId": project_id,
                        "status": status,
                        "jobId": None,
                        "skippedSteps": skipped_steps,
                        "reasons": reasons + ["没有可同步的筛选行。"],
                        "startedAt": started_at,
                    })
                    continue
                job = self.start_batch(
                    project_id,
                    [str(row["id"]) for row in rows],
                    mode=mode,
                    allow_oa_download=allow_oa,
                    auto_index=auto_index,
                    writeback_enabled=allow_writeback,
                    writeback_confirmed=allow_writeback,
                    include_excluded=False,
                    request_id=None,
                    run_async=run_async,
                    n8n_trigger=n8n_trigger,
                    check_local=check_local,
                    local_only=local_only,
                )
                job_status = job.get("status") or "queued"
                self.store.mark_schedule_result(
                    schedule_id, project_id, job_id=job.get("jobId"),
                    status=job_status,
                    error=("；".join(reasons) if reasons else None),
                    run_at=started_at, next_run_at=next_run,
                )
                results.append({
                    "scheduleId": schedule_id,
                    "projectId": project_id,
                    "jobId": job.get("jobId"),
                    "status": job_status,
                    "counts": job.get("counts") or {
                        "total": job.get("totalItems", 0),
                        "completed": job.get("succeededItems", 0),
                        "failed": job.get("failedItems", 0),
                        "manualRequired": job.get("manualRequiredItems", 0),
                    },
                    "indexStatus": job.get("indexStatus"),
                    "indexScope": job.get("indexScope"),
                    "skippedSteps": skipped_steps,
                    "reasons": reasons,
                    "startedAt": started_at,
                })
            except Exception as exc:  # noqa: BLE001 - keep scheduler alive
                code = getattr(exc, "code", None) or "SCHEDULE_RUN_FAILED"
                message = (
                    str(exc) if isinstance(exc, ApiError)
                    else "定时同步执行失败。"
                )
                try:
                    self.store.mark_schedule_result(
                        schedule_id, project_id, job_id=None, status="failed",
                        error=f"{code}: {message}",
                        run_at=started_at, next_run_at=next_run,
                    )
                except Exception:  # noqa: BLE001
                    pass
                results.append({
                    "scheduleId": schedule_id,
                    "projectId": project_id,
                    "status": "failed",
                    "errorCode": code,
                    "errorMessage": message,
                    "skippedSteps": skipped_steps,
                    "reasons": reasons,
                    "startedAt": started_at,
                })
            finally:
                try:
                    self.store.release_schedule_lock(schedule_id, project_id)
                except Exception:  # noqa: BLE001
                    pass
        return results

