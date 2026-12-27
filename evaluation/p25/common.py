#!/usr/bin/env python3
"""Shared utilities for P2.5 evaluation scripts.

All data is purely synthetic. No paid API calls are ever made.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FIXTURES_DIR = HERE / "fixtures"
DATASETS_DIR = HERE / "datasets"
REPORTS_DIR = HERE / "reports"
MANIFEST_PATH = FIXTURES_DIR / "fixtures_manifest.json"

WARNING = (
    "合成夹具小样本验证，不代表真实论文、临床或工程准确率；"
    "所有 PDF 与标准答案均为人工编写的合成测试数据。"
)

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# Fixture / dataset loading
# ---------------------------------------------------------------------------

def ensure_fixtures(fixtures_dir: Path = FIXTURES_DIR) -> dict:
    """Generate P2.5 fixtures if missing and return their manifest."""
    manifest_path = fixtures_dir / "fixtures_manifest.json"
    need_generate = not manifest_path.is_file()
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            need_generate = True
            manifest = {}
        for fixture in manifest.get("fixtures", []):
            if not (fixtures_dir / fixture["filename"]).is_file():
                need_generate = True
                break
    if need_generate:
        generator_path = fixtures_dir / "generate_p25_fixtures.py"
        spec = importlib.util.spec_from_file_location("generate_p25_fixtures", generator_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.generate(fixtures_dir)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return manifest


def load_queries(split: str = "all") -> list[dict]:
    """Load P2.5 queries for split in {dev, holdout, all}."""
    if split not in ("dev", "holdout", "all"):
        raise ValueError(f"invalid split: {split}")
    files = {
        "dev": [DATASETS_DIR / "dev_queries.json"],
        "holdout": [DATASETS_DIR / "holdout_queries.json"],
        "all": [DATASETS_DIR / "dev_queries.json", DATASETS_DIR / "holdout_queries.json"],
    }[split]
    queries: list[dict] = []
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("queries", data) if isinstance(data, dict) else data
        for item in items:
            if "query" not in item and "question" in item:
                item = {**item, "query": item["question"]}
            queries.append(item)
    return queries


def query_expected_pairs(query: dict) -> list[dict]:
    pairs = query.get("expectedPairs")
    if pairs:
        return list(pairs)
    docs = query.get("expectedDocs") or []
    pages = query.get("expectedPages") or []
    report_ids = query.get("expectedReportIds") or []
    result = []
    for i, doc in enumerate(docs):
        report_id = report_ids[i] if i < len(report_ids) else None
        for page in pages:
            result.append({"doc": doc, "reportId": report_id, "page": page})
    return result


# ---------------------------------------------------------------------------
# PDF text cache
# ---------------------------------------------------------------------------

class PDFTextCache:
    def __init__(self, fixtures_dir: Path = FIXTURES_DIR):
        self.fixtures_dir = Path(fixtures_dir)
        self._docs: dict[str, Any] = {}
        self._counts: dict[str, int] = {}

    def _open(self, doc_filename: str):
        if doc_filename not in self._docs:
            import pymupdf
            path = self.fixtures_dir / doc_filename
            self._docs[doc_filename] = pymupdf.open(path)
            self._counts[doc_filename] = self._docs[doc_filename].page_count
        return self._docs[doc_filename]

    def page_count(self, doc_filename: str) -> int:
        self._open(doc_filename)
        return self._counts[doc_filename]

    def page_text(self, doc_filename: str, page_number: int) -> str:
        if not doc_filename:
            return ""
        try:
            doc = self._open(doc_filename)
        except Exception:
            return ""
        if isinstance(page_number, bool) or not isinstance(page_number, int):
            return ""
        if not (1 <= page_number <= doc.page_count):
            return ""
        return doc[page_number - 1].get_text("text")

    def close(self) -> None:
        for doc in self._docs.values():
            try:
                doc.close()
            except Exception:
                pass
        self._docs.clear()
        self._counts.clear()


# ---------------------------------------------------------------------------
# Text / marker normalization
# ---------------------------------------------------------------------------

def norm_ws(text: Any) -> str:
    return " ".join(str(text or "").split())


def compact_ws(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


_UNICODE_REPLACEMENTS = {
    "％": "%",
    "℃": "°C",
    "µ": "μ",
    "²": "2",
    "³": "3",
    "¹": "1",
    "⁰": "0",
    "⁴": "4",
    "⁵": "5",
    "⁶": "6",
    "⁷": "7",
    "⁸": "8",
    "⁹": "9",
    "⁻": "-",
    "⁺": "+",
    "×": "x",
    "–": "-",
    "—": "-",
    "−": "-",
    "～": "~",
    "：": ":",
    "（": "(",
    "）": ")",
    "，": ",",
    "；": ";",
    "^": "",
}


def match_key(text: Any) -> str:
    """Aggressive canonical form for heuristic marker/numeric matching.

    Keeps CJK characters, lowercases Latin, normalizes common scientific
    typography (R² -> r2, ℃ -> °c, μ, superscript minus, dashes, ×) and
    removes all whitespace.
    """
    s = str(text or "")
    for old, new in _UNICODE_REPLACEMENTS.items():
        s = s.replace(old, new)
    s = s.lower()
    s = re.sub(r"\s+", "", s)
    return s


def contains_marker(text: Any, marker: Any) -> bool:
    key = match_key(marker)
    if not key:
        return False
    return key in match_key(text)


def find_markers(text: Any, markers: list[str]) -> dict:
    matched = []
    missing = []
    for marker in markers or []:
        if contains_marker(text, marker):
            matched.append(marker)
        else:
            missing.append(marker)
    return {
        "total": len(markers or []),
        "matched": matched,
        "missing": missing,
        "hitRate": (len(matched) / len(markers)) if markers else None,
    }


def locate_quote_on_page(page_text: str, quote: str) -> bool:
    """Two-level exact substring check (whitespace-normalized then compact)."""
    quote = str(quote or "")
    if not quote.strip():
        return False
    page_text = str(page_text or "")
    if norm_ws(quote) in norm_ws(page_text):
        return True
    return compact_ws(quote) in compact_ws(page_text)


# ---------------------------------------------------------------------------
# Scientific quantity / unit extraction (heuristic, for completeness metrics)
# ---------------------------------------------------------------------------

_SUP_DIGITS = "0-9⁰¹²³⁴⁵⁶⁷⁸⁹"
_NUM = rf"[±+\-]?\d+(?:\.\d+)?(?:\s*[x×]\s*10(?:\s*[⁻\-^]?\s*[{_SUP_DIGITS}]+)?)?"
_RANGE = rf"{_NUM}(?:\s*[–—\-~到至]\s*{_NUM})?"
_UNIT = (
    r"(?:\s*(?:%\s*FS(?:/℃)?|%FS|%|kPa|Pa|MPa|bar|°C|℃|V|mV/V/kPa|mW|μJ|µJ|"
    r"ms|KB|MB|Hz|kHz|minutes?|hours?|seconds?|s\b|K\b|Ω))?"
)
_QUANTITY_RE = re.compile(rf"(?P<raw>{_RANGE}){_UNIT}", re.IGNORECASE)

UNIT_PATTERN = re.compile(
    r"(%\s*FS(?:/℃)?|%FS|%|kPa|MPa|bar|Pa|°C|℃|V|mV/V/kPa|mW|μJ|µJ|"
    r"ms|KB|MB|Hz|kHz|minutes?|hours?|seconds?)",
    re.IGNORECASE,
)


def canonical_unit(unit: str) -> str:
    u = match_key(unit)
    aliases = {
        "%fs": "%fs",
        "%": "%",
        "°c": "°c",
        "kpa": "kpa",
        "pa": "pa",
        "mpa": "mpa",
        "bar": "bar",
        "v": "v",
        "mv/v/kpa": "mv/v/kpa",
        "mw": "mw",
        "μj": "μj",
        "ms": "ms",
        "kb": "kb",
        "mb": "mb",
        "hz": "hz",
        "khz": "khz",
        "minute": "minutes",
        "minutes": "minutes",
        "hour": "hours",
        "hours": "hours",
        "second": "seconds",
        "seconds": "seconds",
    }
    return aliases.get(u, u)


def extract_quantities(text: str) -> list[dict]:
    """Extract numeric expressions with optional trailing scientific units.

    Heuristic regex only; it is intentionally transparent and is never treated
    as a semantic parser. Used for numeric/unit completeness checks.
    """
    text = str(text or "")
    raw_text = text

    # Pre-process superscript powers like 10⁻³ into a regex-friendly token,
    # keeping original offsets irrelevant for evaluation.
    normalized = (
        raw_text.replace("⁻", "-")
        .replace("⁰", "0").replace("¹", "1").replace("²", "2").replace("³", "3")
        .replace("⁴", "4").replace("⁵", "5").replace("⁶", "6").replace("⁷", "7")
        .replace("⁸", "8").replace("⁹", "9")
    )
    quantities: list[dict] = []
    for match in _QUANTITY_RE.finditer(normalized):
        raw_value = match.group("raw")
        raw_full = match.group(0)
        # Skip numbers that are part of a reference id like R0001, or years
        # when clearly not quantities? Keep all numeric expressions; transparency
        # matters more than perfection for this heuristic.
        trailing = raw_full[len(raw_value):].strip()
        unit = ""
        if trailing:
            um = UNIT_PATTERN.search(trailing)
            if um:
                unit = um.group(1)
        value_core = raw_value
        # Strip leading sign for core comparison but keep sign in raw.
        quantities.append({
            "raw": raw_full.strip(),
            "valueText": value_core.strip(),
            "unit": unit,
            "unitCanonical": canonical_unit(unit) if unit else "",
        })
    return quantities


def verify_quantities_in_text(quantities: list[dict], evidence_text: str) -> dict:
    """Check extracted numeric expressions (value + optional unit) in evidence."""
    evidence_key = match_key(evidence_text)
    total = len(quantities)
    value_found = 0
    unit_total = 0
    unit_found = 0
    missing: list[dict] = []
    missing_units: list[dict] = []
    for quantity in quantities:
        value = quantity["valueText"]
        # Use the digits/power part for lookup to avoid sign/spacing variants.
        value_key = match_key(value)
        has_value = bool(value_key) and value_key.lstrip("+-") in evidence_key
        if has_value:
            value_found += 1
        else:
            missing.append(quantity)
        unit = quantity.get("unit") or ""
        if unit:
            unit_total += 1
            unit_key = match_key(unit)
            # Accept °C / ℃ and μJ / µJ normalization via match_key.
            if unit_key and unit_key in evidence_key:
                unit_found += 1
            else:
                missing_units.append(quantity)
    return {
        "total": total,
        "valueFound": value_found,
        "valueCompleteness": (value_found / total) if total else None,
        "unitTotal": unit_total,
        "unitFound": unit_found,
        "unitCompleteness": (unit_found / unit_total) if unit_total else None,
        "missing": missing,
        "missingUnits": missing_units,
    }


def unit_preservation_from_evidence(answer_text: str, evidence_text: str) -> dict:
    """For numbers in the answer that also appear in evidence with a unit,
    check whether the answer keeps a unit."""
    evidence_quantities = extract_quantities(evidence_text)
    answer_quantities = extract_quantities(answer_text)
    answer_by_value: dict[str, list[dict]] = {}
    for q in answer_quantities:
        key = match_key(q["valueText"]).lstrip("+-")
        answer_by_value.setdefault(key, []).append(q)
    checked = 0
    preserved = 0
    missing_units: list[dict] = []
    for source in evidence_quantities:
        if not source.get("unit"):
            continue
        key = match_key(source["valueText"]).lstrip("+-")
        if not key or key not in answer_by_value:
            continue
        checked += 1
        candidates = answer_by_value[key]
        if any(q.get("unit") for q in candidates):
            preserved += 1
        else:
            missing_units.append(source)
    return {
        "checked": checked,
        "preserved": preserved,
        "rate": (preserved / checked) if checked else None,
        "missingUnits": missing_units,
    }


# ---------------------------------------------------------------------------
# Claim splitting / heuristic support
# ---------------------------------------------------------------------------

_PREAMBLE_PATTERNS = [
    re.compile(r"^根据当前项目已索引原文[，,].*?[:：]\s*"),
    re.compile(r"^以下为.*?摘录.*?[:：]\s*"),
]
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])\s*|\n+")


def split_claims(answer_text: str, structured_claims: Any = None) -> list[dict]:
    """Return claim units from structured ``claims`` or heuristically split answer.

    For extractive answers each cited quote line is kept as one claim.
    """
    claims: list[dict] = []
    if isinstance(structured_claims, list):
        for item in structured_claims:
            if isinstance(item, str) and item.strip():
                claims.append({"text": item.strip(), "source": "structured_claim"})
            elif isinstance(item, dict):
                text = str(item.get("text") or item.get("claim") or "").strip()
                if text:
                    claims.append({
                        "text": text,
                        "source": "structured_claim",
                        "evidenceIds": item.get("evidenceIds") or item.get("evidence_ids") or [],
                        "supported": item.get("supported"),
                    })
        if claims:
            return claims
    text = str(answer_text or "").strip()
    if not text:
        return []
    for pattern in _PREAMBLE_PATTERNS:
        text = pattern.sub("", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        cleaned = re.sub(r"^\s*(?:[-*•·]|\d+[.)、])\s*", "", line).strip()
        # Strip trailing/extractive citation labels such as [R2501·第2页] so
        # numeric checks do not treat report ids / page numbers as claims.
        cleaned = re.sub(r"\s*\[[^\]]{0,100}\]\s*$", "", cleaned).strip()
        if not cleaned:
            continue
        # Extractive quote lines: keep the whole cited line as one claim.
        if "“" in cleaned and "”" in cleaned:
            claims.append({"text": cleaned, "source": "answer_line"})
            continue
        if len(cleaned) <= 80:
            claims.append({"text": cleaned, "source": "answer_line"})
            continue
        parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p and p.strip()]
        if not parts:
            parts = [cleaned]
        for part in parts:
            if len(part) >= 4:
                claims.append({"text": part, "source": "answer_sentence"})
    return claims


_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "which", "what", "how", "why", "into", "using", "used", "have", "has",
    "not", "but", "can", "may", "its", "their", "our", "you", "your", "they",
    "also", "only", "than", "then", "when", "where", "there", "these", "those",
    "which", "about", "between", "under", "after", "before", "over", "more",
    "less", "most", "such", "some", "any", "all", "each", "both", "other",
    "paper", "study", "report", "figure", "table", "section",
}


def content_tokens(text: str) -> list[str]:
    """Heuristic lexical tokens: English words len>=3 + CJK character bigrams."""
    text = str(text or "")
    tokens: list[str] = []
    for word in re.findall(r"[A-Za-z][A-Za-z0-9\-_]+", text):
        word = word.lower()
        if len(word) >= 3 and word not in _STOPWORDS:
            tokens.append(word)
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", text)
    for run in cjk_runs:
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i:i + 2])
    return tokens


def claim_evidence_support(claim_text: str, evidence_text: str) -> dict:
    """Heuristic claim-evidence support: lexical overlap + numeric verification.

    This is a surface-level check, NOT semantic entailment.
    """
    claim_text = str(claim_text or "")
    evidence_text = str(evidence_text or "")
    if not claim_text.strip():
        return {
            "supported": False, "lexicalCoverage": 0.0,
            "numericCompleteness": None, "missingQuantities": [],
            "exactSubstring": False,
        }
    claim_key = compact_ws(match_key(claim_text))
    evidence_key = compact_ws(match_key(evidence_text))
    exact_substring = bool(len(claim_key) >= 8 and claim_key in evidence_key)

    tokens = content_tokens(claim_text)
    evidence_tokens = set(content_tokens(evidence_text))
    if tokens:
        matched = sum(1 for token in tokens if token in evidence_tokens)
        lexical_coverage = matched / len(tokens)
    else:
        lexical_coverage = 1.0 if exact_substring else 0.0

    quantities = extract_quantities(claim_text)
    numeric_check = verify_quantities_in_text(quantities, evidence_text)
    numeric_values_ok = (
        numeric_check["valueCompleteness"] is None
        or numeric_check["valueCompleteness"] >= 0.999
    )
    supported = bool(
        (exact_substring or lexical_coverage >= 0.55)
        and numeric_values_ok
    )
    return {
        "supported": supported,
        "lexicalCoverage": round(lexical_coverage, 4),
        "numericCompleteness": numeric_check["valueCompleteness"],
        "unitCompleteness": numeric_check["unitCompleteness"],
        "missingQuantities": numeric_check["missing"],
        "missingUnits": numeric_check["missingUnits"],
        "exactSubstring": exact_substring,
        "tokenCount": len(tokens),
    }


# ---------------------------------------------------------------------------
# Statistics / memory
# ---------------------------------------------------------------------------

def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    vals = sorted(float(v) for v in values)
    if len(vals) == 1:
        return round(vals[0], 3)
    k = (len(vals) - 1) * (p / 100.0)
    lower = math.floor(k)
    upper = math.ceil(k)
    if lower == upper:
        return round(vals[int(k)], 3)
    fraction = k - lower
    result = vals[lower] * (1 - fraction) + vals[upper] * fraction
    return round(result, 3)


def latency_summary(values: list[float]) -> dict:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not clean:
        return {
            "count": 0, "meanMs": None, "minMs": None,
            "p50Ms": None, "p95Ms": None, "maxMs": None,
        }
    return {
        "count": len(clean),
        "meanMs": round(sum(clean) / len(clean), 3),
        "minMs": round(min(clean), 3),
        "p50Ms": percentile(clean, 50),
        "p95Ms": percentile(clean, 95),
        "maxMs": round(max(clean), 3),
    }


def safe_rate(numerator: int, denominator: int) -> dict:
    return {
        "numerator": int(numerator),
        "denominator": int(denominator),
        "value": (numerator / denominator) if denominator else None,
    }


def rss_snapshot() -> dict:
    """Current RSS and process peak RSS in MiB (honest best effort)."""
    result: dict[str, Any] = {
        "rssMb": None, "peakRssMb": None, "source": "unavailable",
    }
    try:
        import resource
        peak_raw = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        # macOS reports bytes, Linux reports KiB.
        if sys.platform == "darwin":
            result["peakRssMb"] = round(peak_raw / (1024 * 1024), 2)
        else:
            result["peakRssMb"] = round(peak_raw / 1024, 2)
        result["source"] = "resource+psutil" if importlib.util.find_spec("psutil") else "resource"
    except Exception as exc:
        result["resourceError"] = f"{type(exc).__name__}: {exc}"
    try:
        import psutil  # type: ignore
        process = psutil.Process(os.getpid())
        info = process.memory_info()
        result["rssMb"] = round(info.rss / (1024 * 1024), 2)
        result["source"] = "psutil+resource"
    except Exception as exc:
        result["psutilError"] = f"{type(exc).__name__}: {exc}"
    return result


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def timestamp_tag() -> str:
    import time
    return time.strftime("%Y%m%d_%H%M%S")
