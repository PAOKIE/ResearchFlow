#!/usr/bin/env python3
"""Shared helpers for the ResearchFlow P3 extraction evaluation scripts.

Design goals:
- stdlib + PyMuPDF only (no network, no paid LLM calls)
- tolerant normalization of prediction payloads from B/C/D services
- strict provenance: predictionSource must be rule/mock/live/human
- ground-truth quote/page verification against the real synthetic PDFs
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
FIXTURES_DIR = HERE / "fixtures"
DATASETS_DIR = HERE / "datasets"
REPORTS_DIR = HERE / "reports"
PREDICTIONS_DIR = HERE / "predictions"
GROUND_TRUTH_PATH = DATASETS_DIR / "p3_ground_truth.json"
MANIFEST_PATH = FIXTURES_DIR / "fixtures_manifest.json"

ALLOWED_SOURCE_TYPES = ("rule", "mock", "live", "human")
MISSING_STATUSES = ("not_reported", "not_applicable", "uncertain", "conflicting")
STATUS_VALUES = ("reported", "not_reported", "not_applicable", "uncertain", "conflicting", "unknown")
COMPARABILITY_VALUES = ("comparable", "partially_comparable", "not_comparable", "insufficient_information")

# ---------------------------------------------------------------------------
# Text / PDF helpers
# ---------------------------------------------------------------------------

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


def norm_ws(text: Any) -> str:
    return " ".join(str(text or "").split())


def compact_ws(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def match_key(text: Any) -> str:
    s = str(text or "")
    for old, new in _UNICODE_REPLACEMENTS.items():
        s = s.replace(old, new)
    return re.sub(r"\s+", "", s.lower())


def locate_quote_on_page(page_text: str, quote: str) -> bool:
    """Exact page grounding check with whitespace/typography normalization.

    Supports ellipsis-delimited quotes ("..."/"…") by requiring all non-empty
    fragments to appear in order on the page. Never fuzzy-matches unrelated
    numbers or paraphrases.
    """
    quote = str(quote or "")
    page_text = str(page_text or "")
    if not quote.strip() or not page_text.strip():
        return False
    if norm_ws(quote) in norm_ws(page_text):
        return True
    if compact_ws(quote) in compact_ws(page_text):
        return True
    parts = [p for p in re.split(r"\.\.\.|…", quote) if p.strip()]
    if len(parts) >= 2:
        comp_page = match_key(page_text)
        cursor = 0
        for part in parts:
            needle = match_key(part)
            if not needle:
                continue
            idx = comp_page.find(needle, cursor)
            if idx < 0:
                return False
            cursor = idx + len(needle)
        return True
    return False


class PDFTextCache:
    """Lazy PyMuPDF text cache keyed by fixture filename."""

    def __init__(self, fixtures_dir: Path | str = FIXTURES_DIR):
        self.fixtures_dir = Path(fixtures_dir)
        self._docs: dict[str, Any] = {}
        self._page_texts: dict[tuple[str, int], str] = {}
        self._page_counts: dict[str, int] = {}

    def _open(self, doc_filename: str):
        if doc_filename in self._docs:
            return self._docs[doc_filename]
        path = self.fixtures_dir / str(doc_filename)
        if not path.is_file():
            raise FileNotFoundError(str(path))
        import pymupdf  # local import keeps module import cheap
        doc = pymupdf.open(path)
        self._docs[doc_filename] = doc
        self._page_counts[doc_filename] = doc.page_count
        return doc

    def page_count(self, doc_filename: str) -> int:
        if doc_filename in self._page_counts:
            return self._page_counts[doc_filename]
        doc = self._open(doc_filename)
        return doc.page_count

    def page_text(self, doc_filename: str, page_number: Any) -> str:
        try:
            page = int(page_number)
        except (TypeError, ValueError):
            return ""
        if page < 1:
            return ""
        key = (str(doc_filename), page)
        if key in self._page_texts:
            return self._page_texts[key]
        try:
            doc = self._open(doc_filename)
        except Exception:
            self._page_texts[key] = ""
            return ""
        if page > doc.page_count:
            self._page_texts[key] = ""
            return ""
        text = " ".join(doc[page - 1].get_text("text").split())
        self._page_texts[key] = text
        return text

    def quote_found_elsewhere(self, doc_filename: str, page_number: Any, quote: str) -> bool:
        try:
            total = self.page_count(doc_filename)
        except Exception:
            return False
        try:
            cited = int(page_number)
        except (TypeError, ValueError):
            cited = -1
        for page in range(1, total + 1):
            if page == cited:
                continue
            if locate_quote_on_page(self.page_text(doc_filename, page), quote):
                return True
        return False

    def close(self) -> None:
        for doc in self._docs.values():
            try:
                doc.close()
            except Exception:
                pass
        self._docs.clear()
        self._page_texts.clear()
        self._page_counts.clear()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


# ---------------------------------------------------------------------------
# Number / unit normalization
# ---------------------------------------------------------------------------

_SUP_TO_DIGIT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")


def _clean_numeric_text(text: Any) -> str:
    s = str(text or "")
    s = s.replace("，", ",").replace("−", "-").replace("–", "-").replace("—", "-")
    s = s.replace("µ", "μ")
    # remove metric labels that contain digits (R² / R2 / CO2 etc.)
    s = re.sub(r"R\s*[²2]\s*=?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bC\s*=", " ", s)
    # Do NOT split on "=" globally: quotes such as "±0.03 Pa (k=2)" or
    # "RMSE = 0.18% FS, MAE = 0.14% FS" contain values on both sides. Known
    # digit-bearing labels (R², C=) are stripped above, so the first numeric
    # token is the intended value for label-prefixed strings.
    return s


def parse_number(value: Any) -> float | None:
    """Parse a single number, including ±, scientific notation and superscripts."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if math.isfinite(val) else None
    if value is None:
        return None
    s = _clean_numeric_text(value).strip()
    if not s:
        return None
    # scientific notation: mantissa x 10^exp (ASCII or superscripts)
    sci = re.search(
        r"([+-]?\d+(?:\.\d+)?)\s*(?:[xX×]\s*10)\s*(?:\^?\s*([+-]?\d+)|([⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))",
        s,
    )
    if sci:
        mantissa = float(sci.group(1))
        exp_raw = sci.group(2)
        if exp_raw is None:
            exp_raw = sci.group(3).translate(_SUP_TO_DIGIT)
        try:
            return mantissa * (10.0 ** int(exp_raw))
        except (TypeError, ValueError):
            pass
    # scientific ASCII e-notation
    sci2 = re.search(r"([+-]?\d+(?:\.\d+)?)[eE]([+-]?\d+)", s)
    if sci2:
        return float(sci2.group(1)) * (10.0 ** int(sci2.group(2)))
    # handle ± / +/- : default to first number (usually tolerance value)
    cleaned = s.replace(",", "")
    m = re.search(r"[+-]?\d+(?:\.\d+)?", cleaned)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def all_numbers(text: Any) -> list[float]:
    """Extract all numbers (including signed/± and scientific) from a text."""
    s = _clean_numeric_text(text)
    s = s.replace("±", " ").replace("+/-", " ")
    # replace scientific forms by their evaluated value strings first
    def sci_repl(match: re.Match) -> str:
        mantissa = float(match.group(1))
        exp_raw = match.group(2)
        if exp_raw is None:
            exp_raw = match.group(3).translate(_SUP_TO_DIGIT)
        try:
            return str(mantissa * (10.0 ** int(exp_raw)))
        except Exception:
            return match.group(0)

    s = re.sub(
        r"([+-]?\d+(?:\.\d+)?)\s*(?:[xX×]\s*10)\s*(?:\^?\s*([+-]?\d+)|([⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))",
        sci_repl,
        s,
    )
    s = s.replace(",", "")
    out = []
    # A sign is only a minus when not directly preceded by a digit/dot, so
    # "0.5-2.5" yields [0.5, 2.5] while "-40 °C" yields [-40.0].
    pattern = r"(?<![\d.])[+-]?\d+(?:\.\d+)?|(?<![\d.])-\d+(?:\.\d+)?"
    for m in re.finditer(r"(?<![\d.])[+-]?\d+(?:\.\d+)?", s):
        try:
            out.append(float(m.group(0)))
        except ValueError:
            pass
    return out


