"""Pluggable reranking for ResearchFlow P2.5 (contract §2.3).

Modes:
- "none":         keep incoming score order, truncate to top_k, add evidenceId.
- "heuristic":    zero-dependency feature fusion (vector semantics + original /
                  expanded keyword coverage + abbreviation & numeric bonuses +
                  title/filename bonus + header/footer penalty + cross-language
                  balancing). Never deletes evidence text.
- "cross_encoder": optional local ONNX cross-encoder via
                  fastembed.rerank.cross_encoder.TextCrossEncoder
                  (default BAAI/bge-reranker-v2-m3-int8). Lazy, thread-safe,
                  only loads when a local cache exists or an encoder is
                  injected. On any unavailability it reports fallbackReason
                  and degrades to "heuristic" — never fabricates scores.

All modes deduplicate near-identical evidence (same documentId + pageNumber +
highly overlapping textContent, keeping the highest score) and attach
evidenceId ("E01", "E02", ...).

P2.6 additions (default-off, backward compatible):
- target metric / entity presence bonus and document-type / preferred-section
  signals in the heuristic (driven by analyze_query fields);
- rerank(..., document_aware=True) enables a per-document diversity quota and
  mild downweighting of catalog/advertisement pages for ordinary queries.
"""

from __future__ import annotations

import importlib.util
import math
import os
import re
import threading
import time
from pathlib import Path

from . import query_understanding as qu

DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-v2-m3-int8"
RERANKER_MODES = ("none", "heuristic", "cross_encoder")

DEFAULT_MODEL_CACHE_DIR = (
    Path(__file__).resolve().parents[2] / ".venv-p2" / "models"
)

# Expansion-only recall is discounted upstream; keep its keyword weight lower
# than the original query so expansion never pollutes original-term ranking.
_EXPANSION_KEYWORD_WEIGHT = 0.3

_HEADER_PATTERNS = (
    re.compile(r"SYNTHETIC\s+TEST\s+FIXTURE", re.IGNORECASE),
    re.compile(r"第\s*\d+\s*页\s*/\s*\d+"),
    re.compile(r"\bpage\s+\d+\s*(?:/|of)\s*\d+\b", re.IGNORECASE),
    re.compile(r"·\s*第\s*\d+\s*页"),
    re.compile(r"报告\s*R\d{4}"),
)
_HEADER_MAX_LEN = 120


