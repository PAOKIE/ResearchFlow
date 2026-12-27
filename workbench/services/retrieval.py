"""Project-isolated hybrid retrieval (keyword + local vector) for ResearchFlow P2.

Owns the knowledge_* SQLite tables in the same projects.sqlite3 database.
Reads documents / document_links / document_pages / document_chunks created by
documents.py and gracefully tolerates their absence.

Never calls a paid API. Embeddings come from a lazy-loaded local fastembed model
(or an injected embedder for tests); when unavailable, retrieval explicitly
degrades to fully offline keyword search with a readable fallbackReason.
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

from .tasks import ApiError, REQUEST_ID, require_id
from . import query_understanding as qu
from .reranker import (
    Reranker,
    RERANKER_MODES,
    is_header_footer_text,
    probe_cross_encoder,
)

try:  # numpy is available in .venv-p2, but keep a stdlib fallback.
    import numpy as _np
except Exception:  # pragma: no cover - only hit without numpy
    _np = None


DEFAULT_EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
KEYWORD_STATE_MODEL = "keyword-only"
VALID_STATUSES = ("uploaded", "parsed", "needs_ocr", "encrypted", "corrupt", "indexed")
INVALID_DOCUMENT_STATUSES = {
    "needs_ocr": ("NEEDS_OCR", "文档为扫描件或缺少文本层，需要 OCR，已跳过向量索引。"),
    "encrypted": ("PDF_ENCRYPTED", "文档已加密，无法解析，已跳过索引。"),
    "corrupt": ("PDF_CORRUPT", "文档损坏，无法解析，已跳过索引。"),
}
SKIP_ERROR_CODES = {
    "NEEDS_OCR", "PDF_ENCRYPTED", "PDF_CORRUPT", "NO_CHUNKS", "UNCHANGED",
}
SEARCH_MODES = ("hybrid", "vector", "keyword")
INDEX_ACTIONS = ("incremental", "rebuild")
EXECUTION_MODES = ("local", "n8n")

RRF_K = 60
BM25_K1 = 1.5
BM25_B = 0.75
# Expansion-only recall is strictly discounted below original-query recall so
# expanded terms never outrank / pollute original-term matches.
EXPANSION_RECALL_WEIGHT = 0.35

DEFAULT_MODEL_CACHE_DIR = (
    Path(__file__).resolve().parents[2] / ".venv-p2" / "models"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_index_state (
    project_id TEXT PRIMARY KEY,
    index_version INTEGER NOT NULL DEFAULT 0,
    embedding_model TEXT NOT NULL DEFAULT '',
    embedding_dim INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'keyword',
    vector_file_relpath TEXT,
    doc_count INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    indexed_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge_chunk_vectors (
    chunk_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    model_name TEXT NOT NULL,
    vector_dim INTEGER NOT NULL DEFAULT 0,
    vector_blob BLOB NOT NULL,
    chunk_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge_index_jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    total_docs INTEGER NOT NULL DEFAULT 0,
    processed_docs INTEGER NOT NULL DEFAULT 0,
    skipped_docs INTEGER NOT NULL DEFAULT 0,
    failed_docs INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    request_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS knowledge_index_job_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, document_id)
);
CREATE INDEX IF NOT EXISTS knowledge_vectors_project
    ON knowledge_chunk_vectors(project_id, document_id);
CREATE INDEX IF NOT EXISTS knowledge_vectors_project_doc
    ON knowledge_chunk_vectors(project_id, chunk_id);
CREATE INDEX IF NOT EXISTS knowledge_jobs_project
    ON knowledge_index_jobs(project_id, created_at);
CREATE INDEX IF NOT EXISTS knowledge_job_items_job
    ON knowledge_index_job_items(job_id, status);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Tokenisation / keyword scoring (fully offline, stdlib only)
# ---------------------------------------------------------------------------

_EN_WORD = re.compile(r"[a-z0-9]+")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")

_EN_STOP = frozenset({
    "what", "which", "how", "who", "when", "where", "why", "is", "are", "was",
    "were", "be", "been", "being", "the", "a", "an", "of", "for", "and", "or",
    "to", "in", "on", "at", "by", "with", "from", "as", "that", "this", "these",
    "those", "do", "does", "did", "can", "could", "should", "would", "will",
    "please", "list", "find", "show", "give", "tell", "about", "using", "use",
    "used", "paper", "papers", "study", "studies", "research", "article",
    "articles", "literature", "project", "indexed", "any", "all", "have", "has",
    "had", "it", "its", "their", "there", "than", "then", "also", "into", "over",
    "under", "between", "among", "if", "whether", "not", "no", "there", "we",
    "our", "this", "that", "these", "those", "some", "such", "may", "might",
    "one", "two", "new", "via", "per", "each", "more", "most", "less", "least",
    "does", "did", "was", "were", "been", "being", "am", "say", "says", "said",
    "describe", "describes", "described", "mention", "mentions", "mentioned",
    "discuss", "discusses", "discussed", "explain", "explains", "explained",
    "detail", "details", "provide", "provides", "summarize", "summarise",
    "according", "tell", "paper's", "study's", "find", "finds", "found",
})

_ZH_STOP = frozenset({
    "哪些", "什么", "如何", "怎么", "怎样", "是否", "有没有", "请问", "请", "帮我",
    "找出", "列出", "总结", "概括", "论文", "文献", "文章", "项目", "已索引", "索引",
    "原文", "中的", "里面", "关于", "对于", "以及", "或者", "还是", "可以", "能否",
    "能够", "使用", "用于", "进行", "通过", "基于", "相关", "有关", "问题", "回答",
    "证据", "依据", "的", "了", "吗", "呢", "是", "在", "和", "与", "及", "哪", "些",
    "中", "里", "有", "无", "对", "把", "被", "为", "我", "你", "他", "她", "它",
    "们", "这", "那", "个", "篇", "种", "吗", "吧", "啊", "呀", "么", "之", "其",
    "吗", "呢", "嘛", "哦", "嗯", "好", "很", "非常", "比较", "一下", "一些", "哪些",
    "说明", "描述", "介绍", "讨论", "指出", "表明", "显示", "告诉", "提及", "提到",
    "这篇", "该文", "本文", "本文中", "论文中", "文献中", "里面", "具体", "能否", "可否",
})


def tokenize(text: str) -> list[str]:
    """Tokenise English words (lowercase, len>=2) and CJK bigrams (single-char fallback)."""
    if not isinstance(text, str):
        return []
    lowered = text.lower()
    tokens: list[str] = [w for w in _EN_WORD.findall(lowered) if len(w) >= 2]
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def query_core_tokens(text: str) -> list[str]:
    """Unique informative query tokens (stopwords removed) used for evidence coverage."""
    seen: dict[str, None] = {}
    for token in tokenize(text):
        if token in _EN_STOP or token in _ZH_STOP:
            continue
        if len(token) == 1 and token in _ZH_STOP:
            continue
        seen.setdefault(token, None)
    return list(seen)


def normalize_whitespace(text: str) -> str:
    if not isinstance(text, str):
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _bm25_keyword_scores(
    texts: list[tuple[str, str]], query: str
) -> dict[str, dict]:
    """Return chunk_id -> {raw, score(normalized), coverage} for BM25-style keyword search."""
    query_tokens = list(dict.fromkeys(tokenize(query)))
    if not query_tokens or not texts:
        return {}
    doc_tokens = [(chunk_id, tokenize(text)) for chunk_id, text in texts]
    total = len(doc_tokens)
    df: Counter[str] = Counter()
    doc_sets: list[set[str]] = []
    total_len = 0
    for _, tokens in doc_tokens:
        token_set = set(tokens)
        doc_sets.append(token_set)
        total_len += len(tokens)
        for token in token_set:
            df[token] += 1
    avgdl = (total_len / total) if total else 1.0
    if avgdl <= 0:
        avgdl = 1.0

    idf: dict[str, float] = {}
    for token in query_tokens:
        freq = df.get(token, 0)
        if freq == 0:
            # No document contains the term: contributes 0 to every chunk.
            idf[token] = 0.0
        else:
            idf[token] = math.log(1.0 + (total - freq + 0.5) / (freq + 0.5))

    results: dict[str, dict] = {}
    for index, (chunk_id, tokens) in enumerate(doc_tokens):
        if not tokens:
            continue
        tf = Counter(tokens)
        dl = len(tokens)
        raw = 0.0
        matched = 0
        for token in query_tokens:
            count = tf.get(token, 0)
            if count <= 0:
                continue
            matched += 1
            term_idf = idf.get(token, 0.0)
            if term_idf <= 0:
                continue
            denom = count + BM25_K1 * (1.0 - BM25_B + BM25_B * dl / avgdl)
            raw += term_idf * (count * (BM25_K1 + 1.0) / denom)
        if raw <= 0:
            continue
        coverage = matched / len(query_tokens)
        normalized = raw / (raw + 1.0)
        score = normalized * (0.5 + 0.5 * coverage)
        results[chunk_id] = {
            "raw": raw,
            "normalized": normalized,
            "coverage": coverage,
            "score": score,
        }
    return results


def keyword_scores(texts: list[tuple[str, str]], query: str) -> dict[str, dict]:
    """Public explainable BM25-style keyword scores: id -> {raw, normalized, coverage, score}."""
    return _bm25_keyword_scores(texts, query)


def keyword_score(text: str, query: str) -> dict:
    """Single-text keyword score helper (same BM25 tokenizer as retrieval.search)."""
    text = text if isinstance(text, str) else ""
    scores = _bm25_keyword_scores([("text", text)], query)
    return scores.get(
        "text",
        {"raw": 0.0, "normalized": 0.0, "coverage": 0.0, "score": 0.0},
    )


# ---------------------------------------------------------------------------
# Vector packing / local embedder
# ---------------------------------------------------------------------------

def pack_vector(vector: list[float]) -> bytes:
    if _np is not None:
        return _np.asarray(vector, dtype="<f4").tobytes()
    return struct.pack("<%df" % len(vector), *vector)  # pragma: no cover


def unpack_vector(blob: bytes, dim: int) -> list[float] | None:
    if not isinstance(blob, (bytes, bytearray, memoryview)) or dim <= 0:
        return None
    if len(blob) != dim * 4:
        return None
    if _np is not None:
        values = _np.frombuffer(blob, dtype="<f4")
        return [float(value) for value in values]
    return list(struct.unpack("<%df" % dim, blob))  # pragma: no cover


def _normalize_vector(values) -> list[float]:
    try:
        floats = [float(value) for value in values]
    except (TypeError, ValueError, OverflowError):
        raise ValueError("嵌入向量包含非数值元素")
    if not floats:
        raise ValueError("嵌入向量为空")
    if any(not math.isfinite(value) for value in floats):
        raise ValueError("嵌入向量包含非有限值")
    norm = math.sqrt(sum(value * value for value in floats))
    if norm <= 0:
        raise ValueError("嵌入向量为零向量")
    return [value / norm for value in floats]


class EmbeddingUnavailable(Exception):
    """Raised internally when local embeddings cannot be produced."""


class LocalEmbedder:
    """Lazy, thread-safe local fastembed adapter.

    The model is only loaded when local cache files exist or downloading is
    explicitly allowed. If fastembed/model is unavailable, never fabricate
    vectors: report ``available == False`` with a readable fallback reason.
    """

    def __init__(
        self,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        cache_dir=None,
        allow_download: bool = False,
    ):
        self.model_name = model_name or DEFAULT_EMBEDDING_MODEL
        self.cache_dir = Path(cache_dir) if cache_dir else DEFAULT_MODEL_CACHE_DIR
        self.allow_download = bool(allow_download)
        self._lock = threading.Lock()
        self._model = None
        self._load_attempted = False
        self._fallback_reason: str | None = None

    # -- availability -----------------------------------------------------
    def _cache_present(self) -> bool:
        try:
            if not self.cache_dir.is_dir():
                return False
            hints = (".onnx", ".bin", ".safetensors", ".tar.gz")
            for path in self.cache_dir.rglob("*"):
                if not path.is_file():
                    continue
                name = str(path).lower()
                if any(name.endswith(suffix) for suffix in hints):
                    return True
                slug = self.model_name.split("/")[-1].lower()
                if slug and slug in name:
                    return True
        except OSError:
            return False
        return False

    def _precheck(self) -> str | None:
        if importlib.util.find_spec("fastembed") is None:
            return "未安装 fastembed 本地依赖，已降级为离线关键词检索。"
        if not self.allow_download and not self._cache_present():
            return (
                f"本地模型缓存目录未找到 {self.model_name} 模型文件，且未显式允许下载，"
                "已降级为离线关键词检索。"
            )
        return None

    def probe(self) -> tuple[bool, str | None]:
        """Cheap availability check that does not load model weights."""
        if self._model is not None:
            return True, None
        if self._load_attempted and self._fallback_reason:
            return False, self._fallback_reason
        reason = self._precheck()
        if reason:
            return False, reason
        return True, None

    @property
    def available(self) -> bool:
        ok, _ = self.probe()
        return ok

    @property
    def fallback_reason(self) -> str | None:
        ok, reason = self.probe()
        return None if ok else reason

    def ensure_loaded(self) -> tuple[bool, str | None]:
        with self._lock:
            if self._model is not None:
                return True, None
            if self._load_attempted and self._fallback_reason:
                return False, self._fallback_reason
            reason = self._precheck()
            if reason:
                self._load_attempted = True
                self._fallback_reason = reason
                return False, reason
            self._load_attempted = True
            try:
                from fastembed import TextEmbedding

                kwargs = {
                    "model_name": self.model_name,
                    "cache_dir": str(self.cache_dir),
                }
                if not self.allow_download:
                    kwargs["local_files_only"] = True
                self._model = TextEmbedding(**kwargs)
            except Exception as exc:  # noqa: BLE001 - degrade explicitly
                self._fallback_reason = (
                    f"本地 embedding 模型加载失败（{type(exc).__name__}），"
                    "已降级为离线关键词检索；请检查模型缓存或重新下载。"
                )
                self._model = None
                return False, self._fallback_reason
            return True, None

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        ok, reason = self.ensure_loaded()
        if not ok:
            raise EmbeddingUnavailable(reason or "本地 embedding 模型不可用。")
        if not texts:
            return []
        try:
            raw = list(self._model.embed(list(texts)))
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingUnavailable(
                f"本地 embedding 推理失败（{type(exc).__name__}），已降级为离线关键词检索。"
            ) from None
        vectors: list[list[float]] = []
        for item in raw:
            try:
                vectors.append(_normalize_vector(item))
            except ValueError as exc:
                raise EmbeddingUnavailable(
                    f"本地 embedding 输出无效（{exc}），已降级为离线关键词检索。"
                ) from None
        if len(vectors) != len(texts):
            raise EmbeddingUnavailable(
                "本地 embedding 返回数量与输入不一致，已降级为离线关键词检索。"
            )
        return vectors


def embedder_model_name(embedder) -> str:
    for attr in ("model_name", "model", "name"):
        value = getattr(embedder, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return type(embedder).__name__


def _generic_availability(embedder) -> tuple[bool, str | None]:
    flag = getattr(embedder, "available", None)
    if callable(flag):
        try:
            flag = flag()
        except Exception:  # noqa: BLE001
            flag = False
    if isinstance(flag, bool) and not flag:
        reason = getattr(embedder, "fallback_reason", None)
        if isinstance(reason, str) and reason.strip():
            return False, reason.strip()
        return False, "嵌入模型不可用，已降级为离线关键词检索。"
    return True, None


def _call_embedding_method(embedder, texts: list[str]):
    for method_name in ("embed_texts", "embed_documents", "embed", "encode"):
        method = getattr(embedder, method_name, None)
        if callable(method):
            return method(list(texts))
    if callable(embedder):
        return embedder(list(texts))
    raise TypeError("embedder 缺少可用的嵌入方法")


def compute_embeddings(
    embedder, texts: list[str]
) -> tuple[list[list[float]] | None, str, str | None]:
    """Return (normalized_vectors, model_name, fallback_reason)."""
    if not texts:
        return [], embedder_model_name(embedder), None
    model_name = embedder_model_name(embedder)
    if isinstance(embedder, LocalEmbedder):
        ok, reason = embedder.ensure_loaded()
        if not ok:
            return None, model_name, reason or "本地 embedding 模型不可用。"
    else:
        ok, reason = _generic_availability(embedder)
        if not ok:
            return None, model_name, reason
    try:
        raw = _call_embedding_method(embedder, texts)
        if raw is None:
            raise ValueError("嵌入模型未返回结果")
        raw_list = list(raw)
        if len(raw_list) != len(texts):
            raise ValueError("嵌入结果数量与输入不一致")
        vectors = [_normalize_vector(item) for item in raw_list]
    except Exception as exc:  # noqa: BLE001 - degrade explicitly, never fake vectors
        return (
            None,
            model_name,
            f"嵌入模型调用失败（{type(exc).__name__}），已降级为离线关键词检索。",
        )
    return vectors, model_name, None


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return now()


def _table_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _ensure_project_exists(conn, project_id: str) -> None:
    if _table_exists(conn, "projects"):
        row = conn.execute(
            "SELECT 1 FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "找不到该项目。")


def _doc_row(conn, document_id: str) -> dict | None:
    if not _table_exists(conn, "documents"):
        return None
    row = conn.execute(
        "SELECT * FROM documents WHERE document_id=?", (document_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def _load_chunks(conn, project_id: str, document_id: str | None = None) -> list[dict]:
    if not _table_exists(conn, "document_chunks"):
        return []
    sql = "SELECT * FROM document_chunks WHERE project_id=?"
    params: list = [project_id]
    if document_id is not None:
        sql += " AND document_id=?"
        params.append(document_id)
    sql += " ORDER BY document_id, page_number, chunk_index, char_start, rowid"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


class _MetadataCache:
    """Project metadata snapshot used to annotate search / citation results."""

    def __init__(self, conn, project_id: str):
        self.project_id = project_id
        self.documents: dict[str, dict] = {}
        self.links: dict[str, list[dict]] = {}
        self.screening_by_report: dict[str, str] = {}
        self.screening_by_row: dict[str, str] = {}
        self._by_doc: dict[str, dict] = {}
        if _table_exists(conn, "projects"):
            row = conn.execute(
                "SELECT payload FROM projects WHERE id=?", (project_id,)
            ).fetchone()
            if row is not None:
                try:
                    payload = json.loads(row["payload"] or "{}")
                except (ValueError, TypeError):
                    payload = {}
                screening = payload.get("screening", []) if isinstance(payload, dict) else []
                if isinstance(screening, list):
                    for item in screening:
                        if not isinstance(item, dict):
                            continue
                        title = item.get("title")
                        if not isinstance(title, str):
                            title = ""
                        report_id = item.get("reportId")
                        row_id = item.get("id")
                        if isinstance(report_id, str) and report_id and title:
                            self.screening_by_report.setdefault(report_id, title)
                        if isinstance(row_id, str) and row_id and title:
                            self.screening_by_row.setdefault(row_id, title)
        if _table_exists(conn, "documents"):
            for row in conn.execute(
                "SELECT * FROM documents WHERE project_id=?", (project_id,)
            ).fetchall():
                data = dict(row)
                self.documents[data.get("document_id", "")] = data
        if _table_exists(conn, "document_links"):
            for row in conn.execute(
                "SELECT * FROM document_links WHERE project_id=? ORDER BY rowid",
                (project_id,),
            ).fetchall():
                data = dict(row)
                self.links.setdefault(data.get("document_id", ""), []).append(data)

    def annotate(self, document_id: str, page_number: int) -> dict:
        base = self._by_doc.get(document_id)
        if base is None:
            doc = self.documents.get(document_id, {})
            filename = doc.get("filename") or ""
            links = self.links.get(document_id, [])
            report_ids: list[str] = []
            for link in links:
                report_id = link.get("report_id") or ""
                if report_id and report_id not in report_ids:
                    report_ids.append(report_id)
            report_id = ""
            if links:
                first = links[0].get("report_id") or ""
                report_id = first or (report_ids[0] if report_ids else "")
            title = ""
            for link in links:
                rid = link.get("report_id") or ""
                sid = link.get("screening_row_id") or ""
                if rid and self.screening_by_report.get(rid):
                    title = self.screening_by_report[rid]
                    break
                if sid and self.screening_by_row.get(sid):
                    title = self.screening_by_row[sid]
                    break
            if not title:
                title = filename
            base = {
                "documentId": document_id,
                "reportId": report_id,
                "reportIds": report_ids,
                "title": title,
                "filename": filename,
            }
            self._by_doc[document_id] = base
        page = int(page_number) if isinstance(page_number, int) and page_number > 0 else 0
        return {
            **base,
            "openUrl": (
                f"/api/documents/{document_id}/file?projectId={self.project_id}"
                f"#page={page}"
            ),
        }


def _parse_screening_ids(document_ids) -> list[str]:
    if document_ids is None:
        return []
    if not isinstance(document_ids, list):
        raise ApiError(400, "documentIds 须为字符串数组。", "INVALID_REQUEST")
    result: list[str] = []
    for value in document_ids:
        if not isinstance(value, str) or not value.strip():
            raise ApiError(400, "documentIds 须为字符串数组。", "INVALID_REQUEST")
        if value not in result:
            result.append(value)
    return result


class RetrievalService:
    def __init__(
        self,
        db_path,
        *,
        embedder=None,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        model_cache_dir=None,
        allow_model_download: bool = False,
    ):
        self.db_path = Path(db_path)
        self.model_name = model_name or DEFAULT_EMBEDDING_MODEL
        self._model_cache_dir = (
            model_cache_dir
            or os.getenv("RESEARCHFLOW_MODEL_CACHE_DIR")
            or DEFAULT_MODEL_CACHE_DIR
        )
        if embedder is None:
            allow_download = allow_model_download or (
                str(os.getenv("RESEARCHFLOW_ALLOW_MODEL_DOWNLOAD", "")).strip().lower()
                in ("1", "true", "yes", "on")
            )
            embedder = LocalEmbedder(
                model_name=self.model_name,
                cache_dir=self._model_cache_dir,
                allow_download=allow_download,
            )
        self.embedder = embedder
        self._rerankers: dict[str, Reranker] = {}
        self._reranker_lock = threading.Lock()
        self.ensure_schema()

    def _get_reranker(self, mode: str) -> Reranker:
        with self._reranker_lock:
            reranker = self._rerankers.get(mode)
            if reranker is None:
                reranker = Reranker(mode=mode, cache_dir=self._model_cache_dir)
                self._rerankers[mode] = reranker
            return reranker

    # -- connection / schema ---------------------------------------------
    def connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.db_path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def ensure_schema(self) -> None:
        with closing(self.connect()) as conn, conn:
            conn.executescript(SCHEMA)

    # -- metadata ---------------------------------------------------------
    def document_metadata(self, project_id: str, document_id: str) -> dict:
        require_id(project_id)
        require_id(document_id)
        with closing(self.connect()) as conn:
            cache = _MetadataCache(conn, project_id)
            return cache.annotate(document_id, 0)

    def _embedding_probe(self) -> tuple[bool, str | None, str]:
        model_name = embedder_model_name(self.embedder)
        if isinstance(self.embedder, LocalEmbedder):
            ok, reason = self.embedder.probe()
            return ok, reason, model_name
        flag = getattr(self.embedder, "available", None)
        if callable(flag):
            try:
                flag = flag()
            except Exception:  # noqa: BLE001
                flag = False
        if isinstance(flag, bool) and not flag:
            reason = getattr(self.embedder, "fallback_reason", None)
            if not isinstance(reason, str) or not reason.strip():
                reason = "嵌入模型不可用，已降级为离线关键词检索。"
            return False, reason, model_name
        return True, None, model_name

    # -- state ------------------------------------------------------------
    def _sync_state(
        self,
        conn,
        project_id: str,
        *,
        model_name: str,
        bump: bool,
    ) -> dict:
        existing = conn.execute(
            "SELECT * FROM knowledge_index_state WHERE project_id=?",
            (project_id,),
        ).fetchone()
        version = int(existing["index_version"]) if existing is not None else 0
        if bump:
            version += 1
        vector_rows = conn.execute(
            """
            SELECT vector_dim, model_name, vector_blob FROM knowledge_chunk_vectors
            WHERE project_id=? AND vector_dim > 0 AND model_name != ?
            """,
            (project_id, KEYWORD_STATE_MODEL),
        ).fetchall()
        valid_vectors = [
            row for row in vector_rows
            if len(row["vector_blob"] or b"") == int(row["vector_dim"]) * 4
        ]
        vector_count = len(valid_vectors)
        mode = "vector" if vector_count > 0 else "keyword"
        embedding_dim = max((int(row["vector_dim"]) for row in valid_vectors), default=0)
        stored_model = model_name
        if valid_vectors:
            stored_model = valid_vectors[0]["model_name"] or model_name
        indexed_docs = conn.execute(
            "SELECT COUNT(DISTINCT document_id) FROM knowledge_chunk_vectors WHERE project_id=?",
            (project_id,),
        ).fetchone()[0]
        chunk_count = 0
        if _table_exists(conn, "document_chunks"):
            chunk_count = conn.execute(
                "SELECT COUNT(*) FROM document_chunks WHERE project_id=?",
                (project_id,),
            ).fetchone()[0]
        timestamp = _utc_now()
        if existing is None:
            conn.execute(
                """
                INSERT INTO knowledge_index_state
                (project_id, index_version, embedding_model, embedding_dim, mode,
                 vector_file_relpath, doc_count, chunk_count, indexed_at, updated_at)
                VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    project_id, version, stored_model, embedding_dim, mode,
                    int(indexed_docs), int(chunk_count), timestamp, timestamp,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE knowledge_index_state
                SET index_version=?, embedding_model=?, embedding_dim=?, mode=?,
                    doc_count=?, chunk_count=?, indexed_at=?, updated_at=?
                WHERE project_id=?
                """,
                (
                    version, stored_model, embedding_dim, mode, int(indexed_docs),
                    int(chunk_count), timestamp, timestamp, project_id,
                ),
            )
        return {
            "indexVersion": version,
            "mode": mode,
            "embeddingModel": stored_model,
            "embeddingDim": embedding_dim,
            "docCount": int(indexed_docs),
            "chunkCount": int(chunk_count),
            "vectorCount": vector_count,
        }

    def _bump_state_only(self, conn, project_id: str, model_name: str) -> dict:
        return self._sync_state(conn, project_id, model_name=model_name, bump=True)

    # -- P2.6 filters ------------------------------------------------------
    _EXPERIMENT_CANONICALS = {
        "bench": ("bench_experiment", ("台架实验", "实验平台", "bench test", "bench experiment", "experimental setup")),
        "simulation": ("finite_element_simulation", ("有限元仿真", "仿真", "数值模拟", "simulation", "finite element")),
        "review": ("review_document", ("综述", "文献综述", "literature review", "review article", "survey paper")),
    }

    @staticmethod
    def _experiment_forms(experiment_type: str) -> list[str]:
        canonical, fallback = RetrievalService._EXPERIMENT_CANONICALS[experiment_type]
        for entries in qu.load_terms_config().get("domains", {}).values():
            for entry in entries:
                if entry.get("canonical") == canonical:
                    forms = [
                        form
                        for field in ("zh", "en", "abbr")
                        for form in entry.get(field, [])
                    ]
                    if forms:
                        return forms
        return list(fallback)

    @staticmethod
    def _p26_filter_chunks(chunks, section_filter, method_filter, experiment_type_filter):
        experiment_forms = (
            RetrievalService._experiment_forms(experiment_type_filter)
            if experiment_type_filter else None
        )
        kept = []
        for row in chunks:
            text = row.get("text_content") or ""
            if section_filter:
                sections = qu.detect_sections(text)
                if not any(section in sections for section in section_filter):
                    continue
            if method_filter and not qu.find_term_hits(text, method_filter):
                continue
            if experiment_forms and not qu.find_term_hits(text, experiment_forms):
                continue
            kept.append(row)
        return kept

    # -- search -----------------------------------------------------------
    def search(
        self,
        project_id: str,
        query: str,
        *,
        top_k: int = 5,
        search_mode: str = "hybrid",
        document_ids=None,
        use_expansion=None,
        reranker_mode=None,
        candidate_k: int = 20,
        query_analysis=None,
        use_multi_query: bool = False,
        document_aware: bool = False,
        section_filter=None,
        method_filter=None,
        experiment_type_filter=None,
        dynamic_evidence: bool = False,
    ) -> dict:
        """Hybrid retrieval with optional P2.5 query expansion + reranking.

        Backwards compatibility: when none of the P2.5 parameters
        (use_expansion / reranker_mode / query_analysis) are passed, behaviour
        and chunk shape are exactly the P2 pipeline (no expansion, no rerank).
        When any of them is passed explicitly, the P2.5 pipeline runs with
        effective defaults use_expansion=True and reranker_mode="heuristic".

        P2.6 optional flags (all default-off, implying the P2.5 pipeline):
        use_multi_query / document_aware / section_filter / method_filter /
        experiment_type_filter / dynamic_evidence.
        """
        total_start = time.perf_counter()
        require_id(project_id)
        if not isinstance(query, str) or not query.strip():
            raise ApiError(400, "检索问题不能为空。", "INVALID_REQUEST")
        query = query.strip()
        if len(query) > 2000:
            raise ApiError(400, "检索问题过长。", "INVALID_REQUEST")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 50:
            raise ApiError(400, "topK 须为 1–50 的整数。", "INVALID_REQUEST")
        if search_mode not in SEARCH_MODES:
            raise ApiError(
                400, "searchMode 仅支持 hybrid、vector 或 keyword。", "INVALID_MODE"
            )
        if use_expansion is not None and not isinstance(use_expansion, bool):
            raise ApiError(400, "useExpansion 须为布尔值。", "INVALID_REQUEST")
        if reranker_mode is not None and reranker_mode not in RERANKER_MODES:
            raise ApiError(
                400, "rerankerMode 仅支持 none、heuristic 或 cross_encoder。",
                "INVALID_MODE",
            )
        if (
            isinstance(candidate_k, bool)
            or not isinstance(candidate_k, int)
            or not 5 <= candidate_k <= 50
        ):
            raise ApiError(400, "candidateK 须为 5–50 的整数。", "INVALID_REQUEST")
        if query_analysis is not None and not isinstance(query_analysis, dict):
            raise ApiError(400, "queryAnalysis 须为对象。", "INVALID_REQUEST")
        for flag_name, flag in (
            ("useMultiQuery", use_multi_query),
            ("documentAware", document_aware),
            ("dynamicEvidence", dynamic_evidence),
        ):
            if not isinstance(flag, bool):
                raise ApiError(400, f"{flag_name} 须为布尔值。", "INVALID_REQUEST")
        for filter_name, value in (
            ("sectionFilter", section_filter),
            ("methodFilter", method_filter),
        ):
            if value is not None and (
                not isinstance(value, list)
                or any(not isinstance(v, str) or not v.strip() for v in value)
            ):
                raise ApiError(400, f"{filter_name} 须为非空字符串列表。", "INVALID_REQUEST")
        if experiment_type_filter is not None and experiment_type_filter not in (
            "bench", "simulation", "review"
        ):
            raise ApiError(
                400, "experimentTypeFilter 仅支持 bench、simulation 或 review。",
                "INVALID_REQUEST",
            )
        doc_filter = _parse_screening_ids(document_ids)
        model_name = embedder_model_name(self.embedder)

        p26_enabled = (
            use_multi_query
            or document_aware
            or section_filter is not None
            or method_filter is not None
            or experiment_type_filter is not None
            or dynamic_evidence
        )
        p25_enabled = (
            use_expansion is not None
            or reranker_mode is not None
            or query_analysis is not None
            or p26_enabled
        )
        effective_expansion = bool(use_expansion) if use_expansion is not None else True
        effective_reranker = reranker_mode if reranker_mode is not None else "heuristic"
        if not p25_enabled:
            effective_expansion = False
            effective_reranker = "none"
        recall_k = max(candidate_k, top_k) if p25_enabled else top_k

        qu_start = time.perf_counter()
        if query_analysis is not None:
            analysis = dict(query_analysis)
            analysis.setdefault("originalQuery", query)
        else:
            analysis = qu.analyze_query(query)
        qu_ms = (time.perf_counter() - qu_start) * 1000.0
        expanded_terms = analysis.get("expandedTerms") or []
        core_concepts = analysis.get("coreConcepts") or []

        retrieval_start = time.perf_counter()
        with closing(self.connect()) as conn:
            _ensure_project_exists(conn, project_id)
            chunks = _load_chunks(conn, project_id)
            if doc_filter:
                allowed = set(doc_filter)
                chunks = [row for row in chunks if row.get("document_id") in allowed]
            if section_filter or method_filter or experiment_type_filter:
                chunks = self._p26_filter_chunks(
                    chunks, section_filter, method_filter, experiment_type_filter
                )
            state = conn.execute(
                "SELECT * FROM knowledge_index_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            state_dim = int(state["embedding_dim"]) if state is not None else 0
            meta_cache = _MetadataCache(conn, project_id)

            chunk_by_id: dict[str, dict] = {}
            texts: list[tuple[str, str]] = []
            for row in chunks:
                chunk_id = row.get("chunk_id")
                if not isinstance(chunk_id, str) or not chunk_id:
                    continue
                chunk_by_id[chunk_id] = row
                text = row.get("text_content")
                texts.append((chunk_id, text if isinstance(text, str) else ""))

            keyword = _bm25_keyword_scores(texts, query)
            keyword_exp: dict[str, dict] = {}
            if (
                effective_expansion
                and expanded_terms
                and search_mode in ("hybrid", "keyword")
            ):
                keyword_exp = _bm25_keyword_scores(texts, " ".join(expanded_terms))

            vector_scores: dict[str, float] = {}
            vector_available = False
            fallback_reason: str | None = None
            embedding_dim = state_dim
            actual = search_mode

            if search_mode in ("vector", "hybrid"):
                if not chunks:
                    fallback_reason = "项目暂无已索引的文档切片，无法生成查询向量，已返回空结果。"
                    actual = "keyword"
                else:
                    q_vectors, q_model, reason = compute_embeddings(self.embedder, [query])
                    if q_vectors is None or not q_vectors:
                        fallback_reason = reason or "本地 embedding 模型不可用，已降级为离线关键词检索。"
                        model_name = q_model or model_name
                        actual = "keyword"
                    else:
                        q_vector = q_vectors[0]
                        embedding_dim = len(q_vector)
                        model_name = q_model or model_name
                        vector_rows = conn.execute(
                            """
                            SELECT chunk_id, vector_dim, vector_blob, model_name
                            FROM knowledge_chunk_vectors
                            WHERE project_id=?
                            """,
                            (project_id,),
                        ).fetchall()
                        usable_rows = [
                            row for row in vector_rows
                            if row["chunk_id"] in chunk_by_id
                            and int(row["vector_dim"]) == len(q_vector)
                            and row["model_name"] == model_name
                            and row["model_name"] != KEYWORD_STATE_MODEL
                        ]
                        if not usable_rows:
                            fallback_reason = (
                                f"项目尚无与 {model_name} 匹配的向量索引，"
                                "已降级为离线关键词检索。"
                            )
                            actual = "keyword"
                        else:
                            vector_available = True
                            for row in usable_rows:
                                dim = int(row["vector_dim"])
                                values = unpack_vector(row["vector_blob"], dim)
                                if values is None:
                                    continue
                                cosine = sum(a * b for a, b in zip(q_vector, values))
                                if cosine > 0.01:
                                    vector_scores[row["chunk_id"]] = cosine
                            if search_mode == "vector":
                                actual = "vector"
                            else:
                                actual = "vector+keyword" if vector_available else "keyword"

            combined: dict[str, dict] = {}
            if search_mode == "keyword" or not vector_available:
                actual = "keyword"
                for chunk_id, kw in keyword.items():
                    combined[chunk_id] = {
                        "score": kw["score"],
                        "vector": None,
                        "keyword": kw["score"],
                    }
            elif search_mode == "vector":
                actual = "vector"
                for chunk_id, cosine in vector_scores.items():
                    kw = keyword.get(chunk_id)
                    kw_score = kw["score"] if kw else 0.0
                    combined[chunk_id] = {
                        "score": cosine,
                        "vector": cosine,
                        "keyword": kw_score,
                    }
            else:  # hybrid with usable vectors
                actual = "vector+keyword"
                vector_ranked = sorted(
                    vector_scores.items(), key=lambda item: (-item[1], item[0])
                )
                keyword_ranked = sorted(
                    keyword.items(), key=lambda item: (-item[1]["raw"], item[0])
                )
                vector_rank = {cid: i + 1 for i, (cid, _) in enumerate(vector_ranked)}
                keyword_rank = {cid: i + 1 for i, (cid, _) in enumerate(keyword_ranked)}
                candidates = set(vector_scores) | set(keyword)
                rrf: dict[str, float] = {}
                for cid in candidates:
                    value = 0.0
                    if cid in vector_rank:
                        value += 0.6 / (RRF_K + vector_rank[cid])
                    if cid in keyword_rank:
                        value += 0.4 / (RRF_K + keyword_rank[cid])
                    rrf[cid] = value
                max_rrf = max(rrf.values(), default=0.0)
                for cid in candidates:
                    v = max(vector_scores.get(cid, 0.0), 0.0)
                    kw = keyword.get(cid)
                    k_norm = kw["normalized"] if kw else 0.0
                    k_score = kw["score"] if kw else 0.0
                    weighted = 0.6 * v + 0.4 * k_norm
                    rrf_norm = (rrf[cid] / max_rrf) if max_rrf > 0 else 0.0
                    final = 0.75 * weighted + 0.25 * rrf_norm
                    combined[cid] = {
                        "score": min(final, 1.0),
                        "vector": v,
                        "keyword": k_score,
                    }

            # Expansion-only recall: add candidates missing from the original
            # recall at a strictly discounted weight (original terms keep
            # their exact scores and ordering; expansion never overwrites).
            for chunk_id, kw in keyword_exp.items():
                if chunk_id in combined:
                    continue
                exp_score = EXPANSION_RECALL_WEIGHT * kw["score"]
                combined[chunk_id] = {
                    "score": exp_score,
                    "vector": vector_scores.get(chunk_id),
                    "keyword": exp_score,
                }

            # P2.6 multi-query recall: decomposed sub-queries add missing
            # candidates at a discounted weight; original recall never changes.
            sub_queries_used: list[dict] = []
            if use_multi_query:
                sub_queries = analysis.get("subQueries") or qu.decompose_query(
                    query, analysis=analysis
                )
                sub_queries_used = [dict(sub) for sub in sub_queries if isinstance(sub, dict)]
                if search_mode in ("hybrid", "keyword"):
                    for sub in sub_queries_used:
                        sub_query = sub.get("query")
                        if (
                            not isinstance(sub_query, str)
                            or not sub_query.strip()
                            or sub_query.strip() == query
                        ):
                            continue
                        sub_kw = _bm25_keyword_scores(texts, sub_query)
                        for chunk_id, kw in sub_kw.items():
                            if chunk_id in combined:
                                continue
                            sub_score = 0.5 * kw["score"]
                            combined[chunk_id] = {
                                "score": sub_score,
                                "vector": vector_scores.get(chunk_id),
                                "keyword": sub_score,
                            }

            # P2.6 document-type recall: when a query explicitly asks for a
            # specific document type (e.g. catalog / advertisement / review),
            # ensure matching documents enter the candidate pool even across
            # languages where lexical/vector overlap is low.
            if "document_type" in (analysis.get("intents") or []):
                requested_types = qu.requested_document_types(query)
                if requested_types:
                    for cid, crow in chunk_by_id.items():
                        c_doc_id = crow.get("document_id") or ""
                        c_page = int(crow.get("page_number") or 0)
                        c_ann = meta_cache.annotate(c_doc_id, c_page)
                        c_info = qu.classify_document_type(
                            crow.get("text_content") or "",
                            filename=c_ann.get("filename") or "",
                        )
                        if c_info.get("docType") in requested_types:
                            existing = combined.get(cid)
                            boost = 0.60 + 0.35 * float(c_info.get("confidence") or 0.0)
                            if existing is None or existing["score"] < boost:
                                combined[cid] = {
                                    "score": boost,
                                    "vector": (existing or {}).get("vector", vector_scores.get(cid)),
                                    "keyword": max((existing or {}).get("keyword") or 0.0, boost),
                                }

            ordered = sorted(
                combined.items(), key=lambda item: (-item[1]["score"], item[0])
            )[:recall_k]
            results: list[dict] = []
            sections_matched: list[str] = []
            for chunk_id, scores in ordered:
                row = chunk_by_id.get(chunk_id)
                if row is None:
                    continue
                page_number = int(row.get("page_number") or 0)
                annotation = meta_cache.annotate(row.get("document_id") or "", page_number)
                text_content = row.get("text_content") or ""
                item = {
                    "chunkId": chunk_id,
                    "documentId": row.get("document_id") or "",
                    "reportId": annotation["reportId"],
                    "reportIds": annotation["reportIds"],
                    "title": annotation["title"],
                    "filename": annotation["filename"],
                    "pageNumber": page_number,
                    "charStart": int(row.get("char_start") or 0),
                    "charEnd": int(row.get("char_end") or 0),
                    "textContent": text_content,
                    "score": round(float(scores["score"]), 6),
                    "scoreBreakdown": {
                        "vector": (
                            round(float(scores["vector"]), 6)
                            if scores["vector"] is not None else None
                        ),
                        "keyword": round(float(scores["keyword"]), 6),
                    },
                    "openUrl": annotation["openUrl"],
                }
                if p25_enabled:
                    item["expandedTermHits"] = qu.find_term_hits(text_content, expanded_terms)
                    item["conceptCoverage"] = round(
                        qu.concept_coverage(text_content, core_concepts), 6
                    )
                    item["isHeaderFooter"] = bool(row.get("is_header_footer")) or (
                        is_header_footer_text(text_content)
                    )
                if p26_enabled:
                    chunk_sections = qu.detect_sections(text_content)
                    item["sections"] = chunk_sections
                    for section in chunk_sections:
                        if section not in sections_matched:
                            sections_matched.append(section)
                results.append(item)

        if actual == "vector+keyword" and not vector_available:
            actual = "keyword"
        retrieval_ms = (time.perf_counter() - retrieval_start) * 1000.0

        reranker_requested = effective_reranker
        reranker_actual = "none"
        rerank_fallback_reason: str | None = None
        reranking_ms = 0.0
        if p25_enabled:
            reranker = self._get_reranker(effective_reranker)
            rerank_start = time.perf_counter()
            results, rerank_meta = reranker.rerank(
                query, results, analysis=analysis, top_k=top_k,
                document_aware=document_aware,
            )
            reranking_ms = (time.perf_counter() - rerank_start) * 1000.0
            reranker_actual = rerank_meta["rerankerModeActual"]
            rerank_fallback_reason = rerank_meta["fallbackReason"]

        # P2.6 dynamic evidence: trim low-scoring tail chunks, but keep the
        # best chunk of every represented document (multi-evidence coverage).
        if dynamic_evidence and results:
            def _chunk_score(chunk: dict) -> float:
                return float(chunk.get("rerankScore") or chunk.get("score") or 0.0)

            top_score = max(_chunk_score(chunk) for chunk in results)
            threshold = 0.35 * top_score
            kept: list[dict] = []
            kept_docs: set[str] = set()
            for chunk in results:
                doc_id = chunk.get("documentId") or ""
                if _chunk_score(chunk) >= threshold or doc_id not in kept_docs:
                    kept.append(chunk)
                    kept_docs.add(doc_id)
            results = kept or results[:1]

        document_types: dict[str, dict] = {}
        if document_aware:
            doc_texts: dict[str, dict] = {}
            for chunk in results:
                doc_id = chunk.get("documentId") or ""
                entry = doc_texts.setdefault(
                    doc_id, {"filename": chunk.get("filename") or "", "parts": []}
                )
                if len("".join(entry["parts"])) < 4000:
                    entry["parts"].append(chunk.get("textContent") or "")
            for doc_id, entry in doc_texts.items():
                document_types[doc_id] = qu.classify_document_type(
                    "\n".join(entry["parts"])[:4000], filename=entry["filename"]
                )

        payload = {
            "projectId": project_id,
            "query": query,
            "searchModeRequested": search_mode,
            "searchModeActual": actual,
            "embeddingModel": model_name,
            "embeddingDim": int(embedding_dim or 0),
            "fallbackReason": fallback_reason,
            "chunks": results,
            "queryAnalysis": analysis,
            "rerankerModeRequested": reranker_requested,
            "rerankerModeActual": reranker_actual,
            "rerankFallbackReason": rerank_fallback_reason,
            "candidateCount": len(combined),
            "timingsMs": {
                "queryUnderstanding": round(qu_ms, 2),
                "retrieval": round(retrieval_ms, 2),
                "reranking": round(reranking_ms, 2),
                "total": round((time.perf_counter() - total_start) * 1000.0, 2),
            },
        }
        if document_aware:
            payload["documentTypes"] = document_types
        if use_multi_query:
            payload["subQueriesUsed"] = sub_queries_used
        if p26_enabled:
            payload["sectionsMatched"] = sections_matched
        return payload

    # -- indexing ---------------------------------------------------------
    def _chunk_hash(self, row: dict) -> str:
        existing = row.get("chunk_hash")
        if isinstance(existing, str) and existing:
            return existing
        text = row.get("text_content") or ""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _index_document_impl(
        self,
        project_id: str,
        document_id: str,
        *,
        force: bool,
        bump: bool,
    ) -> dict:
        require_id(project_id)
        require_id(document_id)
        model_name = embedder_model_name(self.embedder)

        with closing(self.connect()) as conn:
            _ensure_project_exists(conn, project_id)
            doc = _doc_row(conn, document_id)
            if doc is None:
                raise ApiError(404, "找不到该文档。", "DOCUMENT_NOT_FOUND")
            if doc.get("project_id") != project_id:
                raise ApiError(409, "该文档不属于当前项目。", "PROJECT_MISMATCH")
            status = doc.get("status") or ""
            if status in INVALID_DOCUMENT_STATUSES:
                code, message = INVALID_DOCUMENT_STATUSES[status]
                return self._index_result(
                    project_id, document_id, status="skipped", skipped=True,
                    chunks_indexed=0, chunks_total=0, vector_mode="keyword",
                    error_code=code, error=message, skip_reason=message,
                    model_name=model_name,
                )
            if doc.get("ocr_required") and status not in ("parsed", "indexed"):
                code, message = INVALID_DOCUMENT_STATUSES["needs_ocr"]
                return self._index_result(
                    project_id, document_id, status="skipped", skipped=True,
                    chunks_indexed=0, chunks_total=0, vector_mode="keyword",
                    error_code=code, error=message, skip_reason=message,
                    model_name=model_name,
                )
            chunks = _load_chunks(conn, project_id, document_id)
            if not chunks:
                message = "文档没有可索引的文本切片，已跳过。"
                return self._index_result(
                    project_id, document_id, status="skipped", skipped=True,
                    chunks_indexed=0, chunks_total=0, vector_mode="keyword",
                    error_code="NO_CHUNKS", error=message, skip_reason=message,
                    model_name=model_name,
                )
            existing_rows = {
                row["chunk_id"]: dict(row)
                for row in conn.execute(
                    "SELECT * FROM knowledge_chunk_vectors WHERE project_id=? AND document_id=?",
                    (project_id, document_id),
                ).fetchall()
            }
            state = conn.execute(
                "SELECT * FROM knowledge_index_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            existing_version = int(state["index_version"]) if state is not None else 0

        chunks_by_id = {row["chunk_id"]: row for row in chunks}
        current_ids = set(chunks_by_id)

        # Decide whether local embeddings are usable before planning work.
        probe_ok, probe_reason, probed_model = self._embedding_probe()
        target_model = probed_model or model_name
        # When no embedding model is usable, the durable index record is a
        # keyword-only marker (never a fabricated vector).
        state_model_for_skip = target_model if probe_ok else KEYWORD_STATE_MODEL

        fallback_reason: str | None = probe_reason if not probe_ok else None

        # Clean vectors / records for chunk ids that no longer exist in this document.
        stale_ids = [cid for cid in existing_rows if cid not in current_ids]

        pending_embed: list[dict] = []
        keyword_records: list[dict] = []
        unchanged = 0

        for chunk in chunks:
            chunk_id = chunk["chunk_id"]
            chunk_hash = self._chunk_hash(chunk)
            previous = existing_rows.get(chunk_id)
            previous_valid = False
            if previous is not None:
                same_hash = previous.get("chunk_hash") == chunk_hash
                blob = previous.get("vector_blob") or b""
                dim = int(previous.get("vector_dim") or 0)
                if same_hash and previous.get("model_name") == state_model_for_skip:
                    if state_model_for_skip == KEYWORD_STATE_MODEL:
                        previous_valid = dim == 0
                    else:
                        previous_valid = dim > 0 and len(blob) == dim * 4
            if previous_valid and not force:
                unchanged += 1
                continue
            if probe_ok:
                pending_embed.append({
                    **chunk,
                    "_hash": chunk_hash,
                })
            else:
                keyword_records.append({
                    **chunk,
                    "_hash": chunk_hash,
                })

        if not stale_ids and not pending_embed and not keyword_records:
            # Nothing to do: all chunks already indexed with the current state.
            return self._index_result(
                project_id, document_id, status="skipped", skipped=True,
                chunks_indexed=0, chunks_total=len(chunks), vector_mode=(
                    "vector" if any(
                        prev.get("vector_dim", 0) > 0 for prev in existing_rows.values()
                    ) else "keyword"
                ),
                fallback_reason=fallback_reason, index_version=existing_version,
                model_name=target_model, skip_reason="切片哈希与嵌入模型均未变更，跳过索引。",
            )

        vectors: list[list[float]] | None = None
        if pending_embed:
            vectors, embedded_model, fallback_reason = compute_embeddings(
                self.embedder, [chunk["text_content"] or "" for chunk in pending_embed]
            )
            if vectors is None or len(vectors) != len(pending_embed):
                fallback_reason = (
                    fallback_reason
                    or f"嵌入模型 {target_model} 不可用，已降级为离线关键词状态。"
                )
                # Do not fabricate vectors: store keyword-only state records instead.
                keyword_records.extend(pending_embed)
                pending_embed = []
                vectors = None
            else:
                target_model = embedded_model or target_model

        timestamp = _utc_now()
        changed = bool(stale_ids or pending_embed or keyword_records)
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                "SELECT * FROM knowledge_index_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            existing_version = int(state["index_version"]) if state is not None else 0
            if stale_ids:
                placeholders = ",".join("?" for _ in stale_ids)
                conn.execute(
                    f"""
                    DELETE FROM knowledge_chunk_vectors
                    WHERE project_id=? AND document_id=? AND chunk_id IN ({placeholders})
                    """,
                    (project_id, document_id, *stale_ids),
                )
            if vectors is not None:
                for chunk, vector in zip(pending_embed, vectors):
                    blob = pack_vector(vector)
                    conn.execute(
                        """
                        INSERT INTO knowledge_chunk_vectors
                        (chunk_id, project_id, document_id, model_name, vector_dim,
                         vector_blob, chunk_hash, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(chunk_id) DO UPDATE SET
                            project_id=excluded.project_id,
                            document_id=excluded.document_id,
                            model_name=excluded.model_name,
                            vector_dim=excluded.vector_dim,
                            vector_blob=excluded.vector_blob,
                            chunk_hash=excluded.chunk_hash,
                            updated_at=excluded.updated_at
                        """,
                        (
                            chunk["chunk_id"], project_id, document_id, target_model,
                            len(vector), blob, chunk["_hash"], timestamp,
                        ),
                    )
            for chunk in keyword_records:
                blob = b""
                conn.execute(
                    """
                    INSERT INTO knowledge_chunk_vectors
                    (chunk_id, project_id, document_id, model_name, vector_dim,
                     vector_blob, chunk_hash, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chunk_id) DO UPDATE SET
                        project_id=excluded.project_id,
                        document_id=excluded.document_id,
                        model_name=excluded.model_name,
                        vector_dim=excluded.vector_dim,
                        vector_blob=excluded.vector_blob,
                        chunk_hash=excluded.chunk_hash,
                        updated_at=excluded.updated_at
                    """,
                    (
                        chunk["chunk_id"], project_id, document_id,
                        KEYWORD_STATE_MODEL, 0, blob, chunk["_hash"], timestamp,
                    ),
                )
            state_info = self._sync_state(
                conn, project_id, model_name=model_name, bump=bool(bump and changed)
            )
            if changed and state_info["mode"] == "vector":
                vector_mode = "vector"
            elif pending_embed and vectors is not None:
                vector_mode = "vector"
            else:
                vector_mode = "keyword"

            # Determine whether any vector exists for this document.
            doc_vector_count = conn.execute(
                """
                SELECT COUNT(*) FROM knowledge_chunk_vectors
                WHERE project_id=? AND document_id=? AND vector_dim>0 AND model_name != ?
                """,
                (project_id, document_id, KEYWORD_STATE_MODEL),
            ).fetchone()[0]
            if doc_vector_count > 0:
                vector_mode = "vector"

        chunks_changed = len(pending_embed) + len(keyword_records)
        return self._index_result(
            project_id, document_id, status="completed", skipped=False,
            chunks_indexed=chunks_changed, chunks_total=len(chunks),
            chunks_skipped=unchanged, vector_mode=vector_mode,
            fallback_reason=fallback_reason if (vector_mode == "keyword") else fallback_reason,
            index_version=state_info["indexVersion"],
            model_name=target_model if vector_mode == "vector" else model_name,
        )

    def _index_result(
        self,
        project_id: str,
        document_id: str,
        *,
        status: str,
        skipped: bool,
        chunks_indexed: int,
        chunks_total: int,
        vector_mode: str,
        error_code: str | None = None,
        error: str | None = None,
        skip_reason: str | None = None,
        fallback_reason: str | None = None,
        index_version: int | None = None,
        model_name: str | None = None,
        chunks_skipped: int = 0,
    ) -> dict:
        if index_version is None:
            with closing(self.connect()) as conn:
                state = conn.execute(
                    "SELECT index_version, mode FROM knowledge_index_state WHERE project_id=?",
                    (project_id,),
                ).fetchone()
                index_version = int(state["index_version"]) if state is not None else 0
                if state is not None and state["mode"] in ("vector", "keyword"):
                    vector_mode = state["mode"]
        return {
            "projectId": project_id,
            "documentId": document_id,
            "status": status,
            "skipped": bool(skipped),
            "skipReason": skip_reason,
            "chunksIndexed": int(chunks_indexed),
            "chunksTotal": int(chunks_total),
            "chunksSkipped": int(chunks_skipped),
            "vectorMode": vector_mode,
            "embeddingModel": model_name or embedder_model_name(self.embedder),
            "fallbackReason": fallback_reason,
            "errorCode": error_code,
            "error": error,
            "indexVersion": int(index_version),
        }

    def index_document(
        self, project_id: str, document_id: str, *, force: bool = False
    ) -> dict:
        return self._index_document_impl(
            project_id, document_id, force=bool(force), bump=True
        )

    def remove_document_vectors(self, project_id: str, document_id: str) -> dict:
        require_id(project_id)
        require_id(document_id)
        model_name = embedder_model_name(self.embedder)
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_project_exists(conn, project_id)
            removed = conn.execute(
                "DELETE FROM knowledge_chunk_vectors WHERE project_id=? AND document_id=?",
                (project_id, document_id),
            ).rowcount
            state_info = self._bump_state_only(conn, project_id, model_name)
            vector_count = conn.execute(
                """
                SELECT COUNT(*) FROM knowledge_chunk_vectors
                WHERE project_id=? AND vector_dim>0 AND length(vector_blob)=vector_dim*4
                """,
                (project_id,),
            ).fetchone()[0]
        return {
            "projectId": project_id,
            "documentId": document_id,
            "removedVectors": int(removed or 0),
            "indexVersion": state_info["indexVersion"],
            "mode": state_info["mode"],
            "vectorCount": int(vector_count),
        }

    # -- jobs -------------------------------------------------------------
    def _documents_for_project(self, conn, project_id: str) -> list[dict]:
        if not _table_exists(conn, "documents"):
            return []
        rows = conn.execute(
            """
            SELECT * FROM documents WHERE project_id=?
            ORDER BY created_at, rowid
            """,
            (project_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _job_row(self, conn, job_id: str) -> dict | None:
        row = conn.execute(
            "SELECT * FROM knowledge_index_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def _job_response(self, conn, job: dict, *, include_items: bool = True) -> dict:
        result = {
            "jobId": job["job_id"],
            "projectId": job["project_id"],
            "mode": job["mode"],
            "action": job["action"],
            "status": job["status"],
            "totalDocs": int(job["total_docs"]),
            "processedDocs": int(job["processed_docs"]),
            "skippedDocs": int(job["skipped_docs"]),
            "failedDocs": int(job["failed_docs"]),
            "errorMessage": job.get("error_message"),
            "requestId": job.get("request_id"),
            "createdAt": job["created_at"],
            "updatedAt": job["updated_at"],
            "finishedAt": job.get("finished_at"),
        }
        if include_items:
            rows = conn.execute(
                """
                SELECT * FROM knowledge_index_job_items WHERE job_id=?
                ORDER BY rowid
                """,
                (job["job_id"],),
            ).fetchall()
            result["items"] = [
                {
                    "documentId": row["document_id"],
                    "status": row["status"],
                    "attempts": int(row["attempts"]),
                    "errorCode": row["error_code"],
                    "errorMessage": row["error_message"],
                    "updatedAt": row["updated_at"],
                }
                for row in rows
            ]
        return result

    def index_project(
        self,
        project_id: str,
        *,
        action: str = "incremental",
        execution_mode: str = "local",
        request_id: str | None = None,
    ) -> dict:
        require_id(project_id)
        if action not in INDEX_ACTIONS:
            raise ApiError(
                400, "action 仅支持 incremental 或 rebuild。", "INVALID_MODE"
            )
        if execution_mode not in EXECUTION_MODES:
            raise ApiError(
                400, "executionMode 仅支持 local 或 n8n。", "INVALID_MODE"
            )
        if request_id is not None and (
            not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id)
        ):
            raise ApiError(400, "requestId 格式无效。", "INVALID_REQUEST")

        if execution_mode == "n8n":
            return self.create_index_job(
                project_id, action=action, mode="n8n", request_id=request_id
            )

        model_name = embedder_model_name(self.embedder)
        job_id = uuid4().hex
        timestamp = _utc_now()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_project_exists(conn, project_id)
            documents = self._documents_for_project(conn, project_id)
            if action == "rebuild":
                conn.execute(
                    "DELETE FROM knowledge_chunk_vectors WHERE project_id=?",
                    (project_id,),
                )
            conn.execute(
                """
                INSERT INTO knowledge_index_jobs
                (job_id, project_id, mode, action, status, total_docs, processed_docs,
                 skipped_docs, failed_docs, error_message, request_id, created_at,
                 updated_at, finished_at)
                VALUES (?, ?, 'local', ?, 'running', ?, 0, 0, 0, NULL, ?, ?, ?, NULL)
                """,
                (
                    job_id, project_id, action, len(documents), request_id,
                    timestamp, timestamp,
                ),
            )
            for doc in documents:
                conn.execute(
                    """
                    INSERT INTO knowledge_index_job_items
                    (job_id, project_id, document_id, status, attempts, error_code,
                     error_message, updated_at)
                    VALUES (?, ?, ?, 'pending', 0, NULL, NULL, ?)
                    """,
                    (job_id, project_id, doc["document_id"], timestamp),
                )

        processed = skipped = failed = 0
        for doc in documents:
            document_id = doc["document_id"]
            status = doc.get("status") or ""
            item_status = "pending"
            error_code = None
            error_message = None
            skipped_flag = False
            if status in INVALID_DOCUMENT_STATUSES:
                error_code, error_message = INVALID_DOCUMENT_STATUSES[status]
                item_status = "skipped"
                skipped_flag = True
                skipped += 1
            elif doc.get("ocr_required") and status not in ("parsed", "indexed"):
                error_code, error_message = INVALID_DOCUMENT_STATUSES["needs_ocr"]
                item_status = "skipped"
                skipped_flag = True
                skipped += 1
            else:
                try:
                    result = self._index_document_impl(
                        project_id,
                        document_id,
                        force=(action == "rebuild"),
                        bump=False,
                    )
                    if result["status"] == "completed":
                        item_status = "completed"
                        processed += 1
                    else:
                        item_status = "skipped"
                        skipped += 1
                        error_code = result.get("errorCode")
                        error_message = result.get("skipReason") or result.get("error")
                except ApiError as exc:
                    item_status = "failed"
                    failed += 1
                    error_code = exc.code
                    error_message = str(exc)
                except Exception:  # noqa: BLE001
                    item_status = "failed"
                    failed += 1
                    error_code = "INTERNAL_ERROR"
                    error_message = "索引文档时发生内部错误。"
            with closing(self.connect()) as conn, conn:
                conn.execute(
                    """
                    UPDATE knowledge_index_job_items
                    SET status=?, attempts=attempts+1, error_code=?, error_message=?,
                        updated_at=?
                    WHERE job_id=? AND document_id=?
                    """,
                    (
                        item_status, error_code, error_message, _utc_now(), job_id,
                        document_id,
                    ),
                )
                conn.execute(
                    """
                    UPDATE knowledge_index_jobs
                    SET processed_docs=?, skipped_docs=?, failed_docs=?, updated_at=?
                    WHERE job_id=?
                    """,
                    (processed, skipped, failed, _utc_now(), job_id),
                )

        if failed == 0:
            final_status = "completed"
        elif processed + skipped > 0:
            final_status = "partial"
        else:
            final_status = "failed"
        finished_at = _utc_now()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE knowledge_index_jobs
                SET status=?, processed_docs=?, skipped_docs=?, failed_docs=?,
                    error_message=?, updated_at=?, finished_at=?
                WHERE job_id=?
                """,
                (
                    final_status, processed, skipped, failed,
                    (f"{failed} 篇文档索引失败。" if failed else None),
                    finished_at, finished_at, job_id,
                ),
            )
            state_info = self._sync_state(
                conn, project_id, model_name=model_name, bump=True
            )
            job = self._job_row(conn, job_id)
            response = self._job_response(conn, job, include_items=True)
        response["executionPath"] = "python_local"
        response["indexVersion"] = state_info["indexVersion"]
        return response

    def create_index_job(
        self,
        project_id: str,
        *,
        action: str = "incremental",
        mode: str = "n8n",
        request_id: str | None = None,
    ) -> dict:
        require_id(project_id)
        if action not in INDEX_ACTIONS:
            raise ApiError(
                400, "action 仅支持 incremental 或 rebuild。", "INVALID_MODE"
            )
        if mode not in EXECUTION_MODES:
            raise ApiError(400, "mode 仅支持 local 或 n8n。", "INVALID_MODE")
        if request_id is not None and (
            not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id)
        ):
            raise ApiError(400, "requestId 格式无效。", "INVALID_REQUEST")
        job_id = uuid4().hex
        timestamp = _utc_now()
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_project_exists(conn, project_id)
            if request_id is not None:
                existing = conn.execute(
                    """
                    SELECT * FROM knowledge_index_jobs
                    WHERE project_id=? AND request_id=? AND mode=? AND action=?
                    ORDER BY rowid DESC LIMIT 1
                    """,
                    (project_id, request_id, mode, action),
                ).fetchone()
                if existing is not None:
                    job = dict(existing)
                    doc_ids = [
                        row["document_id"]
                        for row in conn.execute(
                            """
                            SELECT document_id FROM knowledge_index_job_items
                            WHERE job_id=? ORDER BY rowid
                            """,
                            (job["job_id"],),
                        ).fetchall()
                    ]
                    response = self._job_response(conn, job, include_items=False)
                    response["documentIds"] = doc_ids
                    response["reused"] = True
                    return response
            documents = self._documents_for_project(conn, project_id)
            conn.execute(
                """
                INSERT INTO knowledge_index_jobs
                (job_id, project_id, mode, action, status, total_docs, processed_docs,
                 skipped_docs, failed_docs, error_message, request_id, created_at,
                 updated_at, finished_at)
                VALUES (?, ?, ?, ?, 'queued', ?, 0, 0, 0, NULL, ?, ?, ?, NULL)
                """,
                (
                    job_id, project_id, mode, action, len(documents), request_id,
                    timestamp, timestamp,
                ),
            )
            doc_ids: list[str] = []
            for doc in documents:
                document_id = doc["document_id"]
                doc_ids.append(document_id)
                conn.execute(
                    """
                    INSERT INTO knowledge_index_job_items
                    (job_id, project_id, document_id, status, attempts, error_code,
                     error_message, updated_at)
                    VALUES (?, ?, ?, 'pending', 0, NULL, NULL, ?)
                    """,
                    (job_id, project_id, document_id, timestamp),
                )
            job = self._job_row(conn, job_id)
            response = self._job_response(conn, job, include_items=False)
            response["documentIds"] = doc_ids
            response["reused"] = False
        return response

    def get_job(self, job_id: str, project_id: str | None = None) -> dict:
        require_id(job_id)
        if project_id is not None:
            require_id(project_id)
        with closing(self.connect()) as conn:
            job = self._job_row(conn, job_id)
            if job is None:
                raise ApiError(404, "找不到该索引任务。", "JOB_NOT_FOUND")
            if project_id is not None and job["project_id"] != project_id:
                raise ApiError(409, "该索引任务不属于当前项目。", "PROJECT_MISMATCH")
            return self._job_response(conn, job, include_items=True)

    def _refresh_job_summary(self, conn, job_id: str) -> dict:
        job = self._job_row(conn, job_id)
        counts = {"pending": 0, "completed": 0, "skipped": 0, "failed": 0}
        for row in conn.execute(
            "SELECT status, COUNT(*) AS c FROM knowledge_index_job_items WHERE job_id=? GROUP BY status",
            (job_id,),
        ).fetchall():
            counts[row["status"]] = int(row["c"])
        processed = counts["completed"]
        skipped = counts["skipped"]
        failed = counts["failed"]
        pending = counts["pending"]
        timestamp = _utc_now()
        if pending > 0:
            status = "running" if job["status"] in ("queued", "running") else job["status"]
            finished_at = None
        else:
            if failed == 0:
                status = "completed"
            elif processed + skipped > 0:
                status = "partial"
            else:
                status = "failed"
            finished_at = job.get("finished_at") or timestamp
        conn.execute(
            """
            UPDATE knowledge_index_jobs
            SET status=?, total_docs=?, processed_docs=?, skipped_docs=?, failed_docs=?,
                error_message=?, updated_at=?, finished_at=?
            WHERE job_id=?
            """,
            (
                status,
                processed + skipped + failed,
                processed,
                skipped,
                failed,
                (f"{failed} 篇文档索引失败。" if failed else None),
                timestamp,
                finished_at,
                job_id,
            ),
        )
        return self._job_row(conn, job_id)

    def process_job_item(self, job_id: str, document_id: str) -> dict:
        require_id(job_id)
        require_id(document_id)
        model_name = embedder_model_name(self.embedder)
        with closing(self.connect()) as conn:
            job = self._job_row(conn, job_id)
            if job is None:
                raise ApiError(404, "找不到该索引任务。", "JOB_NOT_FOUND")
            item_row = conn.execute(
                """
                SELECT * FROM knowledge_index_job_items
                WHERE job_id=? AND document_id=?
                """,
                (job_id, document_id),
            ).fetchone()
            if item_row is None:
                raise ApiError(404, "找不到该索引任务条目。", "JOB_ITEM_NOT_FOUND")
            item = dict(item_row)
            project_id = job["project_id"]
            action = job["action"]
            state = conn.execute(
                "SELECT mode, index_version FROM knowledge_index_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            current_mode = state["mode"] if state is not None else "keyword"
            current_version = int(state["index_version"]) if state is not None else 0

        # Strictly idempotent for already-terminal items.
        if item["status"] in ("completed", "skipped"):
            return {
                "documentId": document_id,
                "status": item["status"],
                "skipped": True,
                "chunksIndexed": 0,
                "vectorMode": current_mode,
                "errorCode": item.get("error_code"),
                "error": item.get("error_message"),
            }

        item_status = "pending"
        error_code = None
        error_message = None
        chunks_indexed = 0
        vector_mode = current_mode
        skipped = False
        try:
            result = self._index_document_impl(
                project_id,
                document_id,
                force=(action == "rebuild"),
                bump=True,
            )
            chunks_indexed = int(result.get("chunksIndexed") or 0)
            vector_mode = result.get("vectorMode") or current_mode
            if result["status"] == "completed":
                item_status = "completed"
            else:
                item_status = "skipped"
                skipped = True
                error_code = result.get("errorCode")
                if error_code:
                    error_message = result.get("skipReason") or result.get("error")
                else:
                    error_message = None
        except ApiError as exc:
            item_status = "failed"
            error_code = exc.code
            error_message = str(exc)
        except Exception:  # noqa: BLE001
            item_status = "failed"
            error_code = "INTERNAL_ERROR"
            error_message = "索引文档时发生内部错误。"

        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE knowledge_index_job_items
                SET status=?, attempts=attempts+1, error_code=?, error_message=?,
                    updated_at=?
                WHERE job_id=? AND document_id=?
                """,
                (
                    item_status, error_code, error_message, _utc_now(), job_id,
                    document_id,
                ),
            )
            self._refresh_job_summary(conn, job_id)
        if item_status == "failed":
            error = error_message or "索引文档失败。"
        else:
            error = error_message
        return {
            "documentId": document_id,
            "status": item_status,
            "skipped": bool(skipped),
            "chunksIndexed": chunks_indexed,
            "vectorMode": vector_mode,
            "errorCode": error_code,
            "error": error,
        }

    def get_status(self, project_id: str) -> dict:
        require_id(project_id)
        embed_ok, _, probed_model = self._embedding_probe()
        configured_model = probed_model or embedder_model_name(self.embedder)
        with closing(self.connect()) as conn:
            _ensure_project_exists(conn, project_id)
            state = conn.execute(
                "SELECT * FROM knowledge_index_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            doc_count = 0
            needs_ocr_count = 0
            if _table_exists(conn, "documents"):
                doc_count = conn.execute(
                    "SELECT COUNT(*) FROM documents WHERE project_id=?",
                    (project_id,),
                ).fetchone()[0]
                needs_ocr_count = conn.execute(
                    """
                    SELECT COUNT(*) FROM documents
                    WHERE project_id=? AND (status='needs_ocr' OR ocr_required=1)
                    """,
                    (project_id,),
                ).fetchone()[0]
            chunk_count = 0
            if _table_exists(conn, "document_chunks"):
                chunk_count = conn.execute(
                    "SELECT COUNT(*) FROM document_chunks WHERE project_id=?",
                    (project_id,),
                ).fetchone()[0]
            indexed_doc_count = conn.execute(
                "SELECT COUNT(DISTINCT document_id) FROM knowledge_chunk_vectors WHERE project_id=?",
                (project_id,),
            ).fetchone()[0]
            vector_count = conn.execute(
                """
                SELECT COUNT(*) FROM knowledge_chunk_vectors
                WHERE project_id=? AND vector_dim>0 AND length(vector_blob)=vector_dim*4
                """,
                (project_id,),
            ).fetchone()[0]
            last_job_row = conn.execute(
                """
                SELECT * FROM knowledge_index_jobs WHERE project_id=?
                ORDER BY created_at DESC, rowid DESC LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            last_job = None
            if last_job_row is not None:
                job = dict(last_job_row)
                last_job = {
                    "jobId": job["job_id"],
                    "mode": job["mode"],
                    "action": job["action"],
                    "status": job["status"],
                    "totalDocs": int(job["total_docs"]),
                    "processedDocs": int(job["processed_docs"]),
                    "skippedDocs": int(job["skipped_docs"]),
                    "failedDocs": int(job["failed_docs"]),
                    "errorMessage": job.get("error_message"),
                    "requestId": job.get("request_id"),
                    "createdAt": job["created_at"],
                    "updatedAt": job["updated_at"],
                    "finishedAt": job.get("finished_at"),
                }
        if state is not None:
            index_version = int(state["index_version"])
            embedding_model = state["embedding_model"] or configured_model
            embedding_dim = int(state["embedding_dim"] or 0)
            indexed_at = state["indexed_at"]
        else:
            index_version = 0
            embedding_model = configured_model
            embedding_dim = 0
            indexed_at = None
        mode = "vector" if int(vector_count) > 0 else "keyword"
        reranker_probe = probe_cross_encoder(cache_dir=self._model_cache_dir)
        ocr_engine_available = bool(
            shutil.which("tesseract") or shutil.which("ocrmypdf")
        )
        return {
            "indexVersion": index_version,
            "mode": mode,
            "embeddingModel": embedding_model,
            "embeddingDim": embedding_dim,
            "embeddingAvailable": bool(embed_ok),
            "docCount": int(doc_count),
            "indexedDocCount": int(indexed_doc_count),
            "needsOcrCount": int(needs_ocr_count),
            "chunkCount": int(chunk_count),
            "vectorCount": int(vector_count),
            "lastJob": last_job,
            "indexedAt": indexed_at,
            "rerankerAvailable": bool(reranker_probe["available"]),
            "rerankerModel": reranker_probe["model"],
            "ocrEngineAvailable": ocr_engine_available,
        }


# ---------------------------------------------------------------------------
# Module-level convenience API (default service bound to projects.sqlite3)
# ---------------------------------------------------------------------------

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_SERVICE: RetrievalService | None = None
_DEFAULT_DB_PATH: Path | None = None


def default_db_path() -> Path:
    env_path = os.getenv("RESEARCHFLOW_DB_PATH")
    if env_path:
        return Path(env_path)
    data_dir = os.getenv("RESEARCHFLOW_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "projects.sqlite3"
    return Path(__file__).resolve().parents[1] / ".data" / "projects.sqlite3"


def configure(
    db_path=None,
    *,
    embedder=None,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    model_cache_dir=None,
    allow_model_download: bool = False,
) -> RetrievalService:
    """(Re)bind the module-level service used by the convenience functions."""
    global _DEFAULT_SERVICE, _DEFAULT_DB_PATH
    path = Path(db_path) if db_path is not None else default_db_path()
    service = RetrievalService(
        path,
        embedder=embedder,
        model_name=model_name,
        model_cache_dir=model_cache_dir,
        allow_model_download=allow_model_download,
    )
    with _DEFAULT_LOCK:
        _DEFAULT_SERVICE = service
        _DEFAULT_DB_PATH = path
    return service


def get_service(
    db_path=None,
    *,
    embedder=None,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    model_cache_dir=None,
    allow_model_download: bool = False,
) -> RetrievalService:
    global _DEFAULT_SERVICE, _DEFAULT_DB_PATH
    path = Path(db_path) if db_path is not None else default_db_path()
    with _DEFAULT_LOCK:
        if (
            _DEFAULT_SERVICE is None
            or _DEFAULT_DB_PATH != path
            or (embedder is not None and _DEFAULT_SERVICE.embedder is not embedder)
            or _DEFAULT_SERVICE.model_name != model_name
        ):
            _DEFAULT_SERVICE = RetrievalService(
                path,
                embedder=embedder,
                model_name=model_name,
                model_cache_dir=model_cache_dir,
                allow_model_download=allow_model_download,
            )
            _DEFAULT_DB_PATH = path
        return _DEFAULT_SERVICE


def search(
    project_id: str,
    query: str,
    *,
    top_k: int = 5,
    search_mode: str = "hybrid",
    document_ids=None,
    use_expansion=None,
    reranker_mode=None,
    candidate_k: int = 20,
    query_analysis=None,
    use_multi_query: bool = False,
    document_aware: bool = False,
    section_filter=None,
    method_filter=None,
    experiment_type_filter=None,
    dynamic_evidence: bool = False,
    service: RetrievalService | None = None,
    db_path=None,
    embedder=None,
) -> dict:
    svc = service or get_service(db_path=db_path, embedder=embedder)
    return svc.search(
        project_id, query, top_k=top_k, search_mode=search_mode,
        document_ids=document_ids, use_expansion=use_expansion,
        reranker_mode=reranker_mode, candidate_k=candidate_k,
        query_analysis=query_analysis,
        use_multi_query=use_multi_query, document_aware=document_aware,
        section_filter=section_filter, method_filter=method_filter,
        experiment_type_filter=experiment_type_filter,
        dynamic_evidence=dynamic_evidence,
    )


def index_document(
    project_id: str,
    document_id: str,
    *,
    force: bool = False,
    service: RetrievalService | None = None,
    db_path=None,
    embedder=None,
) -> dict:
    svc = service or get_service(db_path=db_path, embedder=embedder)
    return svc.index_document(project_id, document_id, force=force)


def index_project(
    project_id: str,
    *,
    action: str = "incremental",
    execution_mode: str = "local",
    request_id: str | None = None,
    service: RetrievalService | None = None,
    db_path=None,
    embedder=None,
) -> dict:
    svc = service or get_service(db_path=db_path, embedder=embedder)
    return svc.index_project(
        project_id, action=action, execution_mode=execution_mode, request_id=request_id
    )


def create_index_job(
    project_id: str,
    *,
    action: str = "incremental",
    mode: str = "n8n",
    request_id: str | None = None,
    service: RetrievalService | None = None,
    db_path=None,
    embedder=None,
) -> dict:
    svc = service or get_service(db_path=db_path, embedder=embedder)
    return svc.create_index_job(
        project_id, action=action, mode=mode, request_id=request_id
    )


def get_job(
    job_id: str,
    project_id: str | None = None,
    *,
    service: RetrievalService | None = None,
    db_path=None,
) -> dict:
    svc = service or get_service(db_path=db_path)
    return svc.get_job(job_id, project_id)


def process_job_item(
    job_id: str,
    document_id: str,
    *,
    service: RetrievalService | None = None,
    db_path=None,
    embedder=None,
) -> dict:
    svc = service or get_service(db_path=db_path, embedder=embedder)
    return svc.process_job_item(job_id, document_id)


def get_status(
    project_id: str,
    *,
    service: RetrievalService | None = None,
    db_path=None,
) -> dict:
    svc = service or get_service(db_path=db_path)
    return svc.get_status(project_id)


def remove_document_vectors(
    project_id: str,
    document_id: str,
    *,
    service: RetrievalService | None = None,
    db_path=None,
    embedder=None,
) -> dict:
    svc = service or get_service(db_path=db_path, embedder=embedder)
    return svc.remove_document_vectors(project_id, document_id)