def numbers_close(a: Any, b: Any, *, rel_tol: float = 0.005, abs_tol: float = 1e-9) -> bool:
    try:
        x = float(a)
        y = float(b)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(x) and math.isfinite(y)):
        return False
    return abs(x - y) <= max(abs_tol, rel_tol * max(abs(x), abs(y)))


def parse_range(value: Any) -> tuple[float, float] | None:
    """Parse a range like '-40 °C 至 85 °C', '0–100 kPa', '0.2–5.0 kPa'."""
    if isinstance(value, dict):
        lo = parse_number(value.get("min", value.get("lower")))
        hi = parse_number(value.get("max", value.get("upper")))
        if lo is not None and hi is not None:
            return lo, hi
        return None
    s = str(value or "")
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", s.strip()):
        return None
    s = s.replace("−", "-").replace("—", "-").replace("–", "-").replace("～", "~")
    s = s.replace(" to ", " ~ ").replace("至", "~").replace("到", "~")
    # pattern: number + optional unit/space + delimiter ~ / - / ~ + number
    pat = re.compile(
        r"([+-]?\d+(?:\.\d+)?)\s*(?:°C|℃|kPa|Pa|mbar|psi|Hz|kHz|V|s|ms|%FS|%)?\s*"
        r"(?:~|-)\s*"
        r"([+-]?\d+(?:\.\d+)?)"
    )
    # avoid matching "25 °C ± 0.5 °C" etc.; ± not in delimiters
    for m in pat.finditer(s):
        # skip if the delimiter is a minus sign attached to the second number
        # in a context like "-20 -30"? Rare; range parsing accepts.
        try:
            lo = float(m.group(1))
            hi = float(m.group(2))
        except ValueError:
            continue
        return lo, hi
    return None


_UNIT_ALIAS_GROUPS: dict[str, list[str]] = {
    "%FS": ["%fs", "percentfs", "%fullscale", "%full-scale"],
    "%": ["%", "percent", "percentage"],
    "kPa": ["kpa"],
    "Pa": ["pa"],
    "MPa": ["mpa"],
    "mbar": ["mbar", "millibar", "millibars"],
    "bar": ["bar"],
    "psi": ["psi"],
    "°C": ["°c", "celsius", "°celsius", "摄氏度"],
    "Hz": ["hz"],
    "kHz": ["khz"],
    "ms": ["ms", "millisecond", "milliseconds", "毫秒"],
    "s": ["s", "sec", "second", "seconds", "秒"],
    "μs": ["μs", "us", "microsecond", "microseconds", "微秒"],
    "mW": ["mw", "milliwatt", "milliwatts", "毫瓦"],
    "μW": ["μw", "uw", "microwatt", "microwatts", "微瓦"],
    "mJ": ["mj", "millijoule", "millijoules"],
    "μJ": ["μj", "uj", "microjoule", "microjoules", "微焦"],
    "J": ["j", "joule", "joules"],
    "KB": ["kb", "kib", "千字节"],
    "MB": ["mb", "mib", "兆字节"],
    "GB": ["gb"],
    "days": ["days", "day", "天"],
    "分钟": ["分钟", "min", "minute", "minutes"],
    "小时": ["小时", "h", "hr", "hour", "hours"],
    "epochs": ["轮", "epoch", "epochs", "轮次"],
    "samples": ["个样本", "样本", "samples", "sample"],
    "parameters": ["个参数", "parameters", "parameter", "params", "参数量"],
    "centers": ["centers", "center", "中心", "个中心"],
    "points": ["points", "point", "pressure points", "点"],
    "cycles": ["cycles", "cycle", "次", "循环"],
    "个": ["个", "个神经元", "神经元", "neuron", "neurons", "个温度点", "temperature points",
          "个时间样本", "温度点", "个批次", "batches", "batch", "台", "device", "devices", "个器件"],
    "次/小时": ["次/小时", "per hour", "acquisitions per hour", "acquisitions/hour", "/h", "perhour"],
}

_UNIT_ALIAS_LOOKUP: dict[str, str] = {}
for _canon, _aliases in _UNIT_ALIAS_GROUPS.items():
    _UNIT_ALIAS_LOOKUP[match_key(_canon)] = _canon
    for _alias in _aliases:
        _UNIT_ALIAS_LOOKUP.setdefault(match_key(_alias), _canon)


def canonical_unit(unit: Any) -> str:
    if unit is None:
        return ""
    raw = str(unit).strip()
    if not raw or raw in ("-", "—", "none", "null", "N/A", "n/a", "1", "unitless", "dimensionless"):
        return ""
    # normalize special combinations before alias lookup
    normalized = raw.replace("％", "%").replace("µ", "μ")
    normalized = re.sub(r"%\s*FS(?:/°?C)?", "%FS", normalized, flags=re.IGNORECASE)
    key = match_key(normalized)
    if key in _UNIT_ALIAS_LOOKUP:
        return _UNIT_ALIAS_LOOKUP[key]
    # e.g. mV/V/psi or mV/V/kPa keep as-is normalized
    if key.endswith("fs") and "%" in key:
        return "%FS"
    return normalized.strip()


def unit_matches(pred_unit: Any, gt_unit: Any) -> bool:
    return canonical_unit(pred_unit) == canonical_unit(gt_unit)


_SAMPLE_METRICS = {
    "calibration_samples", "test_samples", "total_samples", "simulation_samples",
    "time_samples", "calibration_sample_count", "test_sample_count", "total_sample_count",
    "simulation_sample_count", "time_sample_count",
}


def unit_matches_field(pred_unit: Any, gt_field: dict) -> bool:
    pred_c = canonical_unit(pred_unit)
    gt_c = canonical_unit(gt_field.get("unit"))
    if pred_c == gt_c:
        return True
    metric = _norm_key(gt_field.get("metricName"))
    if metric in _SAMPLE_METRICS and pred_c in ("samples", "个") and gt_c in ("samples", "个"):
        return True
    return False


# ---------------------------------------------------------------------------
# JSON / dataset helpers
# ---------------------------------------------------------------------------

