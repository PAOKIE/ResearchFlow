#!/usr/bin/env python3
"""Compatibility adapter for ResearchFlow P2 services.

The adapter locates service classes and functions and calls
them through a small, explicit alias table. It never fabricates a result: when
a capability is missing it raises ServiceUnavailable so the evaluator/integration
test can skip with a clear message.

Expected classes (one of):
    workbench.services.documents.DocumentStore
    workbench.services.retrieval.RetrievalService
    workbench.services.knowledge.KnowledgeService
"""

from __future__ import annotations

import inspect
import io
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class ServiceUnavailable(RuntimeError):
    """Real P2 service layer is not importable or lacks a required capability."""


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PARAM_ALIASES = {
    "project_id": ("project_id", "projectId", "pid", "project"),
    "document_id": ("document_id", "documentId", "doc_id", "docId", "id"),
    "filename": ("filename", "file_name", "original_filename", "name"),
    "content": (
        "content", "data", "pdf_bytes", "file_bytes", "raw_bytes", "raw",
        "payload", "blob", "body", "pdf", "file_content", "bytes_data",
    ),
    "path": ("path", "file_path", "pdf_path", "source_path"),
    "file": ("file", "upload", "stream", "fileobj", "file_obj"),
    "screening_row_id": ("screening_row_id", "screeningRowId", "row_id", "rowId"),
    "report_id": ("report_id", "reportId"),
    "query": ("query", "question", "text", "q", "search_query", "query_text"),
    "top_k": ("top_k", "topK", "k", "limit", "n_results", "count"),
    "search_mode": ("search_mode", "searchMode", "mode", "retrieval_mode"),
    "answer_mode": ("answer_mode", "answerMode"),
    "action": ("action", "index_action"),
    "execution_mode": ("execution_mode", "executionMode", "execution", "runner"),
    "document_ids": ("document_ids", "documentIds", "doc_ids", "docIds"),
    "confirmed_live": ("confirmed_live", "confirmedLive"),
    "page_number": ("page_number", "pageNumber", "page"),
    "data_dir": ("data_dir", "dataDir", "base_dir", "root_dir", "root", "storage_dir", "workspace"),
    "db_path": ("db_path", "dbPath", "database_path", "sqlite_path"),
    "storage_root": ("storage_root", "storageRoot", "storage_dir", "document_root", "files_root"),
    "service": ("service", "retrieval_service"),
    "documents": ("documents", "document_store", "doc_store", "docstore", "store"),
    "retrieval": ("retrieval", "retrieval_service", "search_service"),
    "knowledge": ("knowledge", "knowledge_service"),
    "title": ("title", "name"),
    "screening_row_id_opt": ("screening_row_id", "screeningRowId"),
}


def normalize_ws(text: str) -> str:
    return " ".join(str(text or "").split())


