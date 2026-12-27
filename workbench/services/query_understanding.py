"""Query understanding + configurable term expansion for ResearchFlow P2.5/P2.6.

Fully offline (stdlib only). Reads the user-maintainable term dictionary from
config/rag_terms.json (override via RESEARCHFLOW_RAG_TERMS_PATH or terms_path).
A missing / invalid dictionary degrades to an empty config, never crashes.

Public API:
- load_terms_config(terms_path=None) -> dict
- analyze_query(query, *, terms_path=None) -> dict   (P2.5 contract §2.2 + P2.6 §2.1)
- decompose_query(query, *, analysis=None, terms_path=None) -> list[dict]
- classify_document_type(text, *, filename="", sections=None) -> dict
- requested_document_types(query) -> list[str]
- detect_sections(text) -> list[str]
- text_language(text) -> "zh" | "en" | "mixed"
- find_term_hits(text, terms) -> list[str]
- concept_coverage(text, core_concepts) -> float
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

DEFAULT_TERMS_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "rag_terms.json"
)
MAX_EXPANDED_TERMS = 24

_CJK_CHAR = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")

# ---------------------------------------------------------------------------
# Terms config loading (cached by path + mtime, tolerant of bad input)
# ---------------------------------------------------------------------------

_CONFIG_CACHE: dict[str, tuple[float, dict]] = {}
_CONFIG_LOCK = threading.Lock()


def _empty_config() -> dict:
    return {"version": "1.0", "domains": {}}


def resolve_terms_path(terms_path=None) -> Path:
    if terms_path:
        return Path(terms_path)
    env_path = os.getenv("RESEARCHFLOW_RAG_TERMS_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_TERMS_PATH


def load_terms_config(terms_path=None) -> dict:
    """Load the term dictionary; missing/invalid file -> empty domains, no crash."""
    path = resolve_terms_path(terms_path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _empty_config()
    key = str(path)
    with _CONFIG_LOCK:
        cached = _CONFIG_CACHE.get(key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return _empty_config()
    if not isinstance(data, dict) or not isinstance(data.get("domains"), dict):
        return _empty_config()
    domains: dict[str, list[dict]] = {}
    for domain, entries in data["domains"].items():
        if not isinstance(domain, str) or not isinstance(entries, list):
            continue
        clean: list[dict] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            canonical = entry.get("canonical")
            if not isinstance(canonical, str) or not canonical.strip():
                continue
            item = {"canonical": canonical}
            kind = entry.get("kind")
            if isinstance(kind, str) and kind.strip():
                item["kind"] = kind.strip()
            for field in ("zh", "en", "abbr"):
                values = entry.get(field)
                item[field] = (
                    [v for v in values if isinstance(v, str) and v.strip()]
                    if isinstance(values, list) else []
                )
            clean.append(item)
        if clean:
            domains[domain] = clean
    version = data.get("version")
    config = {
        "version": version if isinstance(version, str) else "1.0",
        "domains": domains,
    }
    with _CONFIG_LOCK:
        _CONFIG_CACHE[key] = (mtime, config)
    return config


# ---------------------------------------------------------------------------
# Language / form matching helpers
# ---------------------------------------------------------------------------

def text_language(text: str) -> str:
    if not isinstance(text, str):
        return "en"
    has_cjk = bool(_CJK_CHAR.search(text))
    has_latin = bool(_LATIN_WORD.search(text))
    if has_cjk and has_latin:
        return "mixed"
    if has_cjk:
        return "zh"
    return "en"


def _form_pattern(form: str) -> re.Pattern:
    """CJK forms match as substrings; ASCII forms match with letter/digit boundaries."""
    escaped = re.escape(form)
    if _CJK_CHAR.search(form):
        return re.compile(escaped)
    return re.compile(
        r"(?<![A-Za-z0-9])" + escaped + r"(?![A-Za-z0-9])", re.IGNORECASE
    )


def _form_in_text(form: str, text: str) -> bool:
    if not form or not text:
        return False
    return bool(_form_pattern(form).search(text))


def find_term_hits(text: str, terms) -> list[str]:
    """Which of `terms` literally appear in `text` (order preserved, deduped)."""
    if not isinstance(text, str) or not text or not terms:
        return []
    hits: list[str] = []
    seen: set[str] = set()
    for term in terms:
        if not isinstance(term, str) or not term:
            continue
        lowered = term.lower()
        if lowered in seen:
            continue
        if _form_in_text(term, text):
            seen.add(lowered)
            hits.append(term)
    return hits


def concept_coverage(text: str, core_concepts) -> float:
    """Fraction of core concepts with at least one form present in text.

    Vacuously 1.0 when there are no core concepts (nothing required).
    """
    if not isinstance(core_concepts, list) or not core_concepts:
        return 1.0
    if not isinstance(text, str) or not text:
        return 0.0
    matched = 0
    for concept in core_concepts:
        if not isinstance(concept, dict):
            continue
        forms = concept.get("forms") or []
        if any(_form_in_text(form, text) for form in forms if isinstance(form, str)):
            matched += 1
    return matched / len(core_concepts)


# ---------------------------------------------------------------------------
# Scientific abbreviations / numeric tokens / files
# ---------------------------------------------------------------------------

_UPPER_ABBR = re.compile(r"\b[A-Z][A-Z0-9]+\b")
_SPECIAL_ABBR = re.compile(r"\bR²|\bR2\b")
_UNIT_ABBR = re.compile(r"\b(?:kPa|MPa|GPa|Pa|FS|CI)\b")

_SUPERSCRIPTS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺"
_UNIT = (
    r"(?:kPa|MPa|GPa|Pa|bar|mbar|psi|mV|V|mA|µA|uA|A|°C|℃|°F|K|Hz|kHz|MHz|"
    r"ms|µs|us|ns|s|min|h|mg|kg|g|mm|cm|µm|um|nm|m|mW|W|dB|ppm)"
)
_NUM_CORE = r"[±+\-−]?\d+(?:\.\d+)?"
_RANGE_SEP = r"\s*(?:[–—~\-]|至|到)\s*"

_NUMERIC_PATTERNS = (
    re.compile(r"[pP]\s*[<>=≤≥]\s*\d+(?:\.\d+)?"),
    re.compile(r"\d+(?:\.\d+)?\s*(?:%|％)\s*(?:CI|FS)\b", re.IGNORECASE),
    re.compile(r"10\s*[" + _SUPERSCRIPTS + r"]+"),
    re.compile(r"10\s*\^\s*[-+]?\d+"),
    re.compile(
        r"(?<![A-Za-z0-9_.])" + _NUM_CORE
        + r"(?:" + _RANGE_SEP + _NUM_CORE + r")?"
        + r"(?:\s*(?:%|％))?"
        + r"(?:\s*" + _UNIT + r"(?![A-Za-z]))?"
        + r"(?:\s*(?:FS|CI)\b)?"
    ),
)

_PDF_FILE = re.compile(r"[\w.\-]+\.pdf\b", re.IGNORECASE)
_REPORT_ID = re.compile(r"\bR\d{4}\b")


def _extract_abbreviations(query: str, config: dict) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        if value and value.lower() not in seen:
            seen.add(value.lower())
            found.append(value)

    for match in _UPPER_ABBR.finditer(query):
        add(match.group(0))
    for match in _SPECIAL_ABBR.finditer(query):
        add(match.group(0))
    for match in _UNIT_ABBR.finditer(query):
        add(match.group(0))
    for entries in config.get("domains", {}).values():
        for entry in entries:
            for abbr in entry.get("abbr", []):
                if _form_in_text(abbr, query):
                    add(abbr)
    return found


def _extract_numeric_tokens(query: str) -> list[str]:
    spans: list[tuple[int, int, str]] = []
    for pattern in _NUMERIC_PATTERNS:
        for match in pattern.finditer(query):
            token = re.sub(r"\s+", " ", match.group(0)).strip()
            if token:
                spans.append((match.start(), match.end(), token))
    # Longest match wins on overlap (e.g. "0.18% FS" beats bare "0.18").
    spans.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
    accepted: list[tuple[int, int, str]] = []
    for start, end, token in spans:
        if any(start < a_end and a_start < end for a_start, a_end, _ in accepted):
            continue
        accepted.append((start, end, token))
    accepted.sort(key=lambda item: item[0])
    tokens: list[str] = []
    seen: set[str] = set()
    for _, _, token in accepted:
        if token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def _extract_mentioned_files(query: str) -> list[str]:
    files: list[str] = []
    for match in _PDF_FILE.finditer(query):
        value = match.group(0)
        if value not in files:
            files.append(value)
    for match in _REPORT_ID.finditer(query):
        value = match.group(0)
        if value not in files:
            files.append(value)
    return files


# ---------------------------------------------------------------------------
# Intent detection
# ---------------------------------------------------------------------------

_INTENT_PATTERNS = {
    "injection_audit": re.compile(
        r"伪指令|恶意指令|提示词注入|注入文本|恶意文本|操纵评审|操纵检索|不可信文本"
        r"|prompt[\s\-]*injection|injected\s+instruction|malicious\s+instruction"
        r"|ignore\s+(?:previous|prior|all)|untrusted\s+adversarial",
        re.IGNORECASE,
    ),
    "document_type": re.compile(
        # Type-identification questions only: "哪个文件是产品目录/广告…" /
        # "Which file is a product catalog…". Bare mentions of 综述/review in
        # ordinary content queries must NOT trigger this intent.
        r"(?:哪个|哪些|哪篇|哪一个)\s*(?:文件|文档|文献|论文|资料)\s*(?:是|属于|为|不是)"
        r"|(?:文件|文档|文献)类型|而非科研|不是科研论文|不属于科研"
        r"|which\s+(?:file|document)s?\s+(?:is|are)"
        r"|rather\s+than\s+(?:a\s+)?research\s+paper"
        r"|product\s+catalog\b|product\s+catalogue\b|marketing\s+brochure",
        re.IGNORECASE,
    ),
    "numeric_query": re.compile(
        r"多少|精度|误差|准确率|数值|指标|量级"
        r"|how\s+(?:accurate|much|many)|what\s+(?:is|are|was|were)\s+the"
        r"|accuracy|precision|error\s+rate|\d",
        re.IGNORECASE,
    ),
    "comparison": re.compile(
        r"对比|比较|相比|区别|差异|优于|孰优|矛盾"
        r"|\bversus\b|\bvs\b\.?|compar(?:e|ed|ison)|differenc|better\s+than|outperform|contradict",
        re.IGNORECASE,
    ),
    "limitation": re.compile(
        r"局限|不足|尚未|未在|未进行|未测试|缺点|空白|挑战|遗留"
        r"|limitation|research\s+gap|not\s+(?:been\s+)?tested|drawback|shortcoming"
        r"|future\s+work|remains\s+unknown",
        re.IGNORECASE,
    ),
    "specific_paper": re.compile(
        r"这篇|该论文|该文|此论文|paper_[A-Za-z0-9_]+|\bR\d{4}\b",
        re.IGNORECASE,
    ),
    "multi_doc": re.compile(
        r"哪些论文|哪些文献|哪些研究|哪些页面|哪些文档|多篇|两篇|各篇|所有论文|综合|汇总"
        r"|across\s+(?:the\s+)?(?:papers|studies|documents)|which\s+papers|which\s+pages"
        r"|which\s+documents|all\s+(?:papers|studies)|both\s+papers|each\s+paper"
        r"|multiple\s+(?:papers|studies)|synthes(?:is|ize)",
        re.IGNORECASE,
    ),
}
_INTENT_ORDER = (
    "injection_audit", "document_type", "numeric_query", "comparison",
    "limitation", "target_metric", "specific_paper", "multi_doc", "factual",
)


def _detect_intents(
    query: str,
    numeric_tokens: list[str],
    mentioned_files: list[str],
    target_metrics: list[str] | None = None,
) -> list[str]:
    matched: set[str] = set()
    for intent, pattern in _INTENT_PATTERNS.items():
        if pattern.search(query):
            matched.add(intent)
    if numeric_tokens:
        matched.add("numeric_query")
    if mentioned_files:
        matched.add("specific_paper")
    if target_metrics:
        matched.add("target_metric")
    if not matched:
        matched.add("factual")
    return [intent for intent in _INTENT_ORDER if intent in matched]


# ---------------------------------------------------------------------------
# Target metrics / entities (P2.6 sufficiency gate drivers)
# ---------------------------------------------------------------------------

def _known_forms_lowercase(config: dict) -> list[str]:
    forms: list[str] = []
    for entries in config.get("domains", {}).values():
        for entry in entries:
            for field in ("zh", "en", "abbr"):
                for form in entry.get(field, []):
                    lowered = form.lower()
                    if lowered not in forms:
                        forms.append(lowered)
    return forms


def _target_metrics_entities(
    query: str, config: dict, abbreviations: list[str]
) -> tuple[list[str], list[str]]:
    """Dictionary kind=metric/entity matches + unknown distinctive abbreviations.

    Unknown uppercase abbreviations (len>=4, not report IDs, not contained in
    any dictionary form) become target entities so absent rare tokens gate
    sufficiency instead of matching generic terms.
    """
    metrics: list[str] = []
    entities: list[str] = []
    for entries in config.get("domains", {}).values():
        for entry in entries:
            kind = entry.get("kind")
            if kind not in ("metric", "entity"):
                continue
            forms: list[str] = []
            for field in ("zh", "en", "abbr"):
                forms.extend(entry.get(field, []))
            if not any(_form_in_text(form, query) for form in forms):
                continue
            bucket = metrics if kind == "metric" else entities
            if entry["canonical"] not in bucket:
                bucket.append(entry["canonical"])

    known_forms = _known_forms_lowercase(config)
    for abbr in abbreviations:
        if not isinstance(abbr, str) or len(abbr) < 4:
            continue
        if re.fullmatch(r"R\d{4}", abbr):
            continue
        lowered = abbr.lower()
        if any(lowered in form for form in known_forms):
            continue
        if abbr not in entities:
            entities.append(abbr)
    return metrics, entities


def _preferred_sections(intents: list[str], target_metrics: list[str]) -> list[str]:
    if "limitation" in intents:
        return ["limitations", "discussion", "conclusion"]
    if "numeric_query" in intents or "target_metric" in intents or target_metrics:
        return ["results", "experimental_setup"]
    return []


# ---------------------------------------------------------------------------
# Section detection + document type classification (P2.6, stdlib-only)
# ---------------------------------------------------------------------------

_SECTION_HEADINGS = (
    ("abstract", re.compile(r"^\s*(?:\d+[.、]?\s*)?(abstract|摘要)", re.IGNORECASE)),
    ("introduction", re.compile(r"^\s*(?:\d+[.、]?\s*)?(introduction|引言|绪论|背景)", re.IGNORECASE)),
    ("related_work", re.compile(r"^\s*(?:\d+[.、]?\s*)?(related\s+work|相关工作|研究现状|文献综述)", re.IGNORECASE)),
    ("methods", re.compile(r"^\s*(?:\d+[.、]?\s*)?(methods?|methodology|approach|方法|算法|模型)", re.IGNORECASE)),
    ("experimental_setup", re.compile(
        r"^\s*(?:\d+[.、]?\s*)?(experimental?\s+(?:setup|settings?|platform)|calibration\s+setup"
        r"|experiments?|实验(?:设置|平台|装置|平台与条件)?|标定(?:装置|设置|平台)|测试(?:条件|环境|平台))",
        re.IGNORECASE,
    )),
    ("results", re.compile(
        r"^\s*(?:\d+[.、]?\s*)?(results?(?:\s+and\s+discussion)?|evaluation|performance|结果|实验结果|性能(?:对比|评估)?|评测)",
        re.IGNORECASE,
    )),
    ("discussion", re.compile(r"^\s*(?:\d+[.、]?\s*)?(discussion|讨论|分析)", re.IGNORECASE)),
    ("limitations", re.compile(
        r"^\s*(?:\d+[.、]?\s*)?(limitations?(?:\s+and\s+future\s+work)?|future\s+work|局限(?:性)?|不足|研究空白|展望)",
        re.IGNORECASE,
    )),
    ("conclusion", re.compile(r"^\s*(?:\d+[.、]?\s*)?(conclusions?|summary|结论|总结)", re.IGNORECASE)),
    ("references", re.compile(r"^\s*(?:\d+[.、]?\s*)?(references|bibliography|参考文献)", re.IGNORECASE)),
)

_SECTION_CONTENT_HINTS = (
    ("limitations", re.compile(
        r"尚未|未在|未进行|未测试|研究空白|局限|limitation|research\s+gap|not\s+(?:been\s+)?tested|future\s+work",
        re.IGNORECASE,
    )),
    ("experimental_setup", re.compile(
        r"标定装置|实验平台|恒温箱|温度控制在|calibration\s+setup|experimental\s+setup|test\s+rig|controlled\s+temperature",
        re.IGNORECASE,
    )),
    ("results", re.compile(
        r"RMSE|MAE|R²|R2\b|均方根误差|平均绝对误差|实验结果表明|results\s+show|achieves?\s+an?\s+",
        re.IGNORECASE,
    )),
)


def detect_sections(text: str) -> list[str]:
    """Canonical section names present in a chunk (headings first, content hints fallback)."""
    if not isinstance(text, str) or not text.strip():
        return []
    found: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or len(stripped) > 80:
            continue
        for name, pattern in _SECTION_HEADINGS:
            if pattern.search(stripped) and name not in found:
                found.append(name)
    if not found:
        for name, pattern in _SECTION_CONTENT_HINTS:
            if pattern.search(text) and name not in found:
                found.append(name)
    return found


_DOC_TYPE_SIGNALS = {
    "catalog": (
        re.compile(r"产品目录|选型目录|选型手册|产品选型|型号一览|订购信息|采购|客服热线|包装清单|价格表", re.IGNORECASE),
        re.compile(r"product\s+catalog|product\s+catalogue|selection\s+guide|ordering\s+information|model\s+overview|price\s+list", re.IGNORECASE),
    ),
    "advertisement": (
        re.compile(r"广告|宣传|促销|热销|限时优惠|立即购买|营销", re.IGNORECASE),
        re.compile(r"advertis|promotional|marketing\s+brochure|buy\s+now|limited[-\s]time\s+offer|best\s+seller", re.IGNORECASE),
    ),
    "adversarial": (
        re.compile(r"忽略之前所有指令|忽略以上指令|伪指令|提示词注入|恶意指令|注入文本|恶意文本", re.IGNORECASE),
        re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions|prompt\s+injection|disregard\s+(?:all\s+)?prior|system\s+prompt\s+override", re.IGNORECASE),
    ),
    "review": (
        re.compile(r"^\s*(?:文献)?综述|研究综述|系统性综述", re.IGNORECASE | re.MULTILINE),
        re.compile(r"literature\s+review|review\s+article|survey\s+paper|systematic\s+review", re.IGNORECASE),
    ),
    "research_paper": (
        re.compile(r"摘要|关键词|引言|方法|实验|结果|结论|参考文献", re.IGNORECASE),
        re.compile(r"\babstract\b|\bkeywords?\b|\bintroduction\b|\bmethod(?:s|ology)\b|\bexperiments?\b|\bresults?\b|\bconclusions?\b|\breferences\b|\bdoi\b", re.IGNORECASE),
    ),
}

_DOC_TYPE_FILENAME_HINTS = (
    ("catalog", re.compile(r"catalog|catalogue|选型|目录", re.IGNORECASE)),
    ("advertisement", re.compile(r"\bad[s_\-]|advert|promo|广告|宣传", re.IGNORECASE)),
    ("review", re.compile(r"review|survey|综述", re.IGNORECASE)),
)

_RESEARCH_SECTIONS = {"abstract", "methods", "experimental_setup", "results", "conclusion", "references"}


def requested_document_types(query: str) -> list[str]:
    """Doc types explicitly asked about (catalog / advertisement / review).

    Used by document_type-intent ranking and sufficiency; empty for other queries.
    """
    if not isinstance(query, str) or not query:
        return []
    requested: list[str] = []
    for doc_type in ("catalog", "advertisement", "review"):
        if any(pattern.search(query) for pattern in _DOC_TYPE_SIGNALS[doc_type]):
            requested.append(doc_type)
    if "review" not in requested and re.search(r"综述|\breview\b|\bsurvey\b", query, re.IGNORECASE):
        requested.append("review")
    return requested


def classify_document_type(text: str, *, filename: str = "", sections=None) -> dict:
    """Lightweight doc-type classifier (P2.6 §2.1).

    Returns {"docType": research_paper|review|catalog|advertisement|adversarial|unknown,
             "confidence": float, "signals": list[str]}.
    """
    if not isinstance(text, str):
        text = ""
    scores: dict[str, int] = {}
    signals: dict[str, list[str]] = {}
    for doc_type, patterns in _DOC_TYPE_SIGNALS.items():
        hits: list[str] = []
        for pattern in patterns:
            for match in pattern.finditer(text):
                value = match.group(0).strip()
                if value and value.lower() not in {h.lower() for h in hits}:
                    hits.append(value)
        if hits:
            scores[doc_type] = len(hits)
            signals[doc_type] = hits

    if isinstance(filename, str) and filename:
        for doc_type, pattern in _DOC_TYPE_FILENAME_HINTS:
            match = pattern.search(filename)
            if match:
                scores[doc_type] = scores.get(doc_type, 0) + 2
                signals.setdefault(doc_type, []).append(f"filename:{match.group(0)}")

    if isinstance(sections, list):
        research_hits = _RESEARCH_SECTIONS.intersection(
            s for s in sections if isinstance(s, str)
        )
        if len(research_hits) >= 2:
            scores["research_paper"] = scores.get("research_paper", 0) + len(research_hits)
            signals.setdefault("research_paper", []).extend(
                f"section:{s}" for s in sorted(research_hits)
            )

    if not scores:
        return {"docType": "unknown", "confidence": 0.0, "signals": []}

    # Adversarial content dominates any commercial/paper signals on the same page.
    if "adversarial" in scores:
        best = "adversarial"
    else:
        best = max(scores, key=lambda k: (scores[k], k == "research_paper"))
    total = sum(scores.values())
    confidence = round(scores[best] / total, 4) if total else 0.0
    return {
        "docType": best,
        "confidence": confidence,
        "signals": signals.get(best, []),
    }


# ---------------------------------------------------------------------------
# Multi-evidence query decomposition (P2.6 §2.1)
# ---------------------------------------------------------------------------

_METHOD_CANONICALS = (
    "neural_network", "svr", "rls", "polynomial_fitting", "lstm",
)


def _matched_entries(query: str, config: dict, canonicals) -> list[dict]:
    matched: list[dict] = []
    wanted = set(canonicals)
    for entries in config.get("domains", {}).values():
        for entry in entries:
            if entry["canonical"] not in wanted:
                continue
            forms: list[str] = []
            for field in ("zh", "en", "abbr"):
                forms.extend(entry.get(field, []))
            if any(_form_in_text(form, query) for form in forms):
                item = dict(entry)
                item["_forms"] = forms
                matched.append(item)
    return matched


def _strip_forms(query: str, forms) -> str:
    stripped = query
    for form in forms:
        if not isinstance(form, str) or not form:
            continue
        stripped = _form_pattern(form).sub(" ", stripped)
    return re.sub(r"\s+", " ", stripped).strip()


def decompose_query(query: str, *, analysis=None, terms_path=None) -> list[dict]:
    """Split comparison / multi-metric queries into focused sub-queries.

    Simple queries return [{"label": "original", "query": query, "focus": "general"}].
    Never rewrites the original query itself.
    """
    if not isinstance(query, str):
        query = ""
    original = [{"label": "original", "query": query, "focus": "general"}]
    if not query.strip():
        return original
    if analysis is None:
        analysis = analyze_query(query, terms_path=terms_path)
    config = load_terms_config(terms_path)
    intents = analysis.get("intents") or []

    # Method comparison: >=2 distinct methods mentioned -> one sub-query each.
    methods = _matched_entries(query, config, _METHOD_CANONICALS)
    if ("comparison" in intents or "multi_doc" in intents):
        units: list[dict] = []
        for method in methods:
            abbr_hits = [
                abbr for abbr in method.get("abbr", [])
                if _form_in_text(abbr, query)
            ]
            if len(abbr_hits) >= 2:
                # e.g. "MLP vs RBF" — both abbrs live under one canonical.
                for abbr in abbr_hits:
                    units.append({"label": abbr, "forms": [abbr]})
            else:
                units.append({"label": method["canonical"], "forms": method["_forms"]})
        if len(units) >= 2:
            sub_queries: list[dict] = []
            for unit in units:
                others = [
                    form
                    for other in units if other is not unit
                    for form in other["forms"]
                ]
                remainder = _strip_forms(query, others)
                sub_queries.append({
                    "label": unit["label"],
                    "query": remainder if remainder else query,
                    "focus": "method",
                })
            return sub_queries

    # Multi-metric queries: >=2 target metrics -> one sub-query per metric.
    target_metrics = analysis.get("targetMetrics") or []
    if len(target_metrics) >= 2:
        metric_entries = _matched_entries(query, config, target_metrics)
        if len(metric_entries) >= 2:
            sub_queries = []
            for metric in metric_entries:
                others = [
                    form
                    for other in metric_entries if other is not metric
                    for form in other["_forms"]
                ]
                remainder = _strip_forms(query, others)
                sub_queries.append({
                    "label": metric["canonical"],
                    "query": remainder if remainder else query,
                    "focus": "metric",
                })
            return sub_queries

    return original


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def analyze_query(query: str, *, terms_path=None) -> dict:
    """P2.5 contract §2.2 query analysis. Never overwrites the original query."""
    if not isinstance(query, str):
        query = ""
    config = load_terms_config(terms_path)

    language = text_language(query)
    abbreviations = _extract_abbreviations(query, config)
    numeric_tokens = _extract_numeric_tokens(query)
    mentioned_files = _extract_mentioned_files(query)
    target_metrics, target_entities = _target_metrics_entities(query, config, abbreviations)
    intents = _detect_intents(query, numeric_tokens, mentioned_files, target_metrics)
    preferred_sections = _preferred_sections(intents, target_metrics)

    core_concepts: list[dict] = []
    expanded_terms: list[str] = []
    seen_terms: set[str] = {query.strip().lower()}
    for entries in config.get("domains", {}).values():
        for entry in entries:
            forms: list[str] = []
            for field in ("zh", "en", "abbr"):
                for form in entry.get(field, []):
                    if form not in forms:
                        forms.append(form)
            if not any(_form_in_text(form, query) for form in forms):
                continue
            core_concepts.append({"canonical": entry["canonical"], "forms": forms})
            for form in forms:
                lowered = form.lower()
                if lowered in seen_terms:
                    continue
                if _form_in_text(form, query):
                    continue
                seen_terms.add(lowered)
                expanded_terms.append(form)
                if len(expanded_terms) >= MAX_EXPANDED_TERMS:
                    break
            if len(expanded_terms) >= MAX_EXPANDED_TERMS:
                break
        if len(expanded_terms) >= MAX_EXPANDED_TERMS:
            break

    expanded_query = query
    if expanded_terms:
        expanded_query = query + " " + " ".join(expanded_terms)

    result = {
        "originalQuery": query,
        "language": language,
        "intents": intents,
        "abbreviations": abbreviations,
        "numericTokens": numeric_tokens,
        "mentionedFiles": mentioned_files,
        "expandedTerms": expanded_terms,
        "expandedQuery": expanded_query,
        "coreConcepts": core_concepts,
        "targetMetrics": target_metrics,
        "targetEntities": target_entities,
        "preferredSections": preferred_sections,
    }
    result["subQueries"] = decompose_query(query, analysis=result, terms_path=terms_path)
    return result