def read_json(path: Path | str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path: Path | str, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_ground_truth(path: Path | str | None = None) -> dict:
    p = Path(path) if path else GROUND_TRUTH_PATH
    if not p.is_file():
        raise FileNotFoundError(f"ground truth not found: {p}")
    gt = read_json(p)
    if not isinstance(gt, dict) or not isinstance(gt.get("documents"), list):
        raise ValueError(f"invalid p3 ground truth schema: {p}")
    return gt


def rate(numerator: int | float | None, denominator: int | float | None, *, note: str = "") -> dict:
    if not denominator:
        return {"value": None, "numerator": numerator if numerator is not None else 0,
                "denominator": denominator or 0, "note": note}
    value = round(float(numerator) / float(denominator), 6)
    return {"value": value, "numerator": numerator, "denominator": denominator, "note": note}


def mean_or_none(values: list[float]) -> float | None:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 6)


# ---------------------------------------------------------------------------
# Prediction payload normalization
# ---------------------------------------------------------------------------

def normalize_status(raw: Any, *, has_value: bool = False) -> str:
    if raw is None:
        return "reported" if has_value else "unknown"
    key = match_key(raw).replace("_", "").replace("-", "")
    mapping = {
        "reported": "reported", "extracted": "reported", "found": "reported",
        "ok": "reported", "success": "reported", "present": "reported",
        "notreported": "not_reported", "missing": "not_reported", "absent": "not_reported",
        "notfound": "not_reported", "none": "not_reported", "unknownvalue": "not_reported",
        "notapplicable": "not_applicable", "na": "not_applicable", "n/a": "not_applicable",
        "notapplicablefield": "not_applicable",
        "uncertain": "uncertain", "lowconfidence": "uncertain", "needsreview": "uncertain",
        "needsocr": "uncertain", "ocrrequired": "uncertain", "unreadable": "uncertain",
        "conflicting": "conflicting", "conflict": "conflicting", "contradictory": "conflicting",
    }
    return mapping.get(key, "unknown")


def _normalize_source_type(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        raw = raw.get("type") or raw.get("predictionSource") or raw.get("sourceType") or raw.get("source")
    key = str(raw or "").strip().lower()
    if key in ALLOWED_SOURCE_TYPES:
        return key
    if key in ("extractive", "local", "deterministic", "heuristic", "rule_based", "rulebased"):
        return "rule"
    if key in ("llm", "api", "external", "live_llm", "paid"):
        return "live"
    if key in ("manual", "human_review", "humanreview"):
        return "human"
    if key in ("synthetic", "selftest", "self_test", "selftest_mock"):
        return "mock"
    return "unknown"


def _as_mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _first_present(data: dict, keys: list[str], default=None):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _normalize_conversions(raw_field: dict) -> list[dict]:
    conversions: list[dict] = []
    raw = _first_present(
        raw_field,
        ["conversions", "convertedValues", "converted", "conversion", "canonicalConversion"],
        default=None,
    )
    if isinstance(raw, dict):
        raw = [raw]
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            unit = _first_present(item, ["targetUnit", "unit", "toUnit", "convertedUnit", "canonicalUnit"])
            value = _first_present(item, ["value", "convertedValue", "numericValue", "result", "amount"])
            if unit is None and value is None:
                continue
            conversions.append({
                "targetUnit": unit,
                "value": parse_number(value),
                "rawValue": value,
                "note": item.get("note") or item.get("method"),
            })
    # single canonical fields
    cu = _first_present(raw_field, ["canonicalUnit", "convertedUnit", "targetUnit"])
    cv = _first_present(raw_field, ["canonicalValue", "convertedValue", "conversionValue"])
    if cu is not None and cv is not None:
        conversions.append({
            "targetUnit": cu,
            "value": parse_number(cv),
            "rawValue": cv,
            "note": "canonicalValue/canonicalUnit",
        })
    return conversions


def _normalize_range(raw_field: dict) -> dict | None:
    raw = _first_present(raw_field, ["range", "valueRange", "value_range", "bounds"])
    if isinstance(raw, dict):
        lo = parse_number(_first_present(raw, ["min", "lower", "low", "from", "start"]))
        hi = parse_number(_first_present(raw, ["max", "upper", "high", "to", "end"]))
        if lo is not None and hi is not None:
            unit = _first_present(raw, ["unit", "units"])
            return {"min": lo, "max": hi, "unit": unit}
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        lo, hi = parse_number(raw[0]), parse_number(raw[1])
        if lo is not None and hi is not None:
            return {"min": lo, "max": hi, "unit": raw_field.get("unit")}
    value = _first_present(raw_field, ["value", "rawValue", "extractedValue", "text"])
    if isinstance(value, str) and re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", value.strip()):
        return None
    parsed = parse_range(value)
    if parsed:
        return {"min": parsed[0], "max": parsed[1], "unit": raw_field.get("unit")}
    return None


def normalize_field(raw: Any, *, document: str | None = None) -> dict:
    data = _as_mapping(raw) if isinstance(raw, dict) else {"value": raw}
    field_key = _first_present(
        data,
        ["fieldKey", "field_key", "key", "name", "fieldName", "metric", "metricName", "field"],
    )
    value = _first_present(data, ["value", "rawValue", "extractedValue", "answer", "text"])
    numeric = _first_present(data, ["numericValue", "numeric_value", "number", "numeric"])
    if numeric is None and value is not None:
        numeric = parse_number(value)
    else:
        numeric = parse_number(numeric)
    evidence = data.get("evidence")
    ev = _as_mapping(evidence) if isinstance(evidence, dict) else {}
    quote = _first_present(
        data,
        ["evidenceQuote", "quote", "sourceQuote", "citationQuote", "evidenceText", "citation"],
    )
    if quote is None:
        quote = _first_present(ev, ["quote", "text", "content", "snippet"])
    page = _first_present(data, ["page", "pageNumber", "page_number", "physicalPage", "evidencePage"])
    if page is None:
        page = _first_present(ev, ["page", "pageNumber", "page_number"])
    ev_page = _first_present(data, ["evidencePage", "evidence_page"])
    if ev_page is None:
        ev_page = _first_present(ev, ["page", "pageNumber", "page_number"])
    if ev_page is None:
        ev_page = page
    experiment_id = _first_present(data, ["experimentId", "experiment_id", "experiment"])
    condition = _first_present(
        data, ["experimentCondition", "condition", "experiment_condition", "conditions", "testCondition"]
    )
    if isinstance(condition, list):
        condition = "；".join(str(x) for x in condition)
    method = _first_present(data, ["method", "algorithm", "model", "approach"])
    status_raw = _first_present(data, ["extractionStatus", "status", "extraction_status"])
    has_concrete = value is not None and str(value).strip() not in ("", "null", "None")
    status = normalize_status(status_raw, has_value=has_concrete)
    conflict_flag = bool(_first_present(data, ["conflict", "isConflict", "hasConflict"], default=False))
    if conflict_flag or _first_present(data, ["conflictingValues", "conflictValues"]):
        if status == "reported":
            status = "conflicting"
    range_info = _normalize_range(data)
    conversions = _normalize_conversions(data)
    manual_review = bool(_first_present(
        data, ["manualReviewRequired", "requiresManualReview", "needsReview", "needsHumanReview"],
        default=False,
    ))
    verify_status = _first_present(data, ["verificationStatus", "verification_status", "reviewStatus"])
    verified_by = _first_present(data, ["verifiedBy", "verified_by", "reviewedBy", "reviewer"])
    return {
        "raw": data,
        "fieldKey": str(field_key).strip() if field_key is not None else None,
        "metricName": _first_present(data, ["metricName", "metric_name", "metric"]),
        "label": _first_present(data, ["label", "fieldName", "name", "title"]),
        "value": value,
        "valueText": str(value) if value is not None else "",
        "numericValue": numeric,
        "unit": _first_present(data, ["unit", "units"]),
        "range": range_info,
        "conversions": conversions,
        "method": str(method) if method is not None else None,
        "experimentId": str(experiment_id) if experiment_id is not None else None,
        "experimentCondition": str(condition) if condition is not None else None,
        "document": document,
        "page": _to_int(page),
        "evidencePage": _to_int(ev_page),
        "quote": str(quote) if quote is not None else None,
        "extractionStatus": status,
        "rawStatus": status_raw,
        "conflict": conflict_flag or status == "conflicting",
        "sourceType": _normalize_source_type(_first_present(data, ["sourceType", "predictionSource", "source"])),
        "verificationStatus": str(verify_status).lower() if verify_status is not None else None,
        "verifiedBy": str(verified_by) if verified_by is not None else None,
        "requiresManualReview": manual_review,
        "aliases": data.get("aliases") if isinstance(data.get("aliases"), list) else [],
    }


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, int):
        return value
    try:
        s = str(value).strip()
        if not s:
            return None
        f = float(s)
        return int(f) if f.is_integer() else None
    except (TypeError, ValueError):
        return None