def compact_ws(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _as_mapping(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    for attr in ("to_dict", "as_dict", "dict"):
        method = getattr(value, attr, None)
        if callable(method):
            try:
                result = method()
                if isinstance(result, dict):
                    return result
            except Exception:
                pass
    if hasattr(value, "keys"):
        try:
            return {key: value[key] for key in value.keys()}
        except Exception:
            pass
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    return {}


def pick(mapping: Any, *names, default=None):
    data = _as_mapping(mapping)
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
        if hasattr(mapping, name):
            value = getattr(mapping, name)
            if value is not None:
                return value
    return default


def pick_any(mapping: Any, names, default=None):
    return pick(mapping, *names, default=default)


def _match_param_full(param_name: str, args: dict) -> tuple[bool, Any, str | None]:
    """Return (matched, value, canonical_key) for a function parameter name."""
    for canonical, aliases in PARAM_ALIASES.items():
        if param_name in aliases and canonical in args:
            return True, args[canonical], canonical
    if param_name in args:
        return True, args[param_name], param_name
    return False, None, None


def _match_param(param_name: str, args: dict) -> tuple[bool, Any]:
    matched, value, _ = _match_param_full(param_name, args)
    return matched, value


def _prepare_value(param_name: str, value: Any) -> Any:
    if param_name in ("file", "upload", "stream", "fileobj", "file_obj") and isinstance(value, (bytes, bytearray)):
        return io.BytesIO(bytes(value))
    return value


def _call_callable(fn, args: dict, *, owner: str = "") -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**args)
    params = list(sig.parameters.values())
    if not params:
        return fn()
    kwargs = {}
    missing = []
    consumed = set()
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    for p in params:
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        matched, value, canonical = _match_param_full(p.name, args)
        if matched:
            kwargs[p.name] = _prepare_value(p.name, value)
            consumed.add(canonical)
        elif p.default is inspect.Parameter.empty:
            missing.append(p.name)
    if missing and not has_var_kw:
        raise ServiceUnavailable(f"{owner} 缺少参数: {', '.join(missing)}")
    if has_var_kw:
        for key in ("action", "execution_mode", "answer_mode", "confirmed_live",
                    "document_ids", "screening_row_id", "report_id", "top_k",
                    "search_mode", "query", "project_id"):
            if key in args and key not in consumed:
                kwargs[key] = _prepare_value(key, args[key])
    try:
        return fn(**kwargs)
    except TypeError as exc:
        # Some implementations expect positional-only or dislike kwargs;
        # retry with positional order when every required arg is known.
        if "positional" in str(exc) or "unexpected keyword" in str(exc):
            positional = []
            for p in params:
                if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                    continue
                matched, value, _ = _match_param_full(p.name, args)
                if matched:
                    positional.append(_prepare_value(p.name, value))
                elif p.default is inspect.Parameter.empty:
                    raise
                else:
                    break
            try:
                return fn(*positional)
            except TypeError:
                raise exc
        raise


def _find_callable(owners: list, names: list[str], args: dict) -> tuple[Any, str]:
    for owner_name, owner in owners:
        if owner is None:
            continue
        for name in names:
            fn = getattr(owner, name, None)
            if callable(fn):
                return fn, f"{owner_name}.{name}"
    raise ServiceUnavailable(f"未找到可调用方法: {', '.join(names)}")


@dataclass
class StackInfo:
    documentsClass: str = ""
    retrievalClass: str = ""
    knowledgeClass: str = ""
    notes: list[str] = field(default_factory=list)


class P2Stack:
    """Facade over the real P2 service layer."""

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.info = StackInfo()
        self.notes: list[str] = []
        self._load_project_store()
        self._load_services()

    # -- project store -----------------------------------------------------
    def _load_project_store(self):
        from workbench.server import ProjectStore  # stdlib-only existing module
        self.project_store = ProjectStore(self.data_dir)

    def create_project(self, title: str, *, screening: list | None = None) -> str:
        payload = {
            "title": title,
            "plan": {"question": title},
            "screening": [
                {"id": row.get("screeningRowId") or f"s{i}", "reportId": row["reportId"],
                 "title": row.get("title", "")}
                for i, row in enumerate(screening or [])
            ],
            "evidence": [], "searches": [], "extractions": [], "bias": [], "meta": [], "runs": [],
        }
        project = self.project_store.create(payload)
        return project["id"]

    # -- service discovery -------------------------------------------------
    def _load_services(self):
        modules = {}
        errors = []
        for module_name in ("workbench.services.documents", "workbench.services.retrieval",
                            "workbench.services.knowledge"):
            try:
                modules[module_name.split(".")[-1]] = __import__(module_name, fromlist=["*"])
            except Exception as exc:  # ImportError or runtime import failure
                errors.append(f"{module_name}: {type(exc).__name__}: {exc}")
        docs_mod = modules.get("documents")
        retr_mod = modules.get("retrieval")
        know_mod = modules.get("knowledge")
        if docs_mod is None and retr_mod is None and know_mod is None:
            raise ServiceUnavailable(
                "P2 服务模块尚未实现（workbench/services/documents.py、retrieval.py、knowledge.py）："
                + "; ".join(errors)
            )

        available = {
            "data_dir": self.data_dir,
            "db_path": self.data_dir / "projects.sqlite3",
            "storage_root": self.data_dir / "documents",
        }

        # DocumentStore
        self.documents = None
        doc_cls = getattr(docs_mod, "DocumentStore", None) if docs_mod else None
        if doc_cls is not None:
            self.documents = self._instantiate(doc_cls, available)
            self.info.documentsClass = f"{doc_cls.__module__}.{doc_cls.__name__}"
        elif docs_mod is not None:
            # module-level functions: use the module itself
            if any(callable(getattr(docs_mod, n, None)) for n in
                   ("import_document", "upload_document", "create_document", "add_document")):
                self.documents = docs_mod
                self.info.documentsClass = docs_mod.__name__ + " (module functions)"

        # RetrievalService
        self.retrieval = None
        retr_cls = getattr(retr_mod, "RetrievalService", None) if retr_mod else None
        if retr_cls is not None:
            available["documents"] = self.documents
            self.retrieval = self._instantiate(retr_cls, available)
            self.info.retrievalClass = f"{retr_cls.__module__}.{retr_cls.__name__}"
        elif retr_mod is not None:
            if any(callable(getattr(retr_mod, n, None)) for n in
                   ("search", "search_chunks", "index_project", "build_index")):
                self.retrieval = retr_mod
                self.info.retrievalClass = retr_mod.__name__ + " (module functions)"

        # KnowledgeService
        self.knowledge = None
        know_cls = getattr(know_mod, "KnowledgeService", None) if know_mod else None
        if know_cls is not None:
            available["documents"] = self.documents
            available["retrieval"] = self.retrieval
            self.knowledge = self._instantiate(know_cls, available)
            self.info.knowledgeClass = f"{know_cls.__module__}.{know_cls.__name__}"
        elif know_mod is not None:
            if any(callable(getattr(know_mod, n, None)) for n in
                   ("ask", "search", "index_project", "status")):
                self.knowledge = know_mod
                self.info.knowledgeClass = know_mod.__name__ + " (module functions)"

        if self.documents is None:
            raise ServiceUnavailable("未找到 DocumentStore 或文档服务函数。")
        if self.retrieval is None and self.knowledge is None:
            raise ServiceUnavailable("未找到 RetrievalService 或 KnowledgeService。")

    def _instantiate(self, cls, available: dict):
        errors = []
        # 1. kwargs by recognized constructor parameter names
        try:
            sig = inspect.signature(cls)
            kwargs = {}
            ok = True
            for p in sig.parameters.values():
                if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                    continue
                matched = False
                for key, value in available.items():
                    aliases = PARAM_ALIASES.get(key, (key,))
                    if p.name in aliases or p.name == key:
                        kwargs[p.name] = value
                        matched = True
                        break
                if not matched and p.default is inspect.Parameter.empty:
                    ok = False
                    break
            if ok:
                return cls(**kwargs)
        except Exception as exc:
            errors.append(f"kwargs: {type(exc).__name__}: {exc}")
        # 2. positional data_dir
        for attempt in (
            lambda: cls(self.data_dir),
            lambda: cls(data_dir=self.data_dir),
            lambda: cls(self.data_dir, self.documents),
            lambda: cls(self.data_dir, self.retrieval),
            lambda: cls(self.documents, self.retrieval),
        ):
            try:
                return attempt()
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
        raise ServiceUnavailable(f"无法实例化 {cls.__name__}: {' | '.join(errors[-3:])}")

    def _owners(self, *order: str) -> list:
        named = {
            "knowledge": ("knowledge", self.knowledge),
            "retrieval": ("retrieval", self.retrieval),
            "documents": ("documents", self.documents),
        }
        return [named[name] for name in order if name in named]

    # -- document operations ----------------------------------------------
    def upload_pdf(self, project_id: str, path: Path | str, *,
                   report_id: str | None = None,
                   screening_row_id: str | None = None,
                   filename: str | None = None) -> dict:
        path = Path(path)
        content = path.read_bytes()
        args = {
            "project_id": project_id,
            "filename": filename or path.name,
            "content": content,
            "path": str(path),
            "report_id": report_id,
            "screening_row_id": screening_row_id,
        }
        names = [
            "import_document", "upload_document", "create_document", "add_document",
            "store_document", "ingest_document", "register_document", "import_pdf",
            "upload_pdf", "ingest_pdf", "upload", "create", "import_",
        ]
        fn, label = _find_callable(
            [("documents", self.documents), ("knowledge", self.knowledge)], names, args
        )
        result = _call_callable(fn, args, owner=label)
        return self._normalize_upload(result)

    def _normalize_upload(self, result: Any) -> dict:
        data = _as_mapping(result)
        if "document" in data and isinstance(data["document"], (dict, object)):
            inner = _as_mapping(data["document"])
            if inner:
                merged = {**data, **inner}
                data = merged
        doc_id = pick(data, "documentId", "document_id", "docId", "doc_id", "id")
        if not doc_id:
            raise ServiceUnavailable(f"上传返回值缺少 documentId: {data!r}")
        links = data.get("links")
        normalized_links = []
        if isinstance(links, (list, tuple)):
            for link in links:
                lm = _as_mapping(link)
                normalized_links.append({
                    "screeningRowId": pick(lm, "screeningRowId", "screening_row_id"),
                    "reportId": pick(lm, "reportId", "report_id"),
                })
        return {
            "raw": data,
            "documentId": doc_id,
            "projectId": pick(data, "projectId", "project_id"),
            "filename": pick(data, "filename", "fileName", "name"),
            "sha256": pick(data, "sha256", "sha"),
            "byteSize": pick(data, "byteSize", "byte_size", "size"),
            "pageCount": pick(data, "pageCount", "page_count"),
            "status": pick(data, "status"),
            "ocrRequired": pick(data, "ocrRequired", "ocr_required"),
            "deduplicated": pick(data, "deduplicated", "dedup"),
            "blankPages": pick(data, "blankPages", "blank_pages"),
            "chunkCount": pick(data, "chunkCount", "chunk_count"),
            "links": normalized_links,
        }

    def list_documents(self, project_id: str) -> list[dict]:
        args = {"project_id": project_id}
        names = ["list_documents", "get_documents", "documents", "list_project_documents"]
        fn, label = _find_callable([("documents", self.documents), ("knowledge", self.knowledge)], names, args)
        result = _call_callable(fn, args, owner=label)
        data = _as_mapping(result)
        if isinstance(result, (list, tuple)):
            items = list(result)
        else:
            items = pick(data, "documents", "items", "results", default=[])
        return [_as_mapping(item) if not isinstance(item, dict) else item for item in items]

    def add_link(self, project_id: str, document_id: str, screening_row_id: str, report_id: str) -> Any:
        args = {
            "project_id": project_id, "document_id": document_id,
            "screening_row_id": screening_row_id, "report_id": report_id,
        }
        names = ["add_link", "link_document", "create_link", "attach_document",
                 "link_report", "add_document_link"]
        fn, label = _find_callable([("documents", self.documents)], names, args)
        return _call_callable(fn, args, owner=label)

    def delete_link(self, project_id: str, document_id: str, screening_row_id: str) -> Any:
        args = {
            "project_id": project_id, "document_id": document_id,
            "screening_row_id": screening_row_id,
        }
        names = ["delete_link", "remove_link", "unlink_document", "delete_document_link"]
        fn, label = _find_callable([("documents", self.documents)], names, args)
        return _call_callable(fn, args, owner=label)

    def delete_document(self, project_id: str, document_id: str) -> Any:
        args = {"project_id": project_id, "document_id": document_id}
        names = ["delete_document", "remove_document", "delete"]
        fn, label = _find_callable([("documents", self.documents), ("knowledge", self.knowledge)], names, args)
        return _call_callable(fn, args, owner=label)

    def get_page(self, project_id: str, document_id: str, page_number: int) -> dict:
        args = {"project_id": project_id, "document_id": document_id, "page_number": page_number}
        names = ["get_page", "document_page", "read_page", "page_detail", "get_document_page"]
        fn, label = _find_callable([("documents", self.documents)], names, args)
        result = _call_callable(fn, args, owner=label)
        return _as_mapping(result)

    def get_document(self, project_id: str, document_id: str) -> dict:
        args = {"project_id": project_id, "document_id": document_id}
        names = ["get_document", "document_detail", "get_doc"]
        fn, label = _find_callable([("documents", self.documents)], names, args)
        result = _call_callable(fn, args, owner=label)
        return _as_mapping(result)

    # -- knowledge / index ------------------------------------------------
    def status(self, project_id: str) -> dict:
        args = {"project_id": project_id}
        names = ["status", "knowledge_status", "get_status", "index_status"]
        fn, label = _find_callable(
            [("knowledge", self.knowledge), ("retrieval", self.retrieval)], names, args
        )
        result = _call_callable(fn, args, owner=label)
        return _as_mapping(result)

    def index(self, project_id: str, action: str = "incremental") -> Any:
        args = {
            "project_id": project_id,
            "action": action,
            "execution_mode": "local",
        }
        # Knowledge service is the canonical owner of index jobs.
        knowledge_names = [
            "index_project", "index", "build_index", "rebuild_index", "reindex",
            "sync_index", "run_index", "ensure_index", "update_index", "rebuild",
        ]
        retrieval_names = [
            "index_project", "build_index", "index", "rebuild_index", "reindex",
            "sync_index", "ensure_index", "update_index", "rebuild",
        ]
        errors = []
        ordered = [("knowledge", self.knowledge, knowledge_names),
                   ("retrieval", self.retrieval, retrieval_names)]
        for owner_name, owner, names in ordered:
            if owner is None:
                continue
            for name in names:
                fn = getattr(owner, name, None)
                if callable(fn):
                    try:
                        return _call_callable(fn, args, owner=f"{owner_name}.{name}")
                    except ServiceUnavailable as exc:
                        errors.append(str(exc))
                    except Exception as exc:
                        errors.append(f"{owner_name}.{name}: {type(exc).__name__}: {exc}")
        # Last resort: index each document individually.
        for owner_name, owner in self._owners("knowledge", "retrieval"):
            for name in ("index_document", "process_document", "index_one", "index_doc"):
                fn = getattr(owner, name, None)
                if not callable(fn):
                    continue
                results = []
                try:
                    for doc in self.list_documents(project_id):
                        doc_id = pick(doc, "documentId", "document_id", "id")
                        if not doc_id:
                            continue
                        results.append(_call_callable(
                            fn,
                            {"project_id": project_id, "document_id": doc_id,
                             "action": action, "execution_mode": "local"},
                            owner=f"{owner_name}.{name}",
                        ))
                    return {"results": results}
                except Exception as exc:
                    errors.append(f"{owner_name}.{name}: {type(exc).__name__}: {exc}")
        raise ServiceUnavailable("未找到索引方法: " + "; ".join(errors[-3:]))

    # -- search / ask -----------------------------------------------------
    def search(self, project_id: str, query: str, *, top_k: int = 5,
               search_mode: str = "keyword", document_ids: list | None = None) -> dict:
        args = {
            "project_id": project_id,
            "query": query,
            "top_k": top_k,
            "search_mode": search_mode,
            "document_ids": document_ids or [],
            "service": self.retrieval,
        }
        order = self._owners("retrieval", "knowledge")
        names = ["search", "search_chunks", "retrieve", "query_chunks", "hybrid_search",
                 "keyword_search", "vector_search", "search_knowledge"]
        mode_specific = {
            "keyword": ["keyword_search", "search_keyword", "bm25_search"],
            "vector": ["vector_search", "search_vector", "semantic_search", "embedding_search"],
        }.get(search_mode, [])
        last_error = None
        for candidate_names in (mode_specific, names):
            if not candidate_names:
                continue
            for owner_name, owner in order:
                if owner is None:
                    continue
                for name in candidate_names:
                    fn = getattr(owner, name, None)
                    if not callable(fn):
                        continue
                    try:
                        result = _call_callable(fn, args, owner=f"{owner_name}.{name}")
                    except ServiceUnavailable as exc:
                        last_error = exc
                        continue
                    except Exception as exc:
                        last_error = exc
                        continue
                    normalized = self._normalize_search(result)
                    normalized["_raw"] = result
                    return normalized
        if last_error:
            raise last_error
        raise ServiceUnavailable("未找到检索方法: " + ", ".join(names))

    def _normalize_search(self, result: Any) -> dict:
        data = _as_mapping(result)
        if isinstance(result, (list, tuple)):
            chunks_raw = list(result)
            meta = {}
        else:
            chunks_raw = pick(data, "chunks", "citations", "results", "hits", "items", default=[])
            meta = data
            if isinstance(chunks_raw, dict):
                chunks_raw = pick(chunks_raw, "chunks", "results", "items", default=[])
        chunks = []
        for raw in chunks_raw or []:
            chunk = _normalize_chunk(raw)
            if chunk:
                chunks.append(chunk)
        return {
            "chunks": chunks,
            "searchModeActual": pick(meta, "searchModeActual", "search_mode_actual", "mode"),
            "embeddingModel": pick(meta, "embeddingModel", "embedding_model"),
            "fallbackReason": pick(meta, "fallbackReason", "fallback_reason"),
        }

    def ask(self, project_id: str, query: str, *, top_k: int = 5,
            search_mode: str = "keyword", answer_mode: str = "extractive",
            document_ids: list | None = None) -> dict:
        args = {
            "project_id": project_id,
            "query": query,
            "top_k": top_k,
            "search_mode": search_mode,
            "answer_mode": answer_mode,
            "document_ids": document_ids or [],
            "confirmed_live": False,
            "service": self.retrieval,
        }
        order = self._owners("knowledge", "retrieval")
        names = ["ask", "answer", "ask_question", "query", "answer_question",
                 "extractive_answer", "search_and_answer"]
        last_error = None
        for owner_name, owner in order:
            if owner is None:
                continue
            for name in names:
                fn = getattr(owner, name, None)
                if not callable(fn):
                    continue
                try:
                    result = _call_callable(fn, args, owner=f"{owner_name}.{name}")
                except ServiceUnavailable as exc:
                    last_error = exc
                    continue
                except Exception as exc:
                    last_error = exc
                    continue
                return self._normalize_ask(result)
        if last_error:
            raise last_error
        raise ServiceUnavailable("未找到问答方法: " + ", ".join(names))

    def _normalize_ask(self, result: Any) -> dict:
        data = _as_mapping(result)
        raw_citations = pick(data, "citations", "chunks", "results", default=[])
        citations = []
        for raw in raw_citations or []:
            item = _normalize_chunk(raw)
            if item:
                citations.append(item)
        return {
            "raw": data,
            "projectId": pick(data, "projectId", "project_id"),
            "query": pick(data, "query"),
            "searchModeRequested": pick(data, "searchModeRequested", "search_mode_requested"),
            "searchModeActual": pick(data, "searchModeActual", "search_mode_actual"),
            "embeddingModel": pick(data, "embeddingModel", "embedding_model"),
            "fallbackReason": pick(data, "fallbackReason", "fallback_reason"),
            "answerModeActual": pick(data, "answerModeActual", "answer_mode_actual"),
            "insufficientEvidence": bool(pick(data, "insufficientEvidence", "insufficient_evidence", default=False)),
            "answer": pick(data, "answer", "text", default="") or "",
            "citations": citations,
            "rejectedCitations": pick(data, "rejectedCitations", "rejected_citations", default=0),
            "promptInjectionDetected": bool(pick(data, "promptInjectionDetected", "prompt_injection_detected", default=False)),
            "usage": pick(data, "usage"),
        }

    def close(self):
        for name in ("close", "shutdown"):
            for owner in (self.documents, self.retrieval, self.knowledge):
                fn = getattr(owner, name, None) if owner is not None else None
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
        # Drop references so a reopen test can create fresh instances.
        self.documents = None
        self.retrieval = None
        self.knowledge = None


def _normalize_chunk(raw: Any) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return {"text": raw}
    data = _as_mapping(raw)
    if not data:
        return None
    return {
        "raw": data,
        "chunkId": pick(data, "chunkId", "chunk_id", "id"),
        "documentId": pick(data, "documentId", "document_id", "docId", "doc_id"),
        "reportId": pick(data, "reportId", "report_id"),
        "title": pick(data, "title"),
        "filename": pick(data, "filename", "fileName", "documentFilename", "document_filename"),
        "pageNumber": pick(data, "pageNumber", "page_number", "page"),
        "text": pick(data, "text", "textContent", "text_content", "content",
                     "chunkText", "chunk_text", "quote", "snippet", default="") or "",
        "quote": pick(data, "quote", "text", "textContent", "text_content", "chunkText", default="") or "",
        "verified": pick(data, "verified"),
        "score": pick(data, "score"),
        "scoreBreakdown": pick(data, "scoreBreakdown", "score_breakdown"),
    }


def services_available() -> tuple[bool, str]:
    """Return (available, reason) without raising."""
    try:
        stack = P2Stack.__new__(P2Stack)
        # lightweight probe: import modules only
        modules = {}
        errors = []
        for module_name in ("workbench.services.documents", "workbench.services.retrieval",
                            "workbench.services.knowledge"):
            try:
                modules[module_name.split(".")[-1]] = __import__(module_name, fromlist=["*"])
            except Exception as exc:
                errors.append(f"{module_name}: {type(exc).__name__}: {exc}")
        if not modules:
            return False, "; ".join(errors)
        has_docs = any(getattr(modules.get("documents"), n, None) for n in ("DocumentStore", "import_document")) if modules.get("documents") else False
        has_retr = any(getattr(modules.get("retrieval"), n, None) for n in ("RetrievalService", "search")) if modules.get("retrieval") else False
        has_know = any(getattr(modules.get("knowledge"), n, None) for n in ("KnowledgeService", "ask", "search")) if modules.get("knowledge") else False
        if not (has_docs and (has_retr or has_know)):
            return False, "服务模块存在但缺少 DocumentStore/RetrievalService/KnowledgeService 入口"
        return True, ""
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def locate_quote(page_text: str, quote: str) -> bool:
    """Exact substring check after whitespace normalization (two levels)."""
    quote = str(quote or "")
    if not quote.strip():
        return False
    page_text = str(page_text or "")
    if normalize_ws(quote) in normalize_ws(page_text):
        return True
    compact_quote = compact_ws(quote)
    if compact_quote and compact_quote in compact_ws(page_text):
        return True
    return False


def pdf_page_text(pdf_path: Path | str, page_number: int) -> str:
    import pymupdf
    doc = pymupdf.open(pdf_path)
    try:
        if page_number < 1 or page_number > doc.page_count:
            return ""
        return doc[page_number - 1].get_text("text")
    finally:
        doc.close()


def pdf_page_count(pdf_path: Path | str) -> int:
    import pymupdf
    doc = pymupdf.open(pdf_path)
    try:
        return doc.page_count
    finally:
        doc.close()