def is_header_footer_text(text: str) -> bool:
    """Detect pure header/footer lines (short chunks carrying page markers).

    Long body chunks that merely contain a header line are NOT flagged.
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if len(stripped) > _HEADER_MAX_LEN:
        return False
    return any(pattern.search(stripped) for pattern in _HEADER_PATTERNS)


def _candidate_is_header(candidate: dict) -> bool:
    flag = candidate.get("isHeaderFooter")
    if isinstance(flag, bool):
        return flag
    return is_header_footer_text(candidate.get("textContent") or "")


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _token_set(text: str) -> set[str]:
    from .retrieval import tokenize  # lazy import avoids circular dependency

    return set(tokenize(text or ""))


def _query_core(query: str) -> list[str]:
    from .retrieval import query_core_tokens

    return query_core_tokens(query or "")


def _near_duplicate(a: dict, b: dict) -> bool:
    if a.get("documentId") != b.get("documentId"):
        return False
    if a.get("pageNumber") != b.get("pageNumber"):
        return False
    ta = _normalize_text(a.get("textContent") or "")
    tb = _normalize_text(b.get("textContent") or "")
    if not ta or not tb:
        return ta == tb
    if ta in tb or tb in ta:
        return True
    sa, sb = _token_set(ta), _token_set(tb)
    if not sa or not sb:
        return False
    jaccard = len(sa & sb) / len(sa | sb)
    return jaccard >= 0.85


def _deduplicate(ordered: list[dict]) -> list[dict]:
    kept: list[dict] = []
    for candidate in ordered:
        if any(_near_duplicate(candidate, existing) for existing in kept):
            continue
        kept.append(candidate)
    return kept


def _doc_quota(ordered: list[dict], top_k: int) -> list[dict]:
    """P2.6 document-aware diversity: cap per-document slots, overflow refills.

    Never drops candidates outright — overflow backfills empty slots so a
    single-document project still returns up to top_k chunks.
    """
    cap = max(2, (top_k + 1) // 2)
    primary: list[dict] = []
    overflow: list[dict] = []
    counts: dict[str, int] = {}
    for candidate in ordered:
        doc = str(candidate.get("documentId") or "")
        if counts.get(doc, 0) < cap:
            counts[doc] = counts.get(doc, 0) + 1
            primary.append(candidate)
        else:
            overflow.append(candidate)
    result = primary[:top_k]
    if len(result) < top_k:
        result.extend(overflow[: top_k - len(result)])
    return result


def _target_forms_map() -> dict[str, list[str]]:
    forms_map: dict[str, list[str]] = {}
    for entries in qu.load_terms_config().get("domains", {}).values():
        for entry in entries:
            bucket = forms_map.setdefault(entry["canonical"], [])
            for field in ("zh", "en", "abbr"):
                bucket.extend(entry.get(field, []))
    return forms_map


def _resolve_cache_dir(cache_dir=None) -> Path:
    if cache_dir:
        return Path(cache_dir)
    env = os.getenv("RESEARCHFLOW_MODEL_CACHE_DIR")
    if env:
        return Path(env)
    return DEFAULT_MODEL_CACHE_DIR


def _cache_has_model(cache_dir: Path, model_name: str) -> bool:
    slug = model_name.split("/")[-1].lower()
    base_slug = re.sub(r"-(int8|fp16|onnx|q\d*)$", "", slug)
    needles = tuple(n for n in dict.fromkeys((slug, base_slug)) if n)
    try:
        if not cache_dir.is_dir():
            return False
        for path in cache_dir.rglob("*"):
            if path.is_file():
                low = str(path).lower()
                if any(n in low for n in needles):
                    return True
    except OSError:
        return False
    return False


def _cross_encoder_precheck(cache_dir: Path, model_name: str) -> str | None:
    """Cheap availability check; never loads model weights."""
    if importlib.util.find_spec("fastembed") is None:
        return "未安装 fastembed 本地依赖，cross_encoder 重排序不可用，已降级为 heuristic。"
    try:
        if importlib.util.find_spec("fastembed.rerank.cross_encoder") is None:
            return (
                "当前 fastembed 版本不支持 TextCrossEncoder，已降级为 heuristic 重排序。"
            )
    except (ImportError, ModuleNotFoundError, ValueError):
        return "当前 fastembed 版本不支持 TextCrossEncoder，已降级为 heuristic 重排序。"
    if not _cache_has_model(cache_dir, model_name):
        return (
            f"本地模型缓存未找到 {model_name}，且不自动下载，已降级为 heuristic 重排序。"
        )
    return None


def probe_cross_encoder(cache_dir=None, model_name: str = DEFAULT_RERANKER_MODEL) -> dict:
    """Status-endpoint probe: availability without loading any weights."""
    model_name = model_name or DEFAULT_RERANKER_MODEL
    resolved = _resolve_cache_dir(cache_dir)
    reason = _cross_encoder_precheck(resolved, model_name)
    return {
        "available": reason is None,
        "reason": reason,
        "model": model_name,
    }


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-value))
    exp = math.exp(value)
    return exp / (1.0 + exp)


class Reranker:
    """Unified rerank interface (contract §2.3).

    candidates are retrieval chunk dicts carrying at least textContent, score
    and scoreBreakdown {vector, keyword}; title / filename / pageNumber /
    documentId / isHeaderFooter are used when present.
    """

    def __init__(
        self,
        mode: str = "heuristic",
        model_name: str = DEFAULT_RERANKER_MODEL,
        cache_dir=None,
        cross_encoder=None,
    ):
        if mode not in RERANKER_MODES:
            raise ValueError(f"reranker mode 仅支持 {RERANKER_MODES}。")
        self.mode = mode
        self.model_name = model_name or DEFAULT_RERANKER_MODEL
        self.cache_dir = _resolve_cache_dir(cache_dir)
        self._cross_encoder = cross_encoder
        self._ce_lock = threading.Lock()
        self._ce_attempted = False
        self._ce_reason: str | None = None

    # -- cross-encoder lifecycle -------------------------------------------
    def _ensure_cross_encoder(self):
        """Return (encoder, reason). Thread-safe lazy load; never downloads."""
        with self._ce_lock:
            if self._cross_encoder is not None:
                return self._cross_encoder, None
            if self._ce_attempted:
                return None, self._ce_reason
            self._ce_attempted = True
            reason = _cross_encoder_precheck(self.cache_dir, self.model_name)
            if reason:
                self._ce_reason = reason
                return None, reason
            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder

                self._cross_encoder = TextCrossEncoder(
                    model_name=self.model_name,
                    cache_dir=str(self.cache_dir),
                )
            except Exception as exc:  # noqa: BLE001 - degrade explicitly
                self._ce_reason = (
                    f"本地 cross-encoder 加载失败（{type(exc).__name__}），"
                    "已降级为 heuristic 重排序。"
                )
                self._cross_encoder = None
                return None, self._ce_reason
            return self._cross_encoder, None

    def _cross_encoder_scores(self, encoder, query: str, texts: list[str]) -> list[float]:
        with self._ce_lock:
            rerank = getattr(encoder, "rerank", None)
            if callable(rerank):
                raw = list(rerank(query, list(texts)))
            elif callable(encoder):
                raw = list(encoder(query, list(texts)))
            else:
                raise TypeError("cross_encoder 缺少可用的 rerank 方法")
        if len(raw) != len(texts):
            raise ValueError("cross-encoder 返回数量与输入不一致")
        scores = [float(value) for value in raw]
        if any(not math.isfinite(value) for value in scores):
            raise ValueError("cross-encoder 输出包含非有限值")
        return scores

    # -- heuristic features -------------------------------------------------
    def _heuristic_score(
        self, query: str, candidate: dict, analysis: dict, document_aware: bool = False
    ) -> dict:
        breakdown = candidate.get("scoreBreakdown") or {}
        vector = breakdown.get("vector")
        base = float(candidate.get("score") or 0.0)
        text = candidate.get("textContent") or ""

        core = _query_core(query)
        chunk_tokens = _token_set(text)
        if core:
            literal = sum(
                1 for token in core
                if token in chunk_tokens or (len(token) == 1 and token in text)
            ) / len(core)
        else:
            literal = 1.0

        expanded_terms = analysis.get("expandedTerms") or []
        exp_hits = qu.find_term_hits(text, expanded_terms)
        exp_cov = (len(exp_hits) / len(expanded_terms)) if expanded_terms else 0.0
        concepts = analysis.get("coreConcepts") or []
        concept_cov = qu.concept_coverage(text, concepts) if concepts else 0.0

        query_lang = analysis.get("language") or qu.text_language(query)
        chunk_lang = qu.text_language(text)
        cross_language = (
            query_lang in ("zh", "en")
            and chunk_lang in ("zh", "en")
            and query_lang != chunk_lang
        )

        if cross_language:
            # Do not over-penalise untranslated literal mismatch: concept
            # dictionary forms bridge the two languages.
            keyword_eff = min(
                1.0, max(literal, concept_cov) + 0.2 * exp_cov
            )
        else:
            keyword_eff = min(
                1.0, literal + _EXPANSION_KEYWORD_WEIGHT * exp_cov
            )

        if vector is not None:
            vector = max(float(vector), 0.0)
            if cross_language:
                core_score = 0.60 * vector + 0.25 * keyword_eff + 0.15 * base
            else:
                core_score = 0.50 * vector + 0.35 * keyword_eff + 0.15 * base
        else:
            core_score = 0.75 * keyword_eff + 0.25 * base

        # Exact scientific abbreviation / numeric-unit hits.
        term_bonus = 0.0
        normalized_text = _normalize_text(text)
        for abbr in analysis.get("abbreviations") or []:
            if isinstance(abbr, str) and abbr and abbr in text:
                term_bonus += 0.06
        for token in analysis.get("numericTokens") or []:
            if isinstance(token, str) and token:
                if _normalize_text(token) in normalized_text:
                    term_bonus += 0.06
        term_bonus = min(term_bonus, 0.24)

        # Title / filename relevance.
        title_bonus = 0.0
        filename = (candidate.get("filename") or "").lower()
        mentioned = analysis.get("mentionedFiles") or []
        if any(
            isinstance(name, str) and name.lower() in (filename, normalized_text)
            for name in mentioned
        ):
            title_bonus = 0.15
        else:
            title_tokens = _token_set(candidate.get("title") or "")
            if core and title_tokens:
                title_cov = sum(1 for token in core if token in title_tokens) / len(core)
                if title_cov >= 0.5:
                    title_bonus = 0.08

        # P2.6: target metric / entity presence bonus (dictionary-driven).
        target_bonus = 0.0
        targets = (analysis.get("targetMetrics") or []) + (analysis.get("targetEntities") or [])
        if targets:
            forms_map = _target_forms_map()
            for target in targets:
                if not isinstance(target, str) or not target:
                    continue
                forms = forms_map.get(target) or [target]
                if qu.find_term_hits(text, forms):
                    target_bonus += 0.08
            target_bonus = min(target_bonus, 0.16)

        # P2.6: document-type signals (boost asked-for types; mildly downweight
        # commercial pages for ordinary queries in document-aware mode).
        doc_type_bonus = 0.0
        doc_type_factor = 1.0
        intents = analysis.get("intents") or []
        if "document_type" in intents:
            requested = qu.requested_document_types(query)
            if requested:
                info = qu.classify_document_type(
                    text, filename=candidate.get("filename") or ""
                )
                if info.get("docType") in requested:
                    doc_type_bonus = 0.45
                else:
                    doc_type_factor = 0.65
        elif document_aware:
            info = qu.classify_document_type(
                text, filename=candidate.get("filename") or ""
            )
            if info.get("docType") in ("catalog", "advertisement"):
                doc_type_factor = 0.85

        # P2.6: preferred-section weighting (document-aware mode only).
        section_bonus = 0.0
        preferred = analysis.get("preferredSections") or []
        if document_aware and preferred:
            sections = candidate.get("sections")
            if not isinstance(sections, list):
                sections = qu.detect_sections(text)
            if any(section in preferred for section in sections):
                section_bonus = 0.05

        score = min(
            1.0,
            core_score + term_bonus + title_bonus + target_bonus
            + doc_type_bonus + section_bonus,
        ) * doc_type_factor
        header_penalty = 0.0
        if _candidate_is_header(candidate):
            header_penalty = score * 0.65
            score -= header_penalty
        return {
            "rerankScore": max(0.0, min(1.0, score)),
            "rerank": core_score,
            "termBonus": term_bonus + title_bonus + target_bonus
            + doc_type_bonus + section_bonus,
            "headerPenalty": header_penalty,
        }

    # -- public API ----------------------------------------------------------
    def rerank(
        self,
        query: str,
        candidates: list[dict],
        *,
        analysis: dict | None = None,
        top_k: int = 5,
        document_aware: bool = False,
    ) -> tuple[list[dict], dict]:
        started = time.perf_counter()
        if analysis is None:
            analysis = qu.analyze_query(query)
        requested = self.mode
        actual = self.mode
        fallback_reason: str | None = None
        reranker_model: str | None = None
        candidates = [dict(candidate) for candidate in candidates if isinstance(candidate, dict)]

        if not candidates:
            return [], self._meta(requested, actual, reranker_model, fallback_reason, started)

        if requested == "none":
            ordered = sorted(
                candidates,
                key=lambda item: (-float(item.get("score") or 0.0), str(item.get("chunkId") or "")),
            )
            ordered = _deduplicate(ordered)
            ordered = _doc_quota(ordered, top_k) if document_aware else ordered[:top_k]
            for index, candidate in enumerate(ordered):
                candidate["rerankScore"] = round(float(candidate.get("score") or 0.0), 6)
                candidate["evidenceId"] = f"E{index + 1:02d}"
            return ordered, self._meta(requested, actual, reranker_model, fallback_reason, started)

        if requested == "cross_encoder":
            reranker_model = self.model_name
            encoder, reason = self._ensure_cross_encoder()
            if encoder is None:
                actual = "heuristic"
                fallback_reason = reason
            else:
                try:
                    texts = [candidate.get("textContent") or "" for candidate in candidates]
                    raw_scores = self._cross_encoder_scores(encoder, query, texts)
                    for candidate, raw in zip(candidates, raw_scores):
                        ce_score = _sigmoid(raw)
                        breakdown = dict(candidate.get("scoreBreakdown") or {})
                        header_penalty = ce_score * 0.65 if _candidate_is_header(candidate) else 0.0
                        breakdown.update({
                            "rerank": round(ce_score, 6),
                            "termBonus": 0.0,
                            "headerPenalty": round(header_penalty, 6),
                        })
                        candidate["scoreBreakdown"] = breakdown
                        candidate["rerankScore"] = round(max(0.0, ce_score - header_penalty), 6)
                    ordered = sorted(
                        candidates,
                        key=lambda item: (-item["rerankScore"], str(item.get("chunkId") or "")),
                    )
                    ordered = _deduplicate(ordered)
                    ordered = _doc_quota(ordered, top_k) if document_aware else ordered[:top_k]
                    for index, candidate in enumerate(ordered):
                        candidate["evidenceId"] = f"E{index + 1:02d}"
                    return ordered, self._meta(
                        requested, actual, reranker_model, fallback_reason, started
                    )
                except Exception as exc:  # noqa: BLE001 - never fabricate scores
                    actual = "heuristic"
                    fallback_reason = (
                        f"cross-encoder 推理失败（{type(exc).__name__}），"
                        "已降级为 heuristic 重排序。"
                    )

        # heuristic (also the fallback path for cross_encoder)
        for candidate in candidates:
            features = self._heuristic_score(query, candidate, analysis, document_aware)
            breakdown = dict(candidate.get("scoreBreakdown") or {})
            breakdown.update({
                "rerank": round(features["rerank"], 6),
                "termBonus": round(features["termBonus"], 6),
                "headerPenalty": round(features["headerPenalty"], 6),
            })
            candidate["scoreBreakdown"] = breakdown
            candidate["rerankScore"] = round(features["rerankScore"], 6)
        ordered = sorted(
            candidates,
            key=lambda item: (-item["rerankScore"], str(item.get("chunkId") or "")),
        )
        ordered = _deduplicate(ordered)
        ordered = _doc_quota(ordered, top_k) if document_aware else ordered[:top_k]
        for index, candidate in enumerate(ordered):
            candidate["evidenceId"] = f"E{index + 1:02d}"
        return ordered, self._meta(requested, actual, reranker_model, fallback_reason, started)

    @staticmethod
    def _meta(requested, actual, model, fallback_reason, started) -> dict:
        return {
            "rerankerModeRequested": requested,
            "rerankerModeActual": actual,
            "rerankerModel": model,
            "fallbackReason": fallback_reason,
            "rerankMs": round((time.perf_counter() - started) * 1000.0, 2),
        }