def _extract_fields_from_doc(doc_obj: dict) -> list[Any]:
    for key in ("fields", "extractedFields", "extractionFields", "items", "results", "extracted_fields"):
        raw = doc_obj.get(key)
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            # mapping fieldKey -> value/dict
            out = []
            for fk, fv in raw.items():
                if isinstance(fv, dict):
                    item = dict(fv)
                    item.setdefault("fieldKey", fk)
                    out.append(item)
                else:
                    out.append({"fieldKey": fk, "value": fv})
            return out
    meta_keys = {
        "filename", "documentId", "document_id", "reportId", "report_id", "title",
        "language", "documentType", "document_type", "extractionStatus", "status",
        "needsOcr", "needs_ocr", "flags", "manualReviewRequired", "requiresManualReview",
        "promptInjectionDetected", "conflicts", "needs_ocr", "ocrRequired", "sourceType",
        "predictionSource", "documentStatus",
    }
    direct = []
    for k, v in doc_obj.items():
        if k in meta_keys:
            continue
        if isinstance(v, dict) and any(x in v for x in ("value", "numericValue", "unit", "evidenceQuote")):
            item = dict(v)
            item.setdefault("fieldKey", k)
            direct.append(item)
    return direct


def _doc_lookup(gt: dict) -> tuple[dict[str, str], dict[str, str]]:
    by_report = {}
    for doc in gt.get("documents") or []:
        fn = doc.get("filename")
        rid = doc.get("reportId")
        if fn and rid:
            by_report[str(rid)] = fn
    return by_report, {}


def resolve_doc_name(raw_name: Any, gt: dict) -> str | None:
    if raw_name is None:
        return None
    s = str(raw_name).strip()
    if not s:
        return None
    base = Path(s).name
    known = {d.get("filename") for d in gt.get("documents") or []}
    if base in known:
        return base
    if s in known:
        return s
    report_map, _ = _doc_lookup(gt)
    if s in report_map:
        return report_map[s]
    # match ignoring case
    lower_map = {str(k).lower(): v for k, v in report_map.items()}
    if base.lower() in lower_map:
        return lower_map[base.lower()]
    for fn in known:
        if fn and fn.lower() == base.lower():
            return fn
    return None


