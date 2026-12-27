"""Controlled PDF storage, per-physical-page parsing and structure-aware page chunks."""

from bisect import bisect_left, bisect_right
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
from uuid import uuid4

import pymupdf

from workbench.services.tasks import ApiError, now, require_id


ALLOWED_CONTENT_TYPES = (None, "", "application/pdf", "application/octet-stream")
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
FILENAME_MAX = 120
ID_MAX = 128
# Below this many extracted characters (with images present) a PDF counts as scanned.
SCAN_TEXT_THRESHOLD = 10
NO_OCR_REASON = "本机未安装 tesseract/ocrmypdf 离线 OCR 引擎，保留 needs_ocr 状态。"

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    document_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
    sha256 TEXT NOT NULL, filename TEXT NOT NULL, storage_relpath TEXT NOT NULL,
    mime_type TEXT NOT NULL, byte_size INTEGER NOT NULL, page_count INTEGER NOT NULL,
    status TEXT NOT NULL, ocr_required INTEGER NOT NULL DEFAULT 0,
    error_code TEXT, error_message TEXT, text_fingerprint TEXT NOT NULL,
    parse_quality TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(project_id, sha256)
);
CREATE TABLE IF NOT EXISTS document_links (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    screening_row_id TEXT NOT NULL, report_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    UNIQUE(project_id, document_id, screening_row_id)
);
CREATE TABLE IF NOT EXISTS document_pages (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    page_number INTEGER NOT NULL, char_count INTEGER NOT NULL,
    is_blank INTEGER NOT NULL DEFAULT 0, ocr_required INTEGER NOT NULL DEFAULT 0,
    text_content TEXT NOT NULL, page_hash TEXT NOT NULL, UNIQUE(document_id, page_number)
);
CREATE TABLE IF NOT EXISTS document_chunks (
    chunk_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(document_id),
    page_number INTEGER NOT NULL, chunk_index INTEGER NOT NULL,
    char_start INTEGER NOT NULL, char_end INTEGER NOT NULL,
    text_content TEXT NOT NULL, chunk_hash TEXT NOT NULL,
    section TEXT, is_header_footer INTEGER NOT NULL DEFAULT 0,
    embedding_model TEXT, embedding_version TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS document_chunks_page ON document_chunks(document_id, page_number, chunk_index);
CREATE INDEX IF NOT EXISTS document_links_doc ON document_links(project_id, document_id);
"""


def normalize_for_match(text):
    """Whitespace-normalized form used for exact quote verification."""
    return " ".join((text or "").split())


def normalize_with_offsets(raw_text):
    """Normalize whitespace like normalize_for_match while keeping raw offsets.

    Returns (normalized, offsets) where offsets[i] is the index in raw_text of
    normalized[i]. For a collapsed whitespace run the first whitespace index is
    used. Leading/trailing whitespace is dropped just like str.split()/join.
    """
    raw = raw_text or ""
    out_chars = []
    offsets = []
    n = len(raw)
    i = 0
    while i < n and raw[i].isspace():
        i += 1
    while i < n:
        if raw[i].isspace():
            ws_start = i
            while i < n and raw[i].isspace():
                i += 1
            if i < n:
                out_chars.append(" ")
                offsets.append(ws_start)
        else:
            out_chars.append(raw[i])
            offsets.append(i)
            i += 1
    return "".join(out_chars), offsets


def find_quote_span(raw_text, quote):
    """Locate a quote in raw_text ignoring whitespace differences.

    Returns (start, end) in raw_text such that normalize_for_match(raw_text[start:end])
    equals normalize_for_match(quote), or None when not found.
    """
    if not raw_text or quote is None:
        return None
    needle = normalize_for_match(quote)
    if not needle:
        return None
    normalized, offsets = normalize_with_offsets(raw_text)
    index = normalized.find(needle)
    if index < 0:
        return None
    start = offsets[index]
    end = offsets[index + len(needle) - 1] + 1
    return start, end


# ---------------------------------------------------------------------------
# Scientific notation / unit / abbreviation protection
# ---------------------------------------------------------------------------

_GREEK_CHARS = "αβγδεζηθικλμνξοπρστυφχψωΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ"
_SUB_SUP_CHARS = "₀₁₂₃₄₅₆₇₈₉₊₋⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"

_UNITS = (
    "% FS", "%FS", "% CI", "%CI", "%", "ppb", "ppm", "ppt", "dB(A)", "dBA",
    "dBm", "dB", "kPa", "MPa", "GPa", "hPa", "mbar", "psi", "atm", "torr",
    "mmHg", "Pa", "bar", "℃", "℉", "°C", "°F", "K", "mV", "kV", "μV", "uV",
    "V", "mA", "μA", "uA", "A", "mW", "kW", "MW", "W", "kHz", "MHz", "GHz",
    "Hz", "μs", "us", "ms", "ns", "min", "rpm", "rps", "rad", "mrad", "°",
    "arcmin", "nm", "μm", "um", "mm", "cm", "km", "m", "μg", "ug", "mg",
    "kg", "g", "μN", "uN", "mN", "kN", "N", "mΩ", "kΩ", "MΩ", "Ω", "ohm",
    "mol/L", "mg/L", "g/L", "μg/L", "mM", "μM", "M", "m/s²", "m/s2", "m/s",
    "mm/s", "cm/s", "km/h", "m²", "cm²", "mm²", "m³", "cm³", "Pa·K", "N·m",
    "N/m", "V/Pa", "mV/Pa", "%/°C", "ppm/°C", "μV/°C", "LSB", "bit", "bps",
    "kbps", "Mbps", "MB/s", "GB", "kB", "in", "mil",
)
_UNITS_SORTED = tuple(sorted(set(_UNITS), key=len, reverse=True))

_NUMBER_PATTERN = (
    r"[+\-±−]?(?:\d+(?:[.,]\d+)?|\.\d+)"
    r"(?:[eE][+\-]?\d+)?"
    r"(?:[₀₁₂₃₄₅₆₇₈₉₊₋⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+|\^\s*[+\-]?\d+)?"
)
_UNIT_PATTERN = "(?:" + "|".join(re.escape(unit) for unit in _UNITS_SORTED) + ")"
_QTY_PATTERN = (
    _NUMBER_PATTERN
    + r"(?:[ \t]*" + _UNIT_PATTERN + r"(?![A-Za-z" + _GREEK_CHARS + r"]))?"
)

_QTY_RE = re.compile(_QTY_PATTERN)
_METRIC_NAME_PATTERN = (
    r"(?:MAE|RMSE|RMS|MSE|MAPE|RMSPE|R²|R2|R\^2|R\s*2|R-squared|R\s*squared|"
    r"F1(?:[- ]score)?|AUC|ROC[- ]?AUC|accuracy|precision|recall|"
    r"Pearson(?:'s)?\s*r|Spearman(?:'s)?\s*(?:rho|r)|ICC|bias|"
    r"std\.?(?:\s*dev\.?)?|standard\s+deviation|variance)"
)
_OPERATOR_PATTERN = r"(?:=|＝|≈|≅|≃|<|>|≤|≥|<=|>=|:|：)"
_METRIC_EQ_RE = re.compile(
    r"(?<![A-Za-z])(?:" + _METRIC_NAME_PATTERN + r")"
    + r"[ \t]*" + _OPERATOR_PATTERN + r"[ \t]*" + _QTY_PATTERN
    + r"(?:[ \t]*±[ \t]*" + _QTY_PATTERN + r")?",
    re.IGNORECASE,
)
_PVALUE_RE = re.compile(
    r"(?<![A-Za-z])p(?:[- ]?value)?[ \t]*" + _OPERATOR_PATTERN + r"[ \t]*" + _QTY_PATTERN,
    re.IGNORECASE,
)
_RANGE_RE = re.compile(
    _QTY_PATTERN + r"\s*(?:[–—~～\-−]|到|至|to)\s*" + _QTY_PATTERN,
    re.IGNORECASE,
)
_ABBR_CHAIN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2,}(?:/[A-Z0-9]{2,})+(?![A-Za-z0-9])")
_GREEK_CHAIN_RE = re.compile(
    r"[" + _GREEK_CHARS + r"](?:\s*/\s*[" + _GREEK_CHARS + r"])+"
)
_SYMBOL_RE = re.compile(
    r"[" + _GREEK_CHARS + r"][A-Za-z0-9_" + _GREEK_CHARS + _SUB_SUP_CHARS + r"]*"
    r"|[A-Za-z][_^]\{?[A-Za-z0-9]+\}?"
    r"|[A-Za-z][" + _SUB_SUP_CHARS + r"]+"
)


def _merge_spans(spans):
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [list(ordered[0])]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _protect_spans(text):
    spans = []
    for regex in (_QTY_RE, _METRIC_EQ_RE, _PVALUE_RE, _RANGE_RE, _ABBR_CHAIN_RE,
                  _GREEK_CHAIN_RE, _SYMBOL_RE):
        for match in regex.finditer(text):
            start, end = match.span()
            if end > start:
                spans.append((start, end))
    return _merge_spans(spans)


class _SpanSet:
    def __init__(self, spans):
        self.spans = spans
        self.starts = [start for start, _ in spans]

    def contains_strict(self, pos):
        index = bisect_right(self.starts, pos) - 1
        if index < 0:
            return False
        start, end = self.spans[index]
        return start < pos < end


def _is_cjk(ch):
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2FA1F
        or 0x3000 <= code <= 0x303F
    )


def _is_word_char(ch):
    if not ch:
        return False
    if ch in "_'":
        return True
    if ch.isdigit():
        return True
    if ch in _SUB_SUP_CHARS:
        return True
    if unicodedata.category(ch).startswith("M"):
        return True
    if ch.isalpha():
        if _is_cjk(ch):
            return False
        return True
    return False


def _is_safe_cut(text, pos, span_set):
    n = len(text)
    if pos <= 0 or pos >= n:
        return True
    if span_set.contains_strict(pos):
        return False
    left, right = text[pos - 1], text[pos]
    if _is_word_char(left) and _is_word_char(right):
        return False
    if left.isdigit() and (right.isalpha() or right in "°℃%‰μµ"):
        return False
    if right.isdigit() and left in "°℃%‰μµ":
        return False
    if left in ".," and right.isdigit():
        return False
    if right in ".," and left.isdigit():
        return False
    if left in "-‐" and pos >= 2 and _is_word_char(text[pos - 2]) and _is_word_char(right):
        return False
    if right in "-‐" and pos + 1 < n and _is_word_char(left) and _is_word_char(text[pos + 1]):
        return False
    return True


# ---------------------------------------------------------------------------
# Section detection
# ---------------------------------------------------------------------------

_SECTION_PATTERNS = (
    ("Abstract", re.compile(r"^(?:abstract|summary|摘\s*要|内容摘要)", re.I)),
    ("Introduction", re.compile(r"^(?:introduction|background|引\s*言|绪\s*论|前\s*言|研究背景)", re.I)),
    ("Related Work", re.compile(r"^(?:related\s+works?|related\s+studies|literature\s+review|相关工作|文献综述|研究现状)", re.I)),
    ("Methodology", re.compile(r"^(?:methodology|methods?|materials?\s+and\s+methods?|proposed\s+method|research\s+method|方法(?:论)?|研究方法|模型与方法)", re.I)),
    ("Experimental Setup", re.compile(r"^(?:experimental\s+setups?|experimental\s+setup\s+and\s+materials?|experimental\s+section|experiments?|experimental|实验平台|实验设置|实验方法|实验环境|实验系统)", re.I)),
    ("Results", re.compile(r"^(?:results?|results?\s+and\s+(?:discussion|analysis)|实验结果|结果(?:与分析)?)", re.I)),
    ("Discussion", re.compile(r"^(?:discussion|讨\s*论)", re.I)),
    ("Conclusion", re.compile(r"^(?:conclusions?|concluding\s+remarks?|结\s*论|总\s*结|结\s*语)", re.I)),
    ("References", re.compile(r"^(?:references?|bibliography|参考文献|引用文献)", re.I)),
)
_SECTION_SEPARATORS = ":：—–-.·"
_NUMBERING_RE = re.compile(
    r"^(?:#{1,6}\s*)?(?:"
    r"第\s*[0-9一二三四五六七八九十]+\s*[章节部分]?\s*[.、:：]?\s*"
    r"|[0-9]+(?:\.[0-9]+)*(?:[.、)）]\s*|\s+)"
    r"|[一二三四五六七八九十]+[、.．]\s*"
    r"|[（(][0-9一二三四五六七八九十]+[)）]\s*"
    r")"
)


def _strip_heading_numbering(line):
    cleaned = line.strip()
    stripped = _NUMBERING_RE.sub("", cleaned, count=1).strip()
    if stripped:
        cleaned = stripped
    cleaned = cleaned.strip("*").strip()
    return cleaned.rstrip("：:").strip()


def detect_sections(text):
    """Detect canonical section headings with character offsets in a page text."""
    if not text:
        return []
    sections = []
    n = len(text)
    line_start = 0
    while line_start <= n:
        newline = text.find("\n", line_start)
        if newline == -1:
            line_end = n
            next_start = n + 1
        else:
            line_end = newline
            next_start = newline + 1
        content = text[line_start:line_end].rstrip("\r")
        stripped = content.strip()
        if stripped and len(stripped) <= 80:
            lead = len(content) - len(content.lstrip())
            cleaned = _strip_heading_numbering(stripped)
            if cleaned:
                for canonical, pattern in _SECTION_PATTERNS:
                    match = pattern.match(cleaned)
                    if not match:
                        continue
                    rest = cleaned[match.end():]
                    if rest == "" or rest[0] in _SECTION_SEPARATORS:
                        sections.append({
                            "section": canonical,
                            "start": line_start + lead,
                            "heading": stripped,
                        })
                        break
        if newline == -1:
            break
        line_start = next_start
    return sections


def _section_at(sections, offset):
    active = None
    for item in sections or ():
        if item["start"] <= offset:
            active = item["section"]
        else:
            break
    return active


# ---------------------------------------------------------------------------
# Header / footer detection (markers only; original page text is never removed)
# ---------------------------------------------------------------------------

_PAGE_LIKE_PATTERNS = (
    re.compile(r"^(?:page\s*)?#(?:\s*(?:/|of)\s*#)?$", re.I),
    re.compile(r"^p\.?\s*#(?:\s*[/of]\s*#)?$", re.I),
    re.compile(r"^#\s*/\s*#$"),
    re.compile(r"^#\s+of\s+#$", re.I),
    re.compile(r"^[-—–·•\s]*#[.,]?[-—–·•\s]*$"),
    re.compile(r"^第\s*#\s*页(?:\s*[/／]?\s*(?:共\s*)?#\s*页?)?$"),
    re.compile(r"^#\s*/\s*#\s*页$"),
)
_SYNTHETIC_MARKERS = (
    "synthetic test fixture",
    "synthetic fixture",
    "synthetic pdf",
    "synthetic document",
    "合成测试夹具",
    "合成夹具",
    "测试夹具",
)
_RUNNING_LINE_RE = re.compile(
    r"(?:第\s*\d+\s*页|page\s*\d+\s*(?:/|of)\s*\d+|paper_[A-Za-z0-9_]+|"
    r"synthetic|fixture|\breport\b|报告|doi\s*[:：]|issn|isbn|\bvol\.?\s*\d|"
    r"\bno\.?\s*\d|journal|proceedings|conference|copyright|preprint|©)",
    re.IGNORECASE,
)


def _normalize_hf_key(line):
    collapsed = " ".join((line or "").split())
    return re.sub(r"\d+", "#", collapsed).lower()


def _normalize_exact_key(line):
    return " ".join((line or "").split()).lower()


def _is_page_number_like(line):
    key = _normalize_hf_key(line)
    if not key:
        return False
    return any(pattern.match(key) for pattern in _PAGE_LIKE_PATTERNS)


def _is_synthetic_marker(line):
    lowered = " ".join((line or "").split()).lower()
    return any(marker in lowered for marker in _SYNTHETIC_MARKERS)


def _looks_like_running_line(line):
    return bool(_RUNNING_LINE_RE.search(line or ""))


def _line_records_with_offsets(text):
    records = []
    n = len(text or "")
    pos = 0
    while pos < n:
        newline = text.find("\n", pos)
        if newline == -1:
            raw_end = n
            next_pos = n
        else:
            raw_end = newline
            next_pos = newline + 1
        content = text[pos:raw_end].rstrip("\r")
        if content.strip():
            records.append({
                "start": pos,
                "end": next_pos,
                "text": content.strip(),
                "raw": content,
            })
        if newline == -1:
            break
        pos = next_pos
    return records


def detect_header_footer(pages_text):
    """Find repeated / page-like first & last lines per page without deleting text.

    Returns one dict per input page with ``headerLines`` (line strings) and
    ``spans`` (character ranges of those lines in the original page text).
    """
    if pages_text is None:
        texts = []
    elif isinstance(pages_text, str):
        texts = [pages_text]
    else:
        texts = [page or "" for page in pages_text]
    page_records = [_line_records_with_offsets(text) for text in texts]
    candidates_per_page = []
    key_pages = {}
    exact_pages = {}
    for page_index, records in enumerate(page_records):
        indices = list(range(len(records)))
        candidate_indices = set(indices[:2]) | set(indices[-2:])
        candidates = []
        for rec_index in sorted(candidate_indices):
            line = records[rec_index]["text"]
            key = _normalize_hf_key(line)
            exact_key = _normalize_exact_key(line)
            candidates.append((rec_index, key, exact_key))
            key_pages.setdefault(key, set()).add(page_index)
            exact_pages.setdefault(exact_key, set()).add(page_index)
        candidates_per_page.append(candidates)
    results = []
    for page_index, records in enumerate(page_records):
        indices = list(range(len(records)))
        first_indices = set(indices[:2])
        last_indices = set(indices[-2:])
        flagged = {}
        for rec_index, key, exact_key in candidates_per_page[page_index]:
            text = records[rec_index]["text"]
            repeated_norm = len(key_pages.get(key, ())) >= 2
            repeated_exact = len(exact_pages.get(exact_key, ())) >= 2
            page_like = _is_page_number_like(text)
            synthetic = _is_synthetic_marker(text)
            is_edge = rec_index == 0 or rec_index == len(records) - 1
            running_like = _looks_like_running_line(text)
            if not (page_like or synthetic):
                if repeated_exact:
                    pass
                elif repeated_norm and (running_like or (
                        is_edge and len(text) <= 60
                        and not text.endswith((".", "。", "!", "?", "！", "？")))):
                    pass
                else:
                    continue
            if rec_index in first_indices and rec_index in last_indices:
                kind = "header_footer"
            elif rec_index in first_indices:
                kind = "header"
            else:
                kind = "footer"
            flagged[rec_index] = kind
        lines = []
        spans = []
        for rec_index in sorted(flagged):
            record = records[rec_index]
            lines.append(record["text"])
            spans.append({
                "start": record["start"],
                "end": record["end"],
                "text": record["text"],
                "kind": flagged[rec_index],
            })
        results.append({
            "headerLines": lines,
            "header_lines": list(lines),
            "spans": spans,
        })
    return results


# ---------------------------------------------------------------------------
# Structure-aware chunking
# ---------------------------------------------------------------------------

class ChunkPiece(dict):
    """Chunk dict preserving legacy camelCase keys with snake_case aliases."""

    _ALIASES = {
        "char_start": "charStart",
        "char_end": "charEnd",
        "text_content": "textContent",
    }
    _FALSE_DEFAULTS = ("is_header_footer", "isHeaderFooter")

    def __getitem__(self, key):
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        alias = self._ALIASES.get(key)
        if alias is not None and dict.__contains__(self, alias):
            return dict.__getitem__(self, alias)
        if key in self._FALSE_DEFAULTS:
            return False
        raise KeyError(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        if dict.__contains__(self, key):
            return True
        alias = self._ALIASES.get(key)
        if alias is not None and dict.__contains__(self, alias):
            return True
        if key in self._FALSE_DEFAULTS:
            return True
        return False


_ABBREV_WORDS = {
    "al", "e.g", "i.e", "fig", "figs", "eq", "eqs", "vs", "etc", "dr", "mr",
    "mrs", "ms", "prof", "no", "nos", "sec", "secs", "ref", "refs", "approx",
    "cf", "resp", "min", "max", "std", "vol", "pp", "p", "ch", "tab", "app",
    "ed", "eds", "st", "jr", "sr", "inc", "ltd", "co", "ca", "est", "dept",
    "univ", "ver", "sect", "jan", "feb", "mar", "apr", "jun", "jul", "aug",
    "sep", "sept", "oct", "nov", "dec",
}
_SENTENCE_PUNCT = "。！？；!?;…"
_CLAUSE_PUNCT = "，,、：:"
_CLOSERS = "”’\"'）)】]」』"


def _is_sentence_period(text, index):
    n = len(text)
    if index > 0 and index + 1 < n and text[index - 1].isdigit() and text[index + 1].isdigit():
        return False
    following = index + 1
    if following < n and text[following] not in " \t\r\n" + _CLOSERS:
        return False
    start = index
    while start > 0 and text[start - 1].isalpha():
        start -= 1
    token = text[start:index].lower()
    if token in _ABBREV_WORDS:
        return False
    if len(token) == 1 and text[start:index].isupper():
        return False
    if len(token) <= 3 and start > 0 and text[start - 1] == ".":
        return False
    if token == "" and index > 0 and text[index - 1] == ".":
        return False
    return True


def _extend_cut_right(text, pos):
    n = len(text)
    while pos < n and text[pos] in _CLOSERS:
        pos += 1
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    return pos


def _build_boundaries(text, span_set):
    tiers = {"paragraph": [], "sentence": [], "clause": [], "whitespace": []}
    n = len(text)
    for match in re.finditer(r"\r?\n[ \t]*(?:\r?\n[ \t]*)+", text):
        pos = match.end()
        if 0 < pos <= n and _is_safe_cut(text, pos, span_set):
            tiers["paragraph"].append(pos)
    for index, char in enumerate(text):
        if char in _SENTENCE_PUNCT:
            pos = _extend_cut_right(text, index + 1)
            if 0 < pos <= n and _is_safe_cut(text, pos, span_set):
                tiers["sentence"].append(pos)
        elif char == ".":
            if _is_sentence_period(text, index):
                pos = _extend_cut_right(text, index + 1)
                if 0 < pos <= n and _is_safe_cut(text, pos, span_set):
                    tiers["sentence"].append(pos)
        elif char in _CLAUSE_PUNCT:
            pos = _extend_cut_right(text, index + 1)
            if 0 < pos <= n and _is_safe_cut(text, pos, span_set):
                tiers["clause"].append(pos)
    for match in re.finditer(r"\s+", text):
        pos = match.end()
        if 0 < pos <= n and _is_safe_cut(text, pos, span_set):
            tiers["whitespace"].append(pos)
    for key in tiers:
        tiers[key] = sorted(set(tiers[key]))
    return tiers


def _choose_cut(text, start, min_cut, limit, tiers, span_set):
    for tier_name in ("paragraph", "sentence", "clause", "whitespace"):
        candidates = tiers[tier_name]
        index = bisect_right(candidates, limit) - 1
        if index >= 0:
            pos = candidates[index]
            if min_cut <= pos <= limit and pos > start:
                return pos
    # No preferred boundary near the window end: walk back to the nearest safe cut.
    for pos in range(limit, start, -1):
        if _is_safe_cut(text, pos, span_set):
            return pos
    return limit


def _snap_overlap_start(text, start, end, overlap, seg_start, preferred, span_set):
    if overlap == 0:
        return end
    raw = max(end - overlap, seg_start, start + 1)
    if raw >= end:
        return end
    floor = max(start + 1, seg_start)
    backward = None
    index = bisect_right(preferred, raw) - 1
    while index >= 0 and preferred[index] >= floor:
        pos = preferred[index]
        if pos < end:
            backward = pos
            break
        index -= 1
    forward = None
    index = bisect_left(preferred, raw)
    while index < len(preferred):
        pos = preferred[index]
        if pos >= end:
            break
        if pos >= floor:
            forward = pos
            break
        index += 1
    if backward is not None or forward is not None:
        if backward is None:
            return forward
        if forward is None:
            return backward
        return backward if raw - backward <= forward - raw else forward
    # No preferred sentence/word/clause boundary nearby: find nearest safe cut.
    safe_backward = None
    for pos in range(raw, floor - 1, -1):
        if pos < end and _is_safe_cut(text, pos, span_set):
            safe_backward = pos
            break
    safe_forward = None
    for pos in range(max(raw, floor), end):
        if _is_safe_cut(text, pos, span_set):
            safe_forward = pos
            break
    if safe_backward is not None or safe_forward is not None:
        if safe_backward is None:
            return safe_forward
        if safe_forward is None:
            return safe_backward
        return safe_backward if raw - safe_backward <= safe_forward - raw else safe_forward
    # Pathological unbreakable token (e.g. "x" * 1200): keep legacy overlap.
    if start < raw < end:
        return raw
    return end


def _chunk_region(text, seg_start, seg_end, target_size, overlap, span_set, tiers,
                  preferred, is_header_footer, sections, pieces):
    if not text[seg_start:seg_end].strip():
        return
    start = seg_start
    while start < seg_end:
        limit = min(start + target_size, seg_end)
        if limit >= seg_end:
            end = seg_end
        else:
            min_cut = min(start + max(target_size // 2, 1), limit)
            end = _choose_cut(text, start, min_cut, limit, tiers, span_set)
        if end <= start:
            end = min(start + 1, seg_end)
        piece_text = text[start:end]
        if piece_text.strip():
            piece = ChunkPiece()
            piece["charStart"] = start
            piece["charEnd"] = end
            piece["textContent"] = piece_text
            if is_header_footer:
                piece["is_header_footer"] = True
            section = _section_at(sections, start)
            if section:
                piece["section"] = section
            pieces.append(piece)
        if end >= seg_end:
            break
        next_start = _snap_overlap_start(
            text, start, end, overlap, seg_start, preferred, span_set)
        start = max(next_start, start + 1)


def chunk_page_text(text, target_size=500, overlap=80, *, header_spans=None, sections=None):
    """Slice a single page's text into overlapping, structure-aware windows.

    Returns ChunkPiece dicts carrying charStart / charEnd / textContent (plus
    snake_case aliases), optional ``section`` and implicit ``is_header_footer``.
    Every piece satisfies text[charStart:charEnd] == textContent and never
    crosses pages. Cuts never split words, scientific metrics/units, Greek
    symbols/subscripts, ranges, decimals, signs or abbreviations.
    """
    if type(target_size) is not int or target_size <= 0:
        raise ValueError("target_size 须为正整数。")
    if type(overlap) is not int or not 0 <= overlap < target_size:
        raise ValueError("overlap 须为 [0, target_size) 内的整数。")
    text = text or ""
    if not text.strip():
        return []
    span_set = _SpanSet(_protect_spans(text))
    if header_spans is None:
        header_info = detect_header_footer([text])[0]
        header_spans = [(item["start"], item["end"]) for item in header_info["spans"]]
    if sections is None:
        sections = detect_sections(text)
    else:
        sections = sorted(sections, key=lambda item: item.get("start", 0))

    tiers = _build_boundaries(text, span_set)
    preferred = sorted(set(
        tiers["paragraph"] + tiers["sentence"] + tiers["clause"] + tiers["whitespace"]
    ))
    length = len(text)
    clean_spans = []
    for raw_start, raw_end in header_spans:
        start = max(0, int(raw_start))
        end = min(length, int(raw_end))
        if end > start:
            clean_spans.append((start, end))
    clean_spans.sort()
    regions = []
    cursor = 0
    for start, end in clean_spans:
        if end <= cursor:
            continue
        if start > cursor:
            regions.append((cursor, start, False))
        regions.append((max(cursor, start), end, True))
        cursor = end
    if cursor < length:
        regions.append((cursor, length, False))
    if not regions:
        regions = [(0, length, False)]

    pieces = []
    for seg_start, seg_end, is_header_footer in regions:
        _chunk_region(text, seg_start, seg_end, target_size, overlap, span_set,
                      tiers, preferred, is_header_footer, sections, pieces)
    return pieces


# ---------------------------------------------------------------------------
# Optional offline OCR probe / execution
# ---------------------------------------------------------------------------

def probe_ocr_engine():
    """Report whether a local offline OCR engine is actually available."""
    tesseract = shutil.which("tesseract")
    if tesseract:
        return {
            "available": True,
            "engine": "tesseract",
            "reason": "检测到本机 tesseract 离线 OCR 引擎。",
        }
    ocrmypdf = shutil.which("ocrmypdf")
    if ocrmypdf:
        return {
            "available": True,
            "engine": "ocrmypdf",
            "reason": "检测到本机 ocrmypdf 离线 OCR 引擎。",
        }
    return {"available": False, "engine": None, "reason": NO_OCR_REASON}


def run_optional_ocr(pdf_path, page_number):
    """Best-effort optional offline OCR; never blocks core parsing when absent."""
    probe = probe_ocr_engine()
    if not probe["available"]:
        return {"available": False, "engine": None, "reason": NO_OCR_REASON}
    try:
        page_number = int(page_number)
    except (TypeError, ValueError):
        return {
            "available": False,
            "engine": probe["engine"],
            "reason": "页码须为从 1 开始的正整数。",
        }
    if page_number < 1:
        return {
            "available": False,
            "engine": probe["engine"],
            "reason": "页码须为从 1 开始的正整数。",
        }
    engine = probe["engine"]
    if engine == "tesseract":
        image_path = None
        try:
            with pymupdf.open(str(pdf_path)) as doc:
                if page_number > doc.page_count:
                    return {
                        "available": False,
                        "engine": engine,
                        "reason": "指定页码超出 PDF 页数。",
                    }
                pixmap = doc.load_page(page_number - 1).get_pixmap(dpi=200)
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
                    image_path = handle.name
                pixmap.save(image_path)
            binary = shutil.which("tesseract") or "tesseract"
            completed = subprocess.run(
                [binary, image_path, "stdout"],
                capture_output=True, text=True, timeout=60,
            )
            if completed.returncode != 0 and not (completed.stdout or "").strip():
                return {
                    "available": False,
                    "engine": engine,
                    "reason": "tesseract 执行失败：" + (completed.stderr or "").strip()[:200],
                }
            return {
                "available": True,
                "engine": engine,
                "pageNumber": page_number,
                "text": completed.stdout or "",
                "reason": "已使用本机 tesseract 执行离线 OCR。",
            }
        except Exception as exc:
            return {
                "available": False,
                "engine": engine,
                "reason": f"tesseract OCR 执行失败：{exc}",
            }
        finally:
            if image_path:
                Path(image_path).unlink(missing_ok=True)
    # ocrmypdf path
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            output_pdf = Path(tmpdir) / "ocr.pdf"
            binary = shutil.which("ocrmypdf") or "ocrmypdf"
            completed = subprocess.run(
                [binary, "--skip-text", "--pages", str(page_number),
                 str(pdf_path), str(output_pdf)],
                capture_output=True, text=True, timeout=180,
            )
            if completed.returncode != 0 or not output_pdf.exists():
                return {
                    "available": False,
                    "engine": engine,
                    "reason": "ocrmypdf 执行失败：" + (completed.stderr or "").strip()[:200],
                }
            with pymupdf.open(str(output_pdf)) as doc:
                text = doc.load_page(page_number - 1).get_text("text")
            return {
                "available": True,
                "engine": engine,
                "pageNumber": page_number,
                "text": text,
                "reason": "已使用本机 ocrmypdf 执行离线 OCR。",
            }
    except Exception as exc:
        return {
            "available": False,
            "engine": engine,
            "reason": f"ocrmypdf OCR 执行失败：{exc}",
        }


# ---------------------------------------------------------------------------
# Parse quality detection
# ---------------------------------------------------------------------------

def _normalize_pages_meta(pages_meta):
    if pages_meta is None:
        return []
    if isinstance(pages_meta, str):
        pages_meta = [pages_meta]
    pages = []
    for index, item in enumerate(pages_meta):
        if isinstance(item, str):
            pages.append({
                "pageNumber": index + 1,
                "text": item,
                "isBlank": not item.strip(),
                "hasImages": False,
                "ocrRequired": False,
                "layout": {},
                "blocks": None,
                "width": None,
                "height": None,
            })
            continue
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if text is None:
            text = item.get("textContent")
        if text is None:
            text = item.get("text_content")
        text = str(text or "")
        layout = item.get("layout")
        if not isinstance(layout, dict):
            layout = {}
        if "doubleColumn" in item and "doubleColumn" not in layout:
            layout = dict(layout)
            layout["doubleColumn"] = bool(item["doubleColumn"])
        if "double_column" in item and "doubleColumn" not in layout:
            layout = dict(layout)
            layout["doubleColumn"] = bool(item["double_column"])
        pages.append({
            "pageNumber": item.get("pageNumber") or item.get("page_number") or index + 1,
            "text": text,
            "isBlank": bool(item.get("isBlank", item.get("is_blank", not text.strip()))),
            "hasImages": bool(item.get("hasImages", item.get("has_images", False))),
            "ocrRequired": bool(item.get("ocrRequired", item.get("ocr_required", False))),
            "layout": layout,
            "blocks": item.get("blocks"),
            "width": item.get("width") or item.get("pageWidth") or layout.get("width"),
            "height": item.get("height") or item.get("pageHeight") or layout.get("height"),
        })
    return pages


def _detect_double_column(blocks, width, height=None):
    if not blocks or not width or width <= 0:
        return False
    left_x0s, left_x1s, right_x0s, right_x1s = [], [], [], []
    for block in blocks:
        if len(block) < 7:
            continue
        if block[6] != 0:
            continue
        try:
            text = str(block[4] or "").strip()
            x0, x1 = float(block[0]), float(block[2])
        except (TypeError, ValueError):
            continue
        if len(text) < 20:
            continue
        if x1 <= width * 0.52 and x0 < width * 0.50:
            left_x0s.append(x0)
            left_x1s.append(x1)
        elif x0 >= width * 0.48 and x1 > width * 0.50:
            right_x0s.append(x0)
            right_x1s.append(x1)
    if not left_x0s or not right_x0s:
        return False
    # Confined blocks on both sides of the page midline.
    if max(left_x1s) <= min(right_x0s) + width * 0.03:
        if len(left_x0s) >= 2 and len(right_x0s) >= 2:
            return True
        if len(left_x0s) + len(right_x0s) >= 2 and min(right_x0s) >= width * 0.45:
            return True
    return False


_HYPHENATION_RE = re.compile(r"[A-Za-z]{2,}-[ \t]*\r?\n[ \t]*[a-z]{2,}")
_TABLE_GAP_RE = re.compile(r"\S[ \t]{2,}\S")


def detect_parse_quality(pages_meta):
    """Heuristically grade PDF parsing quality without inventing any scores."""
    pages = _normalize_pages_meta(pages_meta)
    ocr = probe_ocr_engine()
    ocr_available = bool(ocr["available"])
    if not pages:
        return {
            "score": 0.0,
            "flags": ["no_pages"],
            "ocrEngineAvailable": ocr_available,
            "details": {"pageCount": 0},
        }
    texts = [page["text"] for page in pages]
    flags = []
    header_footer = detect_header_footer(texts)
    header_footer_pages = [
        page["pageNumber"]
        for page, info in zip(pages, header_footer)
        if info["headerLines"]
    ]
    if header_footer_pages:
        flags.append("header_footer")

    blank_pages = [
        page["pageNumber"]
        for page in pages
        if page["isBlank"] or not page["text"].strip()
    ]
    if blank_pages:
        flags.append("blank_pages")

    double_column_pages = []
    for page in pages:
        layout = page["layout"]
        if "doubleColumn" in layout:
            if layout["doubleColumn"]:
                double_column_pages.append(page["pageNumber"])
        elif page["blocks"] is not None and page["width"]:
            if _detect_double_column(page["blocks"], page["width"], page["height"]):
                double_column_pages.append(page["pageNumber"])
    if double_column_pages:
        flags.append("double_column")

    nonempty_pages = [page for page in pages if page["text"].strip()]
    useful_chars = sum(len(page["text"].strip()) for page in nonempty_pages)
    any_images = any(page["hasImages"] for page in pages)
    any_ocr_required = any(page["ocrRequired"] for page in pages)
    scanned_pages = [
        page["pageNumber"]
        for page in pages
        if page["hasImages"] and len(page["text"].strip()) < SCAN_TEXT_THRESHOLD
    ]
    scanned_document = bool(pages) and (
        (not nonempty_pages and any_images)
        or (useful_chars < SCAN_TEXT_THRESHOLD and (any_images or any_ocr_required))
        or (any_ocr_required and useful_chars < SCAN_TEXT_THRESHOLD)
    )
    if scanned_document:
        flags.append("scanned_pdf")

    # Line-end English hyphenation (e.g. "tempera-\nture").
    hyphenation_count = sum(len(_HYPHENATION_RE.findall(text)) for text in texts)
    if hyphenation_count:
        flags.append("hyphenation")

    # Excessively short/fragmented lines.
    abnormal_line_pages = []
    for page in pages:
        lines = [line.strip() for line in page["text"].splitlines() if line.strip()]
        if len(lines) < 6:
            continue
        average = sum(len(line) for line in lines) / len(lines)
        short_ratio = sum(1 for line in lines if len(line) < 15) / len(lines)
        if average < 20 or short_ratio >= 0.6:
            abnormal_line_pages.append(page["pageNumber"])
    if abnormal_line_pages:
        flags.append("abnormal_line_breaks")

    # Replacement characters / control characters / private-use garbage.
    garbled_chars = 0
    for text in texts:
        garbled_chars += text.count("\ufffd")
        for char in text:
            code = ord(char)
            if code < 32 and char not in "\n\r\t":
                garbled_chars += 1
            elif unicodedata.category(char) in ("Co", "Cs"):
                garbled_chars += 1
    if garbled_chars:
        flags.append("garbled_text")

    # Table-like text misalignment: aligned columns with multi-space gaps.
    table_like_lines = 0
    for text in texts:
        for line in text.splitlines():
            if not line.strip():
                continue
            if "\t" in line or _TABLE_GAP_RE.search(line):
                table_like_lines += 1
    if table_like_lines >= 2:
        flags.append("table_misalignment")

    # Repeated title: the first title-like line appearing on multiple pages.
    title_pages = {}
    for page in pages:
        records = _line_records_with_offsets(page["text"])
        title = None
        for record in records:
            line = record["text"]
            if (len(line) >= 8 and not _is_page_number_like(line)
                    and not _is_synthetic_marker(line)
                    and not _looks_like_running_line(line)):
                title = line
                break
        if title:
            key = " ".join(title.split())
            title_pages.setdefault(key, set()).add(page["pageNumber"])
    repeated_titles = [title for title, found in title_pages.items() if len(found) >= 2]
    if repeated_titles:
        flags.append("repeated_title")

    penalties = {
        "scanned_pdf": 0.35,
        "garbled_text": 0.30,
        "hyphenation": min(0.18, 0.06 + 0.02 * hyphenation_count),
        "abnormal_line_breaks": 0.12,
        "table_misalignment": 0.08,
        "repeated_title": 0.05,
        "double_column": 0.05,
        "header_footer": 0.03,
        "blank_pages": min(0.10, 0.03 * len(blank_pages)),
    }
    penalty = sum(penalties.get(flag, 0.0) for flag in flags)
    score = max(0.0, min(1.0, round(1.0 - penalty, 3)))
    details = {
        "pageCount": len(pages),
        "blankPages": blank_pages,
        "doubleColumnPages": double_column_pages,
        "headerFooterPages": header_footer_pages,
        "repeatedTitles": repeated_titles,
        "hyphenationCount": hyphenation_count,
        "abnormalLineBreakPages": abnormal_line_pages,
        "garbledCharCount": garbled_chars,
        "tableLikeLines": table_like_lines,
        "scannedPages": scanned_pages,
        "needsOcr": scanned_document,
        "ocrEngineAvailable": ocr_available,
        "ocrEngine": ocr["engine"],
    }
    return {
        "score": score,
        "flags": flags,
        "ocrEngineAvailable": ocr_available,
        "details": details,
    }


def safe_filename(filename):
    """Client filenames are display-only: strip any path, control chars and excess length."""
    name = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in "/\\")
    name = name.strip().lstrip(".").strip()
    name = name[:FILENAME_MAX].strip()
    return name or "document.pdf"


def _parse_pdf(content):
    """Extract per-physical-page text; raise contract ApiErrors for encrypted/corrupt PDFs."""
    try:
        doc = pymupdf.open(stream=content, filetype="pdf")
    except Exception:
        raise ApiError(422, "PDF 文件损坏或无法解析。", "PDF_CORRUPT") from None
    with doc:
        if doc.is_encrypted or doc.needs_pass:
            raise ApiError(422, "PDF 文件已加密，请解密后再上传。", "PDF_ENCRYPTED")
        if doc.page_count == 0:
            raise ApiError(422, "PDF 文件损坏或无法解析。", "PDF_CORRUPT")
        pages = []
        try:
            for index in range(doc.page_count):
                page = doc.load_page(index)
                text = page.get_text("text")
                blocks = page.get_text("blocks")
                width = float(page.rect.width)
                height = float(page.rect.height)
                pages.append({
                    "pageNumber": index + 1,
                    "text": text,
                    "charCount": len(text),
                    "isBlank": not text.strip(),
                    "hasImages": bool(page.get_images(full=True)),
                    "pageHash": sha256(text.encode("utf-8")).hexdigest(),
                    "layout": {
                        "doubleColumn": _detect_double_column(blocks, width, height),
                        "width": width,
                        "height": height,
                    },
                })
        except Exception:
            raise ApiError(422, "PDF 文件损坏或无法解析。", "PDF_CORRUPT") from None
    text_pages = [p for p in pages if not p["isBlank"]]
    useful_chars = sum(len(p["text"].strip()) for p in text_pages)
    any_images = any(p["hasImages"] for p in pages)
    needs_ocr = not text_pages or (useful_chars < SCAN_TEXT_THRESHOLD and any_images)
    for page in pages:
        page["ocrRequired"] = page["isBlank"] and page["hasImages"]
    fingerprint = sha256("".join(p["pageHash"] for p in pages).encode("utf-8")).hexdigest()
    return pages, needs_ocr, fingerprint


def _table_exists(db, name):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _table_columns(db, name):
    return {row[1] for row in db.execute(f"PRAGMA table_info({name})").fetchall()}


def _migrate_optional_columns(db):
    """Idempotently add P2.5 optional columns to legacy databases."""
    if _table_exists(db, "documents"):
        columns = _table_columns(db, "documents")
        if "parse_quality" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN parse_quality TEXT")
    if _table_exists(db, "document_chunks"):
        columns = _table_columns(db, "document_chunks")
        if "section" not in columns:
            db.execute("ALTER TABLE document_chunks ADD COLUMN section TEXT")
        if "is_header_footer" not in columns:
            db.execute(
                "ALTER TABLE document_chunks ADD COLUMN is_header_footer INTEGER NOT NULL DEFAULT 0"
            )


def _links(db, project_id, document_id):
    rows = db.execute("""
        SELECT screening_row_id, report_id FROM document_links
        WHERE project_id=? AND document_id=? ORDER BY created_at, rowid
    """, (project_id, document_id)).fetchall()
    return [{"screeningRowId": row["screening_row_id"], "reportId": row["report_id"]} for row in rows]


def _add_link(db, project_id, document_id, screening_row_id, report_id, timestamp):
    if screening_row_id is None:
        return
    db.execute("""
        INSERT INTO document_links (id, project_id, document_id, screening_row_id, report_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(project_id, document_id, screening_row_id) DO NOTHING
    """, (uuid4().hex, project_id, document_id, screening_row_id, report_id or "", timestamp))


def _parse_quality_for_row(db, row):
    raw = row["parse_quality"] if "parse_quality" in row.keys() else None
    if raw:
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
        except (TypeError, ValueError):
            pass
    pages = db.execute("""
        SELECT page_number, text_content, is_blank, ocr_required
        FROM document_pages WHERE document_id=? ORDER BY page_number
    """, (row["document_id"],)).fetchall()
    meta = [{
        "pageNumber": page["page_number"],
        "text": page["text_content"] or "",
        "isBlank": bool(page["is_blank"]),
        "ocrRequired": bool(page["ocr_required"]),
        "hasImages": bool(page["ocr_required"]),
    } for page in pages]
    if not meta and row["status"] == "needs_ocr":
        meta = [{
            "pageNumber": 1, "text": "", "isBlank": True,
            "ocrRequired": True, "hasImages": True,
        }]
    return detect_parse_quality(meta)


def _summary(db, row, *, deduplicated=False, http_status=200):
    document_id, project_id = row["document_id"], row["project_id"]
    blank = db.execute("""
        SELECT page_number FROM document_pages
        WHERE document_id=? AND is_blank=1 ORDER BY page_number
    """, (document_id,)).fetchall()
    chunk_count = db.execute(
        "SELECT count(*) FROM document_chunks WHERE document_id=?", (document_id,)
    ).fetchone()[0]
    return {
        "documentId": document_id, "projectId": project_id, "filename": row["filename"],
        "sha256": row["sha256"], "byteSize": row["byte_size"], "pageCount": row["page_count"],
        "status": row["status"], "ocrRequired": bool(row["ocr_required"]),
        "deduplicated": deduplicated, "blankPages": [r["page_number"] for r in blank],
        "chunkCount": chunk_count, "links": _links(db, project_id, document_id),
        "parseQuality": _parse_quality_for_row(db, row),
        "httpStatus": http_status,
    }


def _require_document(db, document_id, project_id):
    row = db.execute("SELECT * FROM documents WHERE document_id=?", (document_id,)).fetchone()
    if row is None:
        raise ApiError(404, "找不到该文档。", "DOCUMENT_NOT_FOUND")
    if row["project_id"] != project_id:
        raise ApiError(409, "该文档不属于当前项目。", "PROJECT_MISMATCH")
    return row


def _validate_link_ids(screening_row_id, report_id):
    if (not isinstance(screening_row_id, str) or not screening_row_id.strip()
            or len(screening_row_id) > ID_MAX):
        raise ApiError(400, "请提供有效的 screeningRowId。")
    if report_id is None:
        report_id = ""
    if not isinstance(report_id, str) or len(report_id) > ID_MAX:
        raise ApiError(400, "请提供有效的 reportId。")
    return screening_row_id, report_id


class DocumentStore:
    def __init__(self, db_path, storage_root, max_bytes=DEFAULT_MAX_BYTES):
        self.db_path = Path(db_path)
        self.storage_root = Path(storage_root)
        self.max_bytes = max_bytes
        self.storage_root.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            _migrate_optional_columns(db)

    def connect(self):
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def transaction(self, *, write=False):
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _controlled_path(self, relpath):
        root = self.storage_root.resolve()
        path = (self.storage_root / relpath).resolve()
        if not path.is_relative_to(root):
            raise ApiError(400, "文件路径不合法。", "INVALID_PDF")
        return path

    def upload_pdf(self, project_id, filename, content, *, screening_row_id=None,
                   report_id=None, content_type=None):
        require_id(project_id)
        if content_type not in ALLOWED_CONTENT_TYPES:
            raise ApiError(400, "仅支持 PDF 文件上传。", "INVALID_PDF")
        if not isinstance(content, (bytes, bytearray, memoryview)):
            raise ApiError(400, "请上传 PDF 二进制内容。", "INVALID_PDF")
        content = bytes(content)
        if not content:
            raise ApiError(400, "PDF 文件为空。", "INVALID_PDF")
        if len(content) > self.max_bytes:
            raise ApiError(413, f"PDF 文件超过 {self.max_bytes // (1024 * 1024)} MB 上限。", "PDF_TOO_LARGE")
        if not content.startswith(b"%PDF-"):
            raise ApiError(400, "文件不是有效的 PDF。", "INVALID_PDF")
        if screening_row_id is not None:
            screening_row_id, report_id = _validate_link_ids(screening_row_id, report_id)
        display_name = safe_filename(filename)
        digest = sha256(content).hexdigest()
        timestamp = now()

        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            existing = db.execute(
                "SELECT * FROM documents WHERE project_id=? AND sha256=?", (project_id, digest)
            ).fetchone()
        if existing is not None:
            with self.transaction(write=True) as db:
                row = _require_document(db, existing["document_id"], project_id)
                _add_link(db, project_id, row["document_id"], screening_row_id, report_id, now())
                return _summary(db, row, deduplicated=True, http_status=200)

        pages, needs_ocr, text_fingerprint = _parse_pdf(content)
        header_footer = detect_header_footer([page["text"] for page in pages])
        quality = detect_parse_quality(pages)
        quality_json = json.dumps(quality, ensure_ascii=False)
        document_id = uuid4().hex
        relpath = f"{project_id}/{document_id}.pdf"
        path = self._controlled_path(relpath)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        try:
            with self.transaction(write=True) as db:
                # A concurrent upload of identical bytes may have won the race.
                existing = db.execute(
                    "SELECT * FROM documents WHERE project_id=? AND sha256=?", (project_id, digest)
                ).fetchone()
                if existing is not None:
                    path.unlink(missing_ok=True)
                    _add_link(db, project_id, existing["document_id"], screening_row_id, report_id, now())
                    return _summary(db, existing, deduplicated=True, http_status=200)
                status = "needs_ocr" if needs_ocr else "parsed"
                db.execute("""
                    INSERT INTO documents
                    (document_id, project_id, sha256, filename, storage_relpath, mime_type,
                     byte_size, page_count, status, ocr_required, text_fingerprint,
                     parse_quality, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (document_id, project_id, digest, display_name, relpath, "application/pdf",
                      len(content), len(pages), status, int(needs_ocr), text_fingerprint,
                      quality_json, timestamp, timestamp))
                chunk_count = 0
                for page_index, page in enumerate(pages):
                    db.execute("""
                        INSERT INTO document_pages
                        (id, project_id, document_id, page_number, char_count, is_blank,
                         ocr_required, text_content, page_hash)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (uuid4().hex, project_id, document_id, page["pageNumber"], page["charCount"],
                          int(page["isBlank"]), int(page["ocrRequired"]), page["text"], page["pageHash"]))
                    if page["isBlank"]:
                        continue
                    info = header_footer[page_index]
                    header_spans = [(span["start"], span["end"]) for span in info["spans"]]
                    sections = detect_sections(page["text"])
                    for chunk_index, piece in enumerate(chunk_page_text(
                            page["text"], header_spans=header_spans, sections=sections)):
                        chunk_hash = sha256(piece["textContent"].encode("utf-8")).hexdigest()
                        chunk_id = sha256(
                            f"{document_id}:{page['pageNumber']}:{piece['charStart']}:"
                            f"{piece['charEnd']}:{chunk_hash}".encode("utf-8")
                        ).hexdigest()[:32]
                        db.execute("""
                            INSERT INTO document_chunks
                            (chunk_id, project_id, document_id, page_number, chunk_index,
                             char_start, char_end, text_content, chunk_hash, section,
                             is_header_footer, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (chunk_id, project_id, document_id, page["pageNumber"], chunk_index,
                              piece["charStart"], piece["charEnd"], piece["textContent"],
                              chunk_hash, piece.get("section"),
                              1 if piece.get("is_header_footer") else 0, timestamp))
                        chunk_count += 1
                _add_link(db, project_id, document_id, screening_row_id, report_id, timestamp)
                row = db.execute("SELECT * FROM documents WHERE document_id=?", (document_id,)).fetchone()
                result = _summary(db, row, deduplicated=False,
                                  http_status=200 if needs_ocr else 201)
                result["chunkCount"] = chunk_count
                return result
        except Exception:
            path.unlink(missing_ok=True)
            raise

    def list_documents(self, project_id):
        require_id(project_id)
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ApiError(404, "找不到该项目。")
            has_vectors = _table_exists(db, "knowledge_chunk_vectors")
            rows = db.execute("""
                SELECT * FROM documents WHERE project_id=? ORDER BY created_at DESC, rowid DESC
            """, (project_id,)).fetchall()
            result = []
            for row in rows:
                item = _summary(db, row)
                item.pop("httpStatus", None)
                item.pop("deduplicated", None)
                item["createdAt"] = row["created_at"]
                item["vectorCount"] = db.execute(
                    "SELECT count(*) FROM knowledge_chunk_vectors WHERE document_id=?",
                    (row["document_id"],),
                ).fetchone()[0] if has_vectors else 0
                result.append(item)
            return result

    def get_document(self, document_id, project_id):
        require_id(document_id)
        require_id(project_id)
        with self.transaction() as db:
            row = _require_document(db, document_id, project_id)
            result = _summary(db, row)
            result.pop("httpStatus", None)
            result.pop("deduplicated", None)
            result["textFingerprint"] = row["text_fingerprint"]
            result["mimeType"] = row["mime_type"]
            result["createdAt"] = row["created_at"]
            result["updatedAt"] = row["updated_at"]
            page_rows = db.execute("""
                SELECT * FROM document_pages WHERE document_id=? ORDER BY page_number
            """, (document_id,)).fetchall()
            header_footer = detect_header_footer([page["text_content"] or "" for page in page_rows])
            result["pages"] = []
            for page, info in zip(page_rows, header_footer):
                result["pages"].append({
                    "pageNumber": page["page_number"], "charCount": page["char_count"],
                    "isBlank": bool(page["is_blank"]), "ocrRequired": bool(page["ocr_required"]),
                    "pageHash": page["page_hash"],
                    "headerLines": list(info["headerLines"]),
                    "header_lines": list(info["headerLines"]),
                })
            return result

    def link_document(self, document_id, project_id, screening_row_id, report_id=""):
        require_id(document_id)
        require_id(project_id)
        screening_row_id, report_id = _validate_link_ids(screening_row_id, report_id)
        with self.transaction(write=True) as db:
            _require_document(db, document_id, project_id)
            _add_link(db, project_id, document_id, screening_row_id, report_id, now())
            return {"documentId": document_id, "projectId": project_id,
                    "screeningRowId": screening_row_id, "reportId": report_id,
                    "links": _links(db, project_id, document_id)}

    def unlink_document(self, document_id, project_id, screening_row_id):
        require_id(document_id)
        require_id(project_id)
        if not isinstance(screening_row_id, str) or not screening_row_id.strip():
            raise ApiError(400, "请提供有效的 screeningRowId。")
        with self.transaction(write=True) as db:
            _require_document(db, document_id, project_id)
            cursor = db.execute("""
                DELETE FROM document_links
                WHERE project_id=? AND document_id=? AND screening_row_id=?
            """, (project_id, document_id, screening_row_id))
            return {"documentId": document_id, "projectId": project_id,
                    "screeningRowId": screening_row_id, "removed": cursor.rowcount > 0,
                    "links": _links(db, project_id, document_id)}

    def delete_document(self, document_id, project_id):
        require_id(document_id)
        require_id(project_id)
        with self.transaction(write=True) as db:
            row = _require_document(db, document_id, project_id)
            relpath = row["storage_relpath"]
            for table in ("document_links", "document_pages", "document_chunks"):
                db.execute(f"DELETE FROM {table} WHERE project_id=? AND document_id=?",
                           (project_id, document_id))
            if _table_exists(db, "knowledge_chunk_vectors"):
                db.execute("DELETE FROM knowledge_chunk_vectors WHERE project_id=? AND document_id=?",
                           (project_id, document_id))
            db.execute("DELETE FROM documents WHERE project_id=? AND document_id=?",
                       (project_id, document_id))
            if _table_exists(db, "knowledge_index_state"):
                db.execute("""
                    UPDATE knowledge_index_state SET index_version=index_version+1, updated_at=?
                    WHERE project_id=?
                """, (now(), project_id))
        self._controlled_path(relpath).unlink(missing_ok=True)
        return {"documentId": document_id, "projectId": project_id, "deleted": True}

    def get_page(self, document_id, project_id, page_number):
        require_id(document_id)
        require_id(project_id)
        if type(page_number) is not int or page_number < 1:
            raise ApiError(400, "页码须为从 1 开始的正整数。")
        with self.transaction() as db:
            _require_document(db, document_id, project_id)
            page = db.execute("""
                SELECT * FROM document_pages WHERE document_id=? AND page_number=?
            """, (document_id, page_number)).fetchone()
            if page is None:
                raise ApiError(404, "找不到指定的物理页。", "PAGE_NOT_FOUND")
            page_rows = db.execute("""
                SELECT page_number, text_content FROM document_pages
                WHERE document_id=? ORDER BY page_number
            """, (document_id,)).fetchall()
            header_footer = detect_header_footer([row["text_content"] or "" for row in page_rows])
            info = None
            for row, hf in zip(page_rows, header_footer):
                if row["page_number"] == page_number:
                    info = hf
                    break
            info = info or {"headerLines": [], "header_lines": [], "spans": []}
            page_text = page["text_content"] or ""
            sections = detect_sections(page_text)
            header_spans = info["spans"]
            chunks = []
            for row in db.execute("""
                SELECT * FROM document_chunks WHERE document_id=? AND page_number=?
                ORDER BY chunk_index
            """, (document_id, page_number)):
                section = row["section"] if row["section"] is not None else _section_at(
                    sections, row["char_start"])
                is_hf = bool(row["is_header_footer"]) if "is_header_footer" in row.keys() else False
                if not is_hf:
                    for span in header_spans:
                        if row["char_start"] < span["end"] and row["char_end"] > span["start"]:
                            is_hf = True
                            break
                chunks.append({
                    "chunkId": row["chunk_id"], "chunkIndex": row["chunk_index"],
                    "charStart": row["char_start"], "charEnd": row["char_end"],
                    "textContent": row["text_content"], "chunkHash": row["chunk_hash"],
                    "section": section,
                    "is_header_footer": is_hf,
                    "isHeaderFooter": is_hf,
                })
            return {
                "documentId": document_id, "projectId": project_id,
                "pageNumber": page["page_number"], "charCount": page["char_count"],
                "isBlank": bool(page["is_blank"]), "ocrRequired": bool(page["ocr_required"]),
                "textContent": page_text, "pageHash": page["page_hash"],
                "headerLines": list(info["headerLines"]),
                "header_lines": list(info["headerLines"]),
                "sections": [{
                    "section": item["section"],
                    "charStart": item["start"],
                    "heading": item["heading"],
                } for item in sections],
                "chunks": chunks,
            }

    def get_file_path(self, document_id, project_id):
        require_id(document_id)
        require_id(project_id)
        with self.transaction() as db:
            row = _require_document(db, document_id, project_id)
        path = self._controlled_path(row["storage_relpath"])
        if not path.is_file():
            raise ApiError(404, "PDF 文件不存在或已被移除。", "DOCUMENT_NOT_FOUND")
        return path, row["filename"]