def normalize_predictions(payload: Any, gt: dict | None = None) -> dict:
    """Normalize arbitrary prediction JSON into the canonical bundle."""
    if isinstance(payload, list):
        payload = {"documents": payload}
    if not isinstance(payload, dict):
        payload = {"documents": []}
    docs_meta_keys = {
        "predictionSource", "sourceType", "source", "generatedBy", "generatedAt",
        "schemaVersion", "metadata", "comparisons", "pairwiseComparisons",
        "comparisonResults", "requiresManualReview", "manualReview", "reviewQueue",
        "humanReviews", "human_review", "notes", "warnings",
    }
    raw_docs = payload.get("documents")
    if raw_docs is None:
        raw_docs = payload.get("docs")
    doc_entries: list[tuple[str | None, dict]] = []
    if isinstance(raw_docs, dict):
        for key, val in raw_docs.items():
            doc_obj = dict(val) if isinstance(val, dict) else {"fields": val}
            doc_obj.setdefault("filename", key)
            doc_entries.append((key, doc_obj))
    elif isinstance(raw_docs, list):
        for item in raw_docs:
            if not isinstance(item, dict):
                continue
            key = _first_present(item, ["filename", "document", "documentId", "document_id", "reportId"])
            doc_entries.append((str(key) if key is not None else None, item))
    else:
        # perhaps payload itself is a single doc or filename->doc mapping
        if any(k in payload for k in ("fields", "extractedFields", "documentId", "reportId")):
            key = _first_present(payload, ["filename", "documentId", "reportId"])
            doc_entries.append((str(key) if key is not None else None, payload))
        else:
            for key, val in payload.items():
                if key in docs_meta_keys:
                    continue
                if isinstance(val, dict):
                    doc_obj = dict(val)
                    doc_obj.setdefault("filename", key)
                    doc_entries.append((key, doc_obj))

    # Determine source type strictly
    top_source_raw = _first_present(payload, ["predictionSource", "sourceType", "source"])
    top_source = _normalize_source_type(top_source_raw)
    docs_out: dict[str, dict] = {}
    field_sources: Counter = Counter()
    auto_flag_review_items: list[dict] = []
    human_review_items: list[dict] = []

    for raw_key, doc_obj in doc_entries:
        raw_fn = _first_present(
            doc_obj, ["filename", "document", "documentId", "document_id", "reportId", "file"], default=raw_key
        )
        filename = resolve_doc_name(raw_fn, gt) if gt else (Path(str(raw_fn)).name if raw_fn else None)
        if not filename:
            filename = str(raw_fn or "unknown")
        fields_raw = _extract_fields_from_doc(doc_obj)
        fields_out = []
        for raw_field in fields_raw:
            norm = normalize_field(raw_field, document=filename)
            fields_out.append(norm)
            if norm["sourceType"]:
                field_sources[norm["sourceType"]] += 1
            if norm["requiresManualReview"]:
                auto_flag_review_items.append({
                    "document": filename, "fieldKey": norm["fieldKey"],
                    "type": "field_manual_review", "source": "prediction",
                    "reason": raw_field.get("reviewReason") if isinstance(raw_field, dict) else None,
                })
            if norm["verificationStatus"] in ("verified", "approved", "confirmed") or norm["verifiedBy"]:
                is_human = _is_human_reviewer(norm["verifiedBy"]) and norm["verificationStatus"] in (
                    "verified", "approved", "confirmed", None,
                )
                if is_human:
                    human_review_items.append({
                        "document": filename, "fieldKey": norm["fieldKey"],
                        "type": "field_human_verification",
                        "reviewer": norm["verifiedBy"],
                        "status": norm["verificationStatus"],
                    })
        doc_source = _normalize_source_type(_first_present(doc_obj, ["sourceType", "predictionSource", "source"]))
        if doc_source:
            field_sources[doc_source] += 1
        flags = _as_mapping(doc_obj.get("flags"))
        needs_ocr = bool(
            _first_present(doc_obj, ["needsOcr", "needs_ocr", "ocrRequired", "ocr_required"], default=False)
            or flags.get("needsOcr")
        )
        doc_status = _first_present(doc_obj, ["documentStatus", "extractionStatus", "status"])
        doc_manual = bool(_first_present(
            doc_obj, ["manualReviewRequired", "requiresManualReview", "needsReview"], default=False
        ))
        if doc_manual:
            auto_flag_review_items.append({
                "document": filename, "fieldKey": None, "type": "document_manual_review",
                "source": "prediction", "reason": _first_present(doc_obj, ["reviewReason", "reason"]),
            })
        # comparisons may be nested under doc
        for comp in _as_list(doc_obj.get("comparisons")):
            if isinstance(comp, dict):
                comp = dict(comp)
                comp.setdefault("docA", filename)
                # store on bundle-level later
                payload.setdefault("_nestedComparisons", []).append(comp)
        docs_out[filename] = {
            "raw": doc_obj,
            "filename": filename,
            "documentId": filename,
            "reportId": _first_present(doc_obj, ["reportId", "report_id"]),
            "title": doc_obj.get("title"),
            "documentType": _first_present(doc_obj, ["documentType", "document_type", "docType"]),
            "documentStatus": str(doc_status) if doc_status is not None else None,
            "needsOcr": needs_ocr,
            "promptInjectionDetected": bool(_first_present(
                doc_obj, ["promptInjectionDetected", "prompt_injection_detected"], default=False
            )),
            "extractionStatus": normalize_status(doc_status, has_value=bool(fields_out)),
            "manualReviewRequired": doc_manual,
            "fields": fields_out,
            "experiments": doc_obj.get("experiments") if isinstance(doc_obj.get("experiments"), list) else [],
            "conflicts": doc_obj.get("conflicts") if isinstance(doc_obj.get("conflicts"), list) else [],
            "sourceType": doc_source,
            "raw_meta": {k: v for k, v in doc_obj.items() if k not in ("fields", "extractedFields", "items")},
        }

    # comparisons
    raw_comps = (
        payload.get("comparisons")
        or payload.get("pairwiseComparisons")
        or payload.get("comparisonResults")
        or payload.get("_nestedComparisons")
        or []
    )
    if isinstance(raw_comps, dict):
        raw_comps = list(raw_comps.values())
    comparisons_out = []
    for idx, item in enumerate(raw_comps if isinstance(raw_comps, list) else []):
        if isinstance(item, dict):
            comparisons_out.append(_normalize_comparison(item, idx, gt))
    # manual review explicit items
    for key in ("requiresManualReview", "manualReview", "reviewQueue"):
        raw_rev = payload.get(key)
        if isinstance(raw_rev, list):
            for item in raw_rev:
                if isinstance(item, dict):
                    auto_flag_review_items.append(_normalize_review_item(item, "prediction", gt))
                elif isinstance(item, str):
                    auto_flag_review_items.append({"document": resolve_doc_name(item, gt) if gt else item,
                                                   "raw": item, "source": "prediction"})
        elif isinstance(raw_rev, dict):
            auto_flag_review_items.append(_normalize_review_item(raw_rev, "prediction", gt))
    # comparison-level manual review flags
    for comp in comparisons_out:
        if comp.get("requiresManualReview"):
            auto_flag_review_items.append({
                "document": comp.get("docA"),
                "pairId": comp.get("pairId"),
                "type": "comparison_manual_review",
                "source": "prediction",
                "reason": comp.get("reason"),
            })
    # human review lists
    for key in ("humanReviews", "human_review", "humanVerified"):
        raw_hr = payload.get(key)
        if isinstance(raw_hr, list):
            for item in raw_hr:
                if isinstance(item, dict):
                    hr = _normalize_review_item(item, "human", gt)
                    if _is_human_reviewer(hr.get("reviewer") or hr.get("verifiedBy")) or hr.get("type") == "human":
                        human_review_items.append(hr)
                elif isinstance(item, str):
                    human_review_items.append({"raw": item, "document": resolve_doc_name(item, gt) if gt else item,
                                               "type": "human"})

    # consolidate source
    all_field_sources = {k for k in field_sources if k}
    if top_source and top_source != "unknown":
        source_type = top_source
        mixed = bool(all_field_sources and all_field_sources != {top_source})
        source_note = "top-level predictionSource" + ("; mixed field sources: " + ", ".join(sorted(all_field_sources)) if mixed else "")
    elif len(all_field_sources) == 1:
        source_type = next(iter(all_field_sources))
        mixed = False
        source_note = "derived from field/document sourceType"
    elif all_field_sources:
        source_type = "unknown"
        mixed = True
        source_note = "conflicting source types: " + ", ".join(sorted(all_field_sources))
    elif docs_out or comparisons_out:
        source_type = "unknown"
        mixed = False
        source_note = "predictions present without predictionSource; must be labelled rule/mock/live/human"
    else:
        source_type = "none"
        mixed = False
        source_note = "no predictions supplied"
    source_valid = source_type in ALLOWED_SOURCE_TYPES and not mixed
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    return {
        "raw": payload,
        "schemaVersion": payload.get("schemaVersion"),
        "predictionSource": {
            "type": source_type,
            "raw": top_source_raw,
            "allowedTypes": list(ALLOWED_SOURCE_TYPES),
            "valid": source_valid,
            "mixed": mixed,
            "eligibleForReleaseClaim": bool(source_valid and source_type in ("rule", "live", "human")),
            "label": _first_present(payload, ["sourceLabel", "label"]) or metadata.get("label"),
            "generatedBy": _first_present(payload, ["generatedBy", "generated_by", "producer"])
                            or metadata.get("generatedBy"),
            "generatedAt": _first_present(payload, ["generatedAt", "generated_at", "timestamp"])
                            or metadata.get("generatedAt"),
            "note": source_note,
            "fieldSourceCounts": dict(field_sources),
        },
        "metadata": metadata,
        "documents": docs_out,
        "comparisons": comparisons_out,
        "manualReviewItems": auto_flag_review_items,
        "humanReviews": human_review_items,
        "notes": payload.get("notes"),
        "warnings": payload.get("warnings") if isinstance(payload.get("warnings"), list) else [],
    }


def _normalize_comparison(item: dict, idx: int, gt: dict | None) -> dict:
    pair_id = _first_present(item, ["pairId", "pair_id", "id"])
    doc_a = _first_present(item, ["docA", "doc_a", "documentA", "documents"]) 
    doc_b = _first_present(item, ["docB", "doc_b", "documentB"])
    if isinstance(item.get("documents"), list) and len(item["documents"]) >= 2:
        doc_a = item["documents"][0]
        doc_b = item["documents"][1]
    if isinstance(doc_a, dict):
        doc_a = _first_present(doc_a, ["filename", "documentId", "document", "reportId"])
    if isinstance(doc_b, dict):
        doc_b = _first_present(doc_b, ["filename", "documentId", "document", "reportId"])
    raw_class = _first_present(
        item,
        ["classification", "comparability", "comparabilityClass", "expectedComparability",
         "result", "class", "relation", "verdict"],
    )
    classification = None
    if isinstance(raw_class, str):
        key = raw_class.strip().lower()
        aliases = {
            "comparable": "comparable", "same": "comparable", "direct": "comparable",
            "partially_comparable": "partially_comparable", "partial": "partially_comparable",
            "partiallycomparable": "partially_comparable", "partially-comparable": "partially_comparable",
            "not_comparable": "not_comparable", "incomparable": "not_comparable",
            "notcomparable": "not_comparable", "not-comparable": "not_comparable",
            "insufficient_information": "insufficient_information",
            "insufficient": "insufficient_information", "unknown": "insufficient_information",
            "insufficientinformation": "insufficient_information",
        }
        classification = aliases.get(key, key)
    elif isinstance(item.get("comparable"), bool):
        classification = "comparable" if item["comparable"] else "not_comparable"
    merged = bool(_first_present(
        item, ["merged", "rankedTogether", "ranked_together", "combined", "pooled", "allowMerge"],
        default=False,
    ))
    return {
        "raw": item,
        "pairId": str(pair_id) if pair_id is not None else None,
        "docA": resolve_doc_name(doc_a, gt) if gt and doc_a is not None else doc_a,
        "docB": resolve_doc_name(doc_b, gt) if gt and doc_b is not None else doc_b,
        "metric": _first_present(item, ["metric", "metricName", "field"]),
        "classification": classification,
        "merged": merged,
        "reason": _first_present(item, ["reason", "rationale", "explanation", "notes"]),
        "requiresManualReview": bool(_first_present(
            item, ["requiresManualReview", "manualReviewRequired", "needsReview"], default=False
        )),
        "sourceType": _normalize_source_type(_first_present(item, ["sourceType", "predictionSource"])),
        "index": idx,
    }


def _normalize_review_item(item: dict, source: str, gt: dict | None) -> dict:
    doc_raw = _first_present(item, ["document", "documentId", "filename", "doc", "docA"])
    doc = resolve_doc_name(doc_raw, gt) if gt and doc_raw is not None else doc_raw
    return {
        "document": doc,
        "fieldKey": _first_present(item, ["fieldKey", "field_key", "field", "metric"]),
        "pairId": _first_present(item, ["pairId", "pair_id", "id"]),
        "type": item.get("type") or item.get("reviewType") or source,
        "reason": _first_present(item, ["reason", "note", "message", "description"]),
        "reviewer": _first_present(item, ["reviewer", "verifiedBy", "verified_by", "user", "editor"]),
        "status": item.get("status") or item.get("verificationStatus"),
        "source": source,
    }


def _is_human_reviewer(value: Any) -> bool:
    if not value:
        return False
    key = str(value).strip().lower()
    if not key:
        return False
    auto_tokens = ("auto", "rule", "model", "llm", "system", "machine", "bot")
    return not any(token in key for token in auto_tokens)


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


# ---------------------------------------------------------------------------
# Field matching between predictions and ground truth
# ---------------------------------------------------------------------------

def _norm_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "_", str(value or "").lower()).strip("_")


def _field_candidates(gt_field: dict) -> set[str]:
    keys = set()
    fk = gt_field.get("fieldKey")
    metric = gt_field.get("metricName")
    exp = gt_field.get("experimentId")
    method = gt_field.get("method")
    for part in (fk, metric):
        if part:
            keys.add(_norm_key(part))
    if exp and metric:
        keys.add(_norm_key(f"{exp}_{metric}"))
    if method and metric:
        keys.add(_norm_key(f"{method}_{metric}"))
    if exp and method and metric:
        keys.add(_norm_key(f"{exp}_{method}_{metric}"))
    for alias in gt_field.get("aliases") or []:
        keys.add(_norm_key(alias))
    keys.discard("")
    return keys


def match_prediction_field(pred_field: dict, gt_doc: dict) -> tuple[dict | None, str]:
    """Match a predicted field to at most one ground-truth field in a document.

    Returns (gt_field_or_None, match_kind).
    """
    gt_fields = gt_doc.get("fields") or []
    pred_key = _norm_key(pred_field.get("fieldKey") or pred_field.get("metricName") or pred_field.get("label"))
    pred_metric = _norm_key(pred_field.get("metricName") or "")
    pred_exp = str(pred_field.get("experimentId") or "").strip().upper()
    pred_method = _norm_key(pred_field.get("method") or "")

    # 1) exact fieldKey (allow prediction fieldKey == gt fieldKey or gt metricName)
    exact = []
    for gf in gt_fields:
        gt_key = _norm_key(gf.get("fieldKey"))
        if pred_key and pred_key == gt_key:
            if pred_exp and gf.get("experimentId") and str(gf["experimentId"]).upper() != pred_exp:
                continue
            if pred_method and gf.get("method") and _norm_key(gf["method"]) != pred_method:
                continue
            exact.append(gf)
    if len(exact) == 1:
        return exact[0], "exact_fieldKey"
    if len(exact) > 1:
        return None, "ambiguous_exact_fieldKey"

    # 2) metricName + context match
    candidates = []
    for gf in gt_fields:
        metric_key = _norm_key(gf.get("metricName"))
        if not pred_metric and pred_key:
            # treat pred key as metric name when no explicit metricName
            metric_key_alt = metric_key
            matches_metric = pred_key == metric_key_alt or pred_key in _field_candidates(gf)
        else:
            matches_metric = bool(pred_metric) and pred_metric == metric_key
        if not matches_metric:
            continue
        # context filters
        if pred_exp and gf.get("experimentId") and str(gf["experimentId"]).upper() != pred_exp:
            continue
        if pred_exp and not gf.get("experimentId"):
            # prediction scopes to an experiment but GT field isn't experiment-scoped
            continue
        if pred_method and gf.get("method") and _norm_key(gf["method"]) != pred_method:
            continue
        candidates.append(gf)
    if len(candidates) == 1:
        return candidates[0], "metric_context"
    if len(candidates) > 1:
        # narrow by explicit method+experiment
        narrowed = candidates
        if pred_exp:
            narrowed = [gf for gf in narrowed
                        if str(gf.get("experimentId") or "").upper() == pred_exp]
        if pred_method:
            narrowed = [gf for gf in narrowed
                        if _norm_key(gf.get("method") or "") == pred_method]
        if len(narrowed) == 1:
            return narrowed[0], "metric_context_narrowed"
        # narrow by condition terms satisfied (e.g. ablation variant / device / experiment)
        cond_matches = []
        for gf in narrowed:
            ok, _ = condition_terms_satisfied(pred_field, gf)
            if ok:
                cond_matches.append(gf)
        if len(cond_matches) == 1:
            return cond_matches[0], "condition_terms"
        return None, "ambiguous_metric"

    # 3) alias / key contains metric + context (e.g. pred key 'rmse_mlp_e1')
    alias_candidates = []
    for gf in gt_fields:
        cands = _field_candidates(gf)
        if pred_key and pred_key in cands:
            alias_candidates.append(gf)
    if len(alias_candidates) == 1:
        return alias_candidates[0], "candidate_key"
    return None, "unmatched"


# ---------------------------------------------------------------------------
# Value / metric / condition helpers
# ---------------------------------------------------------------------------

_GT_SCALE_RE = re.compile(r"10\s*(?:\^?\s*[-⁻]\s*[³3]|[⁻]³)")


def _gt_scientific_scale(gt_field: dict) -> float | None:
    value = str(gt_field.get("value") or "")
    if "10⁻³" in value or "10^-3" in value or "10-3" in value.replace(" ", ""):
        return 1e-3
    return None


def numeric_matches_prediction(pred_field: dict, gt_field: dict) -> bool:
    gt_num = gt_field.get("numericValue")
    if gt_num is None:
        return False
    pred_num = pred_field.get("numericValue")
    pred_text = " ".join(str(x) for x in (
        pred_field.get("valueText"), pred_field.get("unit"),
    ) if x is not None)
    if pred_num is not None:
        if numbers_close(pred_num, gt_num):
            return True
        # ± central/tolerance ambiguity: accept other numbers in GT value
        gt_nums = all_numbers(gt_field.get("value"))
        for n in gt_nums:
            if numbers_close(pred_num, n):
                return True
        scale = _gt_scientific_scale(gt_field)
        if scale is not None:
            # GT numericValue is scaled (e.g. 0.0032). Accept mantissa 3.2 only if
            # prediction text states the 10^-3 scale.
            if numbers_close(pred_num, float(gt_num) / scale) and (
                "10⁻³" in pred_text or "10^-3" in pred_text or "x10-3" in match_key(pred_text)
            ):
                return True
    # try parse prediction value text directly
    pred_text_value = pred_field.get("valueText")
    if pred_text_value:
        parsed = parse_number(pred_text_value)
        if parsed is not None:
            if numbers_close(parsed, gt_num):
                return True
            for n in all_numbers(gt_field.get("value")):
                if numbers_close(parsed, n):
                    return True
        # direct textual numeric token presence (e.g. prediction "0.16% FS")
        gt_nums = all_numbers(gt_field.get("value"))
        pred_nums = all_numbers(pred_text_value)
        if gt_nums and pred_nums:
            if any(numbers_close(p, g) for p in pred_nums for g in gt_nums[:2]):
                return True
    return False


def range_matches_prediction(pred_field: dict, gt_field: dict) -> tuple[bool, list[str]]:
    gt_range = gt_field.get("range")
    if not isinstance(gt_range, dict):
        return False, ["gt_range_missing"]
    pred_range = pred_field.get("range")
    issues = []
    if not isinstance(pred_range, dict):
        pred_range = None
        parsed = parse_range(pred_field.get("valueText") or pred_field.get("value"))
        if parsed:
            pred_range = {"min": parsed[0], "max": parsed[1]}
    if not pred_range:
        return False, ["no_predicted_range"]
    if not numbers_close(pred_range.get("min"), gt_range.get("min")):
        issues.append("min_mismatch")
    if not numbers_close(pred_range.get("max"), gt_range.get("max")):
        issues.append("max_mismatch")
    return not issues, issues


def _strip_parens(text: str) -> str:
    return re.sub(r"[（(][^）)]*[）)]", "", str(text or ""))


def text_value_matches(pred_value: Any, gt_value: Any) -> bool:
    if pred_value is None:
        return False
    p_key = match_key(_strip_parens(pred_value))
    g_key = match_key(_strip_parens(gt_value))
    if not p_key or not g_key:
        return False
    if p_key == g_key:
        return True
    # allow prediction to contain the canonical GT value (e.g. "MLP 神经网络" contains "mlp")
    if len(g_key) >= 2 and g_key in p_key:
        return True
    if len(p_key) >= 2 and p_key in g_key:
        return True
    # numeric tokens all present
    g_nums = all_numbers(gt_value)
    p_nums = all_numbers(pred_value)
    if g_nums and p_nums and all(any(numbers_close(pn, gn) for pn in p_nums) for gn in g_nums[:2]):
        return True
    return False


def field_value_matches(pred_field: dict, gt_field: dict) -> tuple[bool, str]:
    """Whether the predicted value correctly captures the GT field value."""
    status = gt_field.get("extractionStatus")
    if status == "not_reported":
        # value correctness only for reported fields; missing handled separately
        return False, "not_reported_gt"
    if status in ("not_applicable", "uncertain", "conflicting"):
        return False, f"gt_status_{status}"
    if isinstance(gt_field.get("range"), dict):
        ok, issues = range_matches_prediction(pred_field, gt_field)
        return ok, ("range_ok" if ok else "range_" + ",".join(issues))
    if gt_field.get("numericValue") is not None:
        ok = numeric_matches_prediction(pred_field, gt_field)
        return ok, ("numeric_ok" if ok else "numeric_mismatch")
    # text/categorical
    ok = text_value_matches(pred_field.get("value"), gt_field.get("value"))
    return ok, ("text_ok" if ok else "text_mismatch")


def prediction_claims_concrete(pred_field: dict) -> bool:
    status = pred_field.get("extractionStatus")
    if status in ("not_reported", "not_applicable", "uncertain", "conflicting"):
        return False
    value = pred_field.get("value")
    if value is None:
        return pred_field.get("numericValue") is not None
    return bool(str(value).strip())


def condition_text_for_prediction(pred_field: dict) -> str:
    parts = [
        pred_field.get("experimentCondition") or "",
        pred_field.get("experimentId") or "",
        pred_field.get("method") or "",
    ]
    exp = str(pred_field.get("experimentId") or "").strip().upper()
    exp_map = {"E1": "Experiment 1 实验 1", "E2": "Experiment 2 实验 2", "E3": "Experiment 3 实验 3"}
    if exp in exp_map:
        parts.append(exp_map[exp])
    return " ".join(parts)


def _term_matches_condition(term: Any, text_key: str, text_numbers: list[float]) -> bool:
    tk = match_key(term)
    if not tk:
        return True
    if tk in text_key:
        return True
    nums = all_numbers(term)
    if nums:
        # numeric-flexible match: all numbers in the term must appear in the
        # condition text, and any long alphabetic/CJK keywords must appear too.
        if all(any(numbers_close(n, tn, rel_tol=0.0, abs_tol=1e-6) for tn in text_numbers)
               for n in nums):
            keywords = re.findall(r"[A-Za-z]{3,}|[\u4e00-\u9fff]{2,}", str(term))
            if not keywords or any(match_key(k) in text_key for k in keywords):
                return True
    return False


def condition_terms_satisfied(pred_field: dict, gt_field: dict) -> tuple[bool | None, list[str]]:
    terms = gt_field.get("requiredConditionTerms") or []
    if not terms:
        return None, []
    condition_text = condition_text_for_prediction(pred_field)
    text_key = match_key(condition_text)
    text_numbers = all_numbers(condition_text)
    missing = []
    for term in terms:
        if not _term_matches_condition(term, text_key, text_numbers):
            missing.append(term)
    return (not missing), missing


# ---------------------------------------------------------------------------
# Prediction discovery / optional service compatibility
# ---------------------------------------------------------------------------

def discover_predictions_file(explicit: str | Path | None = None) -> tuple[Path | None, str]:
    """Find a predictions JSON file; never selects self-test mock files as main."""
    if explicit:
        p = Path(explicit)
        return (p if p.is_file() else None), ("explicit path" if p.is_file() else f"missing explicit path: {p}")
    env = None
    try:
        import os
        env = os.environ.get("P3_PREDICTIONS")
    except Exception:
        env = None
    if env:
        p = Path(env)
        if p.is_file():
            return p, f"P3_PREDICTIONS env: {p}"
    preferred = PREDICTIONS_DIR / "latest.json"
    if preferred.is_file():
        return preferred, f"default latest: {preferred}"
    candidates = []
    if PREDICTIONS_DIR.is_dir():
        for p in sorted(PREDICTIONS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.name.startswith("_") or "mock" in p.name.lower() or "selftest" in p.name.lower():
                continue
            candidates.append(p)
    if candidates:
        return candidates[0], f"discovered newest predictions file: {candidates[0]}"
    return None, "no predictions file found (expected evaluation/p3/predictions/latest.json or --predictions)"


def probe_external_service(adapter_spec: str | None = None) -> dict:
    """Gracefully probe optional B/C/D service modules without calling paid APIs.

    Supported integration contract (all optional):
    - environment ``P3_SERVICE_ADAPTER=module:function`` or ``--service-adapter``
    - modules exporting ``p3_export_predictions`` (explicit, local-only contract)
    Only explicitly named, local-export functions are invoked; failures are
    reported, never raised.
    """
    info: dict[str, Any] = {
        "attempted": False,
        "found": False,
        "adapter": adapter_spec,
        "checkedModules": [],
        "error": None,
        "result": None,
    }
    spec = adapter_spec
    if not spec:
        try:
            import os
            spec = os.environ.get("P3_SERVICE_ADAPTER")
        except Exception:
            spec = None
    candidates: list[str] = []
    if spec:
        candidates.append(spec)
    default_mods = [
        "workbench.services.p3_extraction",
        "workbench.services.extraction",
        "workbench.services.paper_extraction",
        "workbench.services.p3",
        "evaluation.p3.p3_service_adapter",
    ]
    for mod_name in default_mods:
        candidates.append(f"{mod_name}:p3_export_predictions")
    sys.path.insert(0, str(ROOT))
    for cand in candidates:
        info["checkedModules"].append(cand)
        if ":" not in cand:
            continue
        mod_name, fn_name = cand.split(":", 1)
        info["attempted"] = True
        try:
            import importlib
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        fn = getattr(mod, fn_name, None)
        if not callable(fn):
            continue
        info["found"] = True
        info["adapter"] = cand
        try:
            import inspect
            sig = inspect.signature(fn)
            kwargs = {}
            for param in sig.parameters.values():
                if param.name in ("fixtures_dir", "fixture_dir"):
                    kwargs[param.name] = str(FIXTURES_DIR)
                elif param.name in ("ground_truth_path", "ground_truth"):
                    kwargs[param.name] = str(GROUND_TRUTH_PATH)
                elif param.name in ("local_only", "offline"):
                    kwargs[param.name] = True
                elif param.name in ("ground_truth", "gt"):
                    kwargs[param.name] = load_ground_truth()
            result = fn(**kwargs)
            info["result"] = result
            info["error"] = None
        except Exception as exc:
            info["error"] = f"{type(exc).__name__}: {exc}"
        break
    return info


def provenance_summary(preds: dict) -> dict:
    """Common strict provenance block attached to every evaluator report."""
    source = preds["predictionSource"]
    fields = [f for d in preds["documents"].values() for f in d["fields"]]
    human_verified = 0
    auto_verified = 0
    for field in fields:
        status = field.get("verificationStatus")
        if status not in ("verified", "approved", "confirmed"):
            continue
        if _is_human_reviewer(field.get("verifiedBy")):
            human_verified += 1
        else:
            auto_verified += 1
    return {
        "type": source["type"],
        "predictionSource": source["type"],
        "rawSource": source["raw"],
        "allowedTypes": source["allowedTypes"],
        "valid": source["valid"],
        "mixed": source["mixed"],
        "eligibleForReleaseClaim": source["eligibleForReleaseClaim"],
        "note": source["note"],
        "generatedBy": source["generatedBy"],
        "generatedAt": source["generatedAt"],
        "fieldSourceCounts": source["fieldSourceCounts"],
        "humanVerifiedFields": human_verified,
        "autoVerifiedFields": auto_verified,
        "humanReviewRecords": len(preds["humanReviews"]),
        "warning": (
            "mock 为评测框架自检/演示数据，严禁作为系统真实性能对外报告；"
            "只有 rule/live/human 且来源标注完整的预测才可用于发布声明。"
            if source["type"] == "mock" or not source["valid"]
            else None
        ),
    }


def evidence_supports_value(pred_field: dict) -> tuple[bool, str]:
    """Check whether the predicted field value is consistent with its own quote."""
    quote = str(pred_field.get("quote") or "")
    if not quote.strip():
        return False, "missing_quote"
    value_text = pred_field.get("valueText") or ""
    if not value_text.strip():
        return False, "missing_value"
    quote_key = match_key(quote)
    number_words = {
        "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "eleven": 11, "twelve": 12, "twenty": 20, "thirty": 30, "forty": 40,
    }
    quote_lower_tokens = set(re.findall(r"[a-z]+", quote.lower()))
    word_nums = [float(v) for k, v in number_words.items() if k in quote_lower_tokens]
    qnums = all_numbers(quote) + word_nums
    # numeric or range
    if pred_field.get("range"):
        rng = pred_field["range"]
        lo, hi = rng.get("min"), rng.get("max")
        ok_lo = lo is not None and any(numbers_close(lo, q) for q in qnums)
        ok_hi = hi is not None and any(numbers_close(hi, q) for q in qnums)
        if not (ok_lo and ok_hi):
            return False, "range_not_in_quote"
    else:
        pred_nums = all_numbers(value_text)
        if pred_nums:
            # value numeric must appear in quote
            matched_any = False
            for pn in pred_nums[:2]:
                if any(numbers_close(pn, qn) for qn in qnums):
                    matched_any = True
                    break
            # allow ×10^-3 mantissa form
            scale_match = False
            if not matched_any:
                for pn in pred_nums[:1]:
                    if any(numbers_close(pn * 0.001, qn) for qn in qnums) and (
                        "10⁻³" in quote or "10^-3" in quote
                    ):
                        scale_match = True
            if not (matched_any or scale_match):
                return False, "numeric_not_in_quote"
        else:
            # text/categorical: key token must appear
            core = match_key(_strip_parens(value_text))
            if core and core not in quote_key:
                # allow significant token overlap for multi-word values
                tokens = [t for t in re.split(r"[\s,;、/]+", str(value_text)) if len(t.strip()) >= 2]
                if not any(match_key(t) in quote_key for t in tokens):
                    return False, "text_not_in_quote"
    unit = pred_field.get("unit")
    if unit:
        canon = canonical_unit(unit)
        generic_units = {"个", "samples", "parameters", "epochs", "points", "cycles",
                         "centers", "days", "分钟", "小时", "次/小时", "s", "秒"}
        ukey = match_key(unit)
        if ukey and ukey not in quote_key and canon not in generic_units:
            raw_canon = match_key(canon) if canon else ""
            if raw_canon and raw_canon not in quote_key:
                return False, "unit_not_in_quote"
    return True, "supported"
