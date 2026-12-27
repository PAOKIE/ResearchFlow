"""Scientific-value parsing, precision protection and measurement extraction.

P3 requires that extracted scientific numbers are never silently truncated or
flattened.  This module keeps the raw expression (including range dashes,
``±`` tolerances, inequality operators and scientific notation) while producing
structured numeric fields and normalized units through
:mod:`workbench.services.unit_normalizer`.

Public API
----------
``parse_scientific_value(raw, *, metric_name="")``
``format_preserving_precision(value, precision)``
``build_value_record(raw, *, field, page_number=None, quote="", ...)``
``extract_all_measurements(text)``
"""

from __future__ import annotations

import math
import re
from typing import Any

from .unit_normalizer import (
    FAMILY_DIMENSIONLESS,
    FAMILY_PCT_FS,
    FAMILY_PCT_READING,
    FAMILY_PERCENT,
    FAMILY_TEMPERATURE,
    FAMILY_TEMPERATURE_DELTA,
    FAMILY_UNKNOWN,
    canonicalize_unit,
    convert_value,
    default_target_unit,
    unit_family,
)


# ---------------------------------------------------------------------------
# Numeric token helpers
# ---------------------------------------------------------------------------

_SUPERSCRIPT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_SUPERSCRIPTS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
_SIGNED_SUP = f"[⁻⁺]?[{_SUPERSCRIPTS}]+"
_SUP_DIGITS = f"[⁻⁺]?[{_SUPERSCRIPTS}]+"

_SCI_TOKEN = (
    r"(?:"
    r"\d+(?:\.\d+)?\s*[×xX*]\s*10(?:\^[+\-−]?\d+|" + _SIGNED_SUP + r")"
    r"|10(?:\^[+\-−]?\d+|" + _SIGNED_SUP + r")"
    r"|\d+(?:\.\d+)?[eE][+\-−]?\d+"
    r")"
)
_NUM_TOKEN = r"[+\-−]?(?:" + _SCI_TOKEN + r"|\d+(?:\.\d+)?)"

# Unit spellings recognised in free text; longest alternatives come first.
_UNIT_TOKENS_SORTED = [
    "%FS/℃",
    "%FS/°C",
    "%FS/K",
    "%FS/degree",
    "mV/V/kPa",
    "Δ°C",
    "ΔK",
    "δ°C",
    "δK",
    "%Reading",
    "%FS",
    "%F.S.",
    "%F.S",
    "%RD",
    "%FD",
    "%FS",
    "%",
    "℃",
    "°C",
    "degC",
    "mbar",
    "kPa",
    "MPa",
    "hPa",
    "Pa",
    "bar",
    "psi",
    "kHz",
    "MHz",
    "Hz",
    "ms",
    "μs",
    "µs",
    "us",
    "mW",
    "μW",
    "µW",
    "uW",
    "KB",
    "MB",
    "KiB",
    "MiB",
    "mV",
    "mA",
    "V",
    "μJ",
    "µJ",
    "mJ",
    "kJ",
    "ppm",
    "ppb",
    "dB(A)",
    "dBA",
    "dB",
    "a.u.",
    "Ω",
    "K",
    "W",
    "B",
    "J",
    "s",
]
# Handle "% FS" / "% Reading" as one token by allowing optional whitespace after %.
_EXTRACT_UNIT_ALTERNATIVES: list[str] = []
for token in _UNIT_TOKENS_SORTED:
    escaped = re.escape(token)
    if token.startswith("%") and len(token) > 1:
        # allow optional whitespace between % and the rest
        escaped = re.escape(token[0]) + r"\s*" + re.escape(token[1:])
    if token[0].isalpha() or token[0] in "KkMmGg%Ω":
        escaped = escaped + r"(?![A-Za-z0-9])"
    _EXTRACT_UNIT_ALTERNATIVES.append(escaped)
# de-duplicate while keeping order
_seen_units: set[str] = set()
_unique_units: list[str] = []
for alt in _EXTRACT_UNIT_ALTERNATIVES:
    if alt not in _seen_units:
        _seen_units.add(alt)
        _unique_units.append(alt)
_UNIT_REGEX = "(?:" + "|".join(_unique_units) + ")"

# Unit matcher used when parsing a single expression.  Falls back to a
# generic symbol token so unknown units are preserved instead of dropped.
_KNOWN_UNIT_HEAD = re.compile(r"^\s*(" + _UNIT_REGEX + r")", re.IGNORECASE)
_GENERIC_UNIT_HEAD = re.compile(
    r"^\s*([A-Za-zμµ°%Ω][A-Za-z0-9μµ°%℃Ω/·._\-]*)"
)

_MISSING_TOKENS = {
    "",
    "-",
    "--",
    "—",
    "–",
    "na",
    "n/a",
    "n.a.",
    "n.a",
    "nr",
    "n.r.",
    "n.r",
    "none",
    "null",
    "nan",
    "missing",
    "unknown",
    "未报告",
    "未提及",
    "未报道",
    "未给出",
    "未知",
    "缺失",
    "待补充",
    "not reported",
    "not available",
    "not applicable",
    "not mentioned",
    "not stated",
    "no data",
}

_METRIC_PREFIX = re.compile(
    r"^\s*(?P<metric>"
    r"[A-Za-zΔδ\u4e00-\u9fff][A-Za-z0-9Δδ²³\u4e00-\u9fff_\-/]*"
    r")\s*"
    r"(?P<op>:=|>=|<=|≥|≤|≈|~|=|<|>|:|为|约为|小于|大于|不超过|不低于|至)"
    r"\s*(?P<rest>.+)$"
)

_METRIC_STOPWORDS = {
    "to",
    "and",
    "between",
    "from",
    "at",
    "in",
    "of",
    "the",
    "a",
    "an",
    "than",
    "as",
}

_INEQUALITY_OPS = {"<", ">", "≤", "≥", "<=", ">=", "小于", "大于", "不超过", "不低于"}
_APPROX_OPS = {"≈", "~", "约为"}

# Scientific notation patterns for matching inside a string
_NUM_RE = re.compile(r"^\s*(?P<num>" + _NUM_TOKEN + r")\s*")
_RANGE_RE = re.compile(
    r"^\s*(?P<num1>" + _NUM_TOKEN + r")\s*"
    r"(?P<unit1>" + _UNIT_REGEX + r")?\s*"
    r"(?P<sep>–|—|~|～|至|到|\bto\b|-)\s*"
    r"(?P<num2>" + _NUM_TOKEN + r")\s*"
    r"(?P<unit2>" + _UNIT_REGEX + r")?\s*$",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(
    r"^\s*between\s+(?P<num1>" + _NUM_TOKEN + r")\s*"
    r"(?P<unit1>" + _UNIT_REGEX + r")?\s+and\s+"
    r"(?P<num2>" + _NUM_TOKEN + r")\s*"
    r"(?P<unit2>" + _UNIT_REGEX + r")?\s*$",
    re.IGNORECASE,
)
_PM_PREFIX_RE = re.compile(
    r"^\s*±\s*(?P<num>" + _NUM_TOKEN + r")\s*(?P<unit>" + _UNIT_REGEX + r")?\s*$",
    re.IGNORECASE,
)
_PM_CENTER_RE = re.compile(
    r"^\s*(?P<num>" + _NUM_TOKEN + r")\s*±\s*"
    r"(?P<num2>" + _NUM_TOKEN + r")\s*(?P<unit>" + _UNIT_REGEX + r")?\s*$",
    re.IGNORECASE,
)
_CI_RE = re.compile(
    r"^\s*(?P<num>" + _NUM_TOKEN + r")\s*%\s*CI\b(?P<rest>.*)$",
    re.IGNORECASE,
)


def _parse_superscript(text: str) -> str:
    return text.translate(_SUPERSCRIPT_MAP)


def _normalize_minus(text: str) -> str:
    return (
        text.replace("−", "-")
        .replace("－", "-")
        .replace("＋", "+")
        .replace("，", ",")
    )


def _precision_from_plain(token: str) -> int:
    token = token.strip().lstrip("+-")
    token = token.replace(",", "")
    if "." in token:
        return len(token.split(".", 1)[1])
    return 0


def _parse_number_token(token: str) -> tuple[float, int, str] | None:
    """Parse one numeric token; return ``(value, precision, sign)``."""
    if token is None:
        return None
    text = _normalize_minus(str(token)).strip()
    text = text.replace(" ", "")

    # 3.2 × 10⁻³ / 3.2 x 10^-3
    m = re.fullmatch(
        r"([+\-]?)(\d+(?:\.\d+)?)[×xX*]10(?:\^([+\-]?\d+)|(" + _SIGNED_SUP + r"))",
        text,
    )
    if m:
        sign, mantissa, exp_plain, exp_sup = m.groups()
        exponent = int(exp_plain) if exp_plain is not None else int(_parse_superscript(exp_sup))
        value = float(mantissa) * (10.0 ** exponent)
        if sign == "-":
            value = -value
        return value, _precision_from_plain(mantissa), sign

    # 1e-3 / 3.2E+2
    m = re.fullmatch(r"([+\-]?)(\d+(?:\.\d+)?)[eE]([+\-]?\d+)", text)
    if m:
        sign, mantissa, exp_plain = m.groups()
        value = float(mantissa) * (10.0 ** int(exp_plain))
        if sign == "-":
            value = -value
        return value, _precision_from_plain(mantissa), sign

    # 10⁻³ / 10^-3
    m = re.fullmatch(r"([+\-]?)10(?:\^([+\-]?\d+)|(" + _SIGNED_SUP + r"))", text)
    if m:
        sign, exp_plain, exp_sup = m.groups()
        exponent = int(exp_plain) if exp_plain is not None else int(_parse_superscript(exp_sup))
        value = 10.0 ** exponent
        if sign == "-":
            value = -value
        return value, 0, sign

    # plain decimal (allow thousands separators)
    m = re.fullmatch(r"([+\-]?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?", text)
    if m:
        sign, integer_part, fraction = m.groups()
        number_text = integer_part.replace(",", "")
        if fraction is not None:
            number_text += "." + fraction
        value = float(number_text)
        if sign == "-":
            value = -value
        return value, (len(fraction) if fraction else 0), sign

    return None


def _extract_unit_tail(text: str) -> tuple[str, str]:
    """Return ``(unit, remainder)`` from the tail after a numeric token."""
    if not text or not text.strip():
        return "", ""
    stripped = text.lstrip()
    match = _KNOWN_UNIT_HEAD.match(stripped)
    if match:
        unit = match.group(1)
        return unit, stripped[match.end():]
    # Unknown unit token (still preserve it rather than dropping)
    match = _GENERIC_UNIT_HEAD.match(stripped)
    if match:
        unit = match.group(1)
        return unit, stripped[match.end():]
    return "", stripped


def _strip_trailing_punctuation(text: str) -> str:
    return re.sub(r"[\s。；;，,、]+$", "", text).strip()


# ---------------------------------------------------------------------------
# Result construction
# ---------------------------------------------------------------------------

def _empty_result(raw_value: str, status: str, note: str) -> dict:
    return {
        "rawValue": raw_value,
        "numericValue": None,
        "numericMin": None,
        "numericMax": None,
        "isRange": False,
        "isSymmetricTolerance": False,
        "sign": "",
        "precision": None,
        "unit": None,
        "unitFamily": None,
        "isDelta": False,
        "normalizedValue": None,
        "normalizedUnit": None,
        "conversionNote": note,
        "parseStatus": status,
    }


def _looks_like_delta(raw: str, metric_name: str, unit: str) -> bool:
    probe = f"{raw} {metric_name}".lower()
    if "δ" in probe or "δ" in probe:
        return True
    if re.search(r"(?:^|[^a-z])delta(?:[^a-z]|$)", probe):
        return True
    for marker in (
        "温差",
        "温度变化",
        "温度差",
        "变化量",
        "温度区间变化",
        "temperature difference",
        "temp difference",
        "change in temperature",
        "temperature change",
    ):
        if marker in probe:
            return True
    # explicit delta metric name like ΔT / ΔP
    if re.search(r"(?:^|[^a-z])Δ[a-zA-Z]", f"{metric_name} {raw}"):
        return True
    # explicit delta unit marker
    if unit.startswith("Δ"):
        return True
    return False


def _normalize_parsed(
    *,
    raw: str,
    metric_name: str,
    numeric_value: float | None,
    numeric_min: float | None,
    numeric_max: float | None,
    is_range: bool,
    is_symmetric: bool,
    sign: str,
    precision: int | None,
    unit_raw: str | None,
    extra_note: str = "",
) -> dict:
    raw_unit = (unit_raw or "").strip()
    canonical = canonicalize_unit(raw_unit) if raw_unit else ""
    family = unit_family(canonical if raw_unit else "")
    detected_delta = _looks_like_delta(raw, metric_name, canonical or raw_unit)
    is_delta = bool(detected_delta or family == FAMILY_TEMPERATURE_DELTA)
    # A symmetric ± tolerance on a temperature is a temperature difference.
    if is_symmetric and family == FAMILY_TEMPERATURE:
        is_delta = True

    note_parts: list[str] = []
    if extra_note:
        note_parts.append(extra_note)

    normalized_value: float | None = None
    normalized_unit: str | None = None
    note_text = ""

    if family == FAMILY_TEMPERATURE or family == FAMILY_TEMPERATURE_DELTA:
        target = "K" if is_delta else default_target_unit(FAMILY_TEMPERATURE)
        conversion = convert_value(
            numeric_value,
            raw_unit or ("Δ°C" if is_delta else "°C"),
            target,
            is_delta=is_delta,
        )
        if conversion["ok"]:
            normalized_value = conversion["value"]
            normalized_unit = conversion["unit"]
            note_text = conversion["conversionNote"]
            if is_delta:
                note_parts.append("已按温差/温度区间处理（isDelta=True），不添加 273.15。")
        else:
            normalized_value = numeric_value
            normalized_unit = canonical or raw_unit
            note_text = f"未换算：{conversion['error']} {conversion['conversionNote']}".strip()

    elif family in ("pressure", "time", "power", "memory", "frequency"):
        target = default_target_unit(family)
        conversion = convert_value(numeric_value, raw_unit, target)
        if conversion["ok"]:
            normalized_value = conversion["value"]
            normalized_unit = conversion["unit"]
            note_text = conversion["conversionNote"]
        else:
            normalized_value = numeric_value
            normalized_unit = canonical or raw_unit
            note_text = f"未换算：{conversion['error']} {conversion['conversionNote']}".strip()

    elif family == FAMILY_PCT_FS:
        normalized_value = numeric_value
        normalized_unit = canonical or "%FS"
        note_text = (
            "相对满量程误差 %FS 已保留原单位；换算为绝对压力必须同时提供满量程值、"
            "满量程压力单位与满量程定义。"
        )

    elif family == FAMILY_PCT_READING:
        normalized_value = numeric_value
        normalized_unit = canonical or "%Reading"
        note_text = (
            "读数百分比 %Reading 已保留原单位；不得与 %FS 直接互转，"
            "也不得在缺少读数基准时换算为绝对单位。"
        )

    elif family == FAMILY_PERCENT:
        normalized_value = numeric_value
        normalized_unit = canonical or "%"
        note_text = "普通百分比保留原单位，未与 %FS / %Reading 混用。"

    elif family == FAMILY_DIMENSIONLESS:
        normalized_value = numeric_value
        normalized_unit = ""
        if not note_text:
            note_text = "无量纲数值，无需单位换算。"

    else:
        normalized_value = numeric_value
        normalized_unit = raw_unit or canonical
        if note_text == "":
            note_text = "未识别的单位，保留原始数值与单位，未做换算。"

    if note_text:
        note_parts.append(note_text)
    conversion_note = " ".join(part for part in note_parts if part).strip()

    return {
        "rawValue": raw,
        "numericValue": numeric_value,
        "numericMin": numeric_min,
        "numericMax": numeric_max,
        "isRange": is_range,
        "isSymmetricTolerance": is_symmetric,
        "sign": sign,
        "precision": precision,
        "unit": canonical if raw_unit else ("" if raw_unit == "" else None),
        "unitFamily": family,
        "isDelta": is_delta,
        "normalizedValue": normalized_value,
        "normalizedUnit": normalized_unit,
        "conversionNote": conversion_note,
        "parseStatus": "ok",
    }


def parse_scientific_value(raw: str, *, metric_name: str = "") -> dict:
    """Parse a single scientific value expression while preserving its raw form."""
    raw_text = "" if raw is None else str(raw)
    raw_value = raw_text
    text = _strip_trailing_punctuation(raw_text.strip())
    if text.lower() in _MISSING_TOKENS:
        return _empty_result(
            raw_value,
            "missing",
            "原始值缺失（未报告/未给出），必须保留缺失状态，禁止写为 0。",
        )

    body = text
    metric = metric_name or ""
    comparator = ""
    extra_notes: list[str] = []

    # Special case: "95% CI" / "95%CI [0.14, 0.22]"
    ci_match = _CI_RE.match(body)
    if ci_match:
        parsed_num = _parse_number_token(ci_match.group("num"))
        if parsed_num is not None:
            value, precision, sign = parsed_num
            rest = ci_match.group("rest").strip()
            extra = "置信水平表达（95% CI 标签），百分比单位 %。"
            if rest:
                extra += " 其余区间信息保留于 rawValue。"
            return _normalize_parsed(
                raw=raw_value,
                metric_name=metric or "CI",
                numeric_value=value,
                numeric_min=value,
                numeric_max=value,
                is_range=False,
                is_symmetric=False,
                sign=sign,
                precision=precision,
                unit_raw="%",
                extra_note=extra,
            )

    metric_match = _METRIC_PREFIX.match(body)
    if metric_match:
        candidate = metric_match.group("metric").strip()
        if candidate.lower() not in _METRIC_STOPWORDS and len(candidate) <= 32:
            metric = metric or candidate
            comparator = metric_match.group("op") or ""
            body = metric_match.group("rest").strip()

    if comparator in _INEQUALITY_OPS:
        extra_notes.append(f"不等式/阈值表达（{comparator}），数值为阈值而非精确测量值。")
    elif comparator in _APPROX_OPS:
        extra_notes.append(f"近似表达（{comparator}）。")

    # Leading comparator without metric (e.g. "< 0.05")
    if body[:1] in ("<", ">", "≤", "≥"):
        comparator = body[0]
        body = body[1:].strip()
        extra_notes.append(f"不等式/阈值表达（{comparator}）。")

    # "between 15 and 35 °C"
    between_match = _BETWEEN_RE.match(body)
    if between_match:
        first = _parse_number_token(between_match.group("num1"))
        second = _parse_number_token(between_match.group("num2"))
        unit = between_match.group("unit2") or between_match.group("unit1") or ""
        if first and second:
            value1, prec1, _ = first
            value2, prec2, _ = second
            low, high = (value1, value2) if value1 <= value2 else (value2, value1)
            sign = "-" if low < 0 else ""
            return _normalize_parsed(
                raw=raw_value,
                metric_name=metric,
                numeric_value=(value1 + value2) / 2.0,
                numeric_min=low,
                numeric_max=high,
                is_range=True,
                is_symmetric=False,
                sign=sign,
                precision=max(prec1, prec2),
                unit_raw=unit,
                extra_note=" ".join(extra_notes),
            )

    # Range expressions: 0.5–2.5 V / -20 to 60 °C / 15 °C 到 35 °C
    range_match = _RANGE_RE.match(body)
    if range_match:
        first = _parse_number_token(range_match.group("num1"))
        second = _parse_number_token(range_match.group("num2"))
        if first and second:
            value1, prec1, _ = first
            value2, prec2, _ = second
            low, high = (value1, value2) if value1 <= value2 else (value2, value1)
            unit = range_match.group("unit2") or range_match.group("unit1") or ""
            if not unit:
                return {
                    **_empty_result(
                        raw_value,
                        "ambiguous",
                        "范围表达缺少单位，无法确定量纲；已保留原始表达式。",
                    ),
                    "numericMin": low,
                    "numericMax": high,
                    "isRange": True,
                    "precision": max(prec1, prec2),
                }
            sign = "-" if low < 0 else ""
            return _normalize_parsed(
                raw=raw_value,
                metric_name=metric,
                numeric_value=(value1 + value2) / 2.0,
                numeric_min=low,
                numeric_max=high,
                is_range=True,
                is_symmetric=False,
                sign=sign,
                precision=max(prec1, prec2),
                unit_raw=unit,
                extra_note=" ".join(extra_notes),
            )

    # Centre ± tolerance: 0.5 ± 0.02 kPa
    center_match = _PM_CENTER_RE.match(body)
    if center_match:
        first = _parse_number_token(center_match.group("num"))
        second = _parse_number_token(center_match.group("num2"))
        if first and second:
            center, _, _ = first
            tolerance, tol_prec, _ = second
            unit = center_match.group("unit") or ""
            return _normalize_parsed(
                raw=raw_value,
                metric_name=metric,
                numeric_value=center,
                numeric_min=center - abs(tolerance),
                numeric_max=center + abs(tolerance),
                is_range=False,
                is_symmetric=True,
                sign="±",
                precision=tol_prec,
                unit_raw=unit,
                extra_note=" ".join(extra_notes),
            )

    # Leading ± tolerance: ±0.05 Pa
    pm_match = _PM_PREFIX_RE.match(body)
    if pm_match:
        parsed_num = _parse_number_token(pm_match.group("num"))
        if parsed_num is not None:
            magnitude, precision, _ = parsed_num
            magnitude = abs(magnitude)
            unit = pm_match.group("unit") or ""
            return _normalize_parsed(
                raw=raw_value,
                metric_name=metric,
                numeric_value=magnitude,
                numeric_min=-magnitude,
                numeric_max=magnitude,
                is_range=False,
                is_symmetric=True,
                sign="±",
                precision=precision,
                unit_raw=unit,
                extra_note=" ".join(extra_notes),
            )

    # Single scalar value with optional unit
    number_match = _NUM_RE.match(body)
    if number_match:
        parsed_num = _parse_number_token(number_match.group("num"))
        if parsed_num is not None:
            value, precision, sign = parsed_num
            tail = body[number_match.end():]
            unit, remainder = _extract_unit_tail(tail)
            remainder_stripped = remainder.strip()
            # Any leftover that contains another number / ± indicates ambiguity
            if remainder_stripped and (
                re.search(r"\d", remainder_stripped) or "±" in remainder_stripped
            ):
                return {
                    **_empty_result(
                        raw_value,
                        "ambiguous",
                        "表达式中包含多个未结构化的数值/单位，无法可靠解析；已保留原始表达式。",
                    ),
                    "numericValue": value,
                    "numericMin": value,
                    "numericMax": value,
                    "precision": precision,
                }
            if remainder_stripped and not unit:
                # trailing words without any unit -> treat as ambiguous if it
                # looks like a unit was expected but missing
                pass
            return _normalize_parsed(
                raw=raw_value,
                metric_name=metric,
                numeric_value=value,
                numeric_min=value,
                numeric_max=value,
                is_range=False,
                is_symmetric=False,
                sign=sign if sign == "-" else ("+" if sign == "+" else ""),
                precision=precision,
                unit_raw=unit,
                extra_note=" ".join(extra_notes),
            )

    # No parsable numeric token
    if re.search(r"\d", body) or "±" in body:
        return _empty_result(
            raw_value,
            "ambiguous",
            "包含数字/符号但无法确定数值表达式结构；已保留原始表达式。",
        )
    return _empty_result(
        raw_value,
        "non_numeric",
        "非数值表达，无法提取数值；已保留原始文本。",
    )


def format_preserving_precision(value: float, precision: int | None) -> str:
    """Format *value* keeping the reported number of decimal places."""
    if value is None:
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isnan(number) or math.isinf(number):
        return str(number)
    if precision is None:
        text = f"{number:.12g}"
        return text
    try:
        digits = max(0, int(precision))
    except (TypeError, ValueError):
        digits = 0
    text = f"{number:.{digits}f}"
    # avoid "-0.00"
    if text.startswith("-") and float(text) == 0.0:
        text = text[1:]
    return text


def build_value_record(
    raw: str,
    *,
    field: str,
    page_number: int | None = None,
    quote: str = "",
    fs_span_value: float | None = None,
    fs_span_unit: str | None = None,
    fs_definition: str | None = None,
) -> dict:
    """Create a permanent, provenance-preserving value record."""
    parsed = parse_scientific_value(raw, metric_name=field)
    record = dict(parsed)
    record.update(
        {
            "field": field,
            "pageNumber": page_number,
            "quote": quote,
            "rawValue": parsed["rawValue"],
            "rawUnit": parsed["unit"],
            "fsSpanValue": fs_span_value,
            "fsSpanUnit": fs_span_unit,
            "fsDefinition": fs_definition,
        }
    )

    # Preserve the literal unit spelling as it appeared in the source text.
    literal_units = re.findall(_UNIT_REGEX, "" if raw is None else str(raw), re.IGNORECASE)
    record["rawUnitText"] = literal_units[-1].strip() if literal_units else (parsed["unit"] or "")

    steps: list[dict] = []
    if parsed["parseStatus"] == "ok":
        steps.append(
            {
                "step": "canonicalize_and_normalize",
                "fromUnit": parsed["unit"],
                "toUnit": parsed["normalizedUnit"],
                "rawValue": parsed["rawValue"],
                "numericValue": parsed["numericValue"],
                "normalizedValue": parsed["normalizedValue"],
                "note": parsed["conversionNote"],
            }
        )
        canonical_unit = canonicalize_unit(parsed["unit"] or "")
        if canonical_unit == "%FS" and parsed["numericValue"] is not None:
            fs_conversion = convert_value(
                parsed["numericValue"],
                "%FS",
                "kPa",
                fs_span_value=fs_span_value,
                fs_span_unit=fs_span_unit,
                fs_definition=fs_definition,
            )
            record["fsConversion"] = fs_conversion
            steps.append(
                {
                    "step": "fs_absolute_conversion",
                    "fromUnit": "%FS",
                    "toUnit": fs_conversion["unit"],
                    "ok": fs_conversion["ok"],
                    "value": fs_conversion["value"],
                    "error": fs_conversion["error"],
                    "note": fs_conversion["conversionNote"],
                    "formula": fs_conversion["formula"],
                }
            )
    record["conversionProcess"] = steps
    record["source"] = {
        "field": field,
        "pageNumber": page_number,
        "quote": quote,
    }
    return record


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------

_METRIC_NAMES = (
    "maximum absolute error",
    "maximum error",
    "mean absolute error",
    "root mean square error",
    "root-mean-square error",
    "average absolute error",
    "R²",
    "R2",
    "R^2",
    "RMSE",
    "MAE",
    "MAPE",
    "MSE",
    "P95",
    "P99",
    "CI",
    "BIAS",
    "SD",
    "SE",
    "F1",
    "AUC",
    "Max",
    "最大误差",
    "平均绝对误差",
    "均方根误差",
    "均方误差",
    "决定系数",
    "ΔT",
    "ΔP",
    "ΔV",
    "pH",
    "p",
    "n",
    "N",
    "t",
    "z",
    "F",
)
# Longest first so RMSE doesn't get clipped to MSE, R² before R2 etc.
_METRIC_NAMES_SORTED = sorted(set(_METRIC_NAMES), key=len, reverse=True)
_METRIC_NAME_REGEX = "(?:" + "|".join(
    re.escape(name) for name in _METRIC_NAMES_SORTED
) + ")"

_METRIC_MATCH_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<metric>" + _METRIC_NAME_REGEX + r")\s*"
    r"(?P<op>:=|<=|>=|≤|≥|≈|~|=|<|>|:|为|约为|小于|大于|不超过|不低于)\s*"
    r"(?P<num>" + _NUM_TOKEN + r")"
    r"(?:\s*(?P<unit>" + _UNIT_REGEX + r"))?",
    re.IGNORECASE,
)
_CI_MATCH_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<num>" + _NUM_TOKEN + r")\s*%\s*CI(?![A-Za-z])",
    re.IGNORECASE,
)
_RANGE_MATCH_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<num1>" + _NUM_TOKEN + r")\s*"
    r"(?P<unit1>" + _UNIT_REGEX + r")?\s*"
    r"(?:–|—|~|～|至|到|\bto\b)\s*"
    r"(?P<num2>" + _NUM_TOKEN + r")\s*"
    r"(?P<unit2>" + _UNIT_REGEX + r")",
    re.IGNORECASE,
)
_PM_CENTER_MATCH_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<num>" + _NUM_TOKEN + r")\s*±\s*"
    r"(?P<num2>" + _NUM_TOKEN + r")"
    r"(?:\s*(?P<unit>" + _UNIT_REGEX + r"))?",
    re.IGNORECASE,
)
_PM_PREFIX_MATCH_RE = re.compile(
    r"±\s*(?P<num>" + _NUM_TOKEN + r")"
    r"(?:\s*(?P<unit>" + _UNIT_REGEX + r"))?",
    re.IGNORECASE,
)
_SCI_MATCH_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<num>" + _SCI_TOKEN + r")"
    r"(?:\s*(?P<unit>" + _UNIT_REGEX + r"))?",
    re.IGNORECASE,
)
_GENERIC_MATCH_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<num>" + _NUM_TOKEN + r")\s*"
    r"(?P<unit>" + _UNIT_REGEX + r")",
    re.IGNORECASE,
)


def _clean_match_text(raw: str) -> str:
    return raw.strip(" \t\r\n,;，；。")


def extract_all_measurements(text: str) -> list[dict]:
    """Extract every scientific measurement expression from *text*.

    The extractor keeps ranges, ``±`` errors, inequality thresholds, confidence
    labels, scientific notation and metric assignments intact instead of
    truncating them to bare numbers.
    """
    if not text:
        return []
    source = str(text)
    candidates: list[tuple[int, int, str, str]] = []

    def add(pattern: re.Pattern, metric_from_group: bool = False) -> None:
        for match in pattern.finditer(source):
            raw = _clean_match_text(match.group(0))
            if not raw:
                continue
            start = match.start()
            end = start + len(match.group(0).rstrip(" \t\r\n,;，；。"))
            metric = ""
            if metric_from_group:
                try:
                    metric = match.group("metric") or ""
                except IndexError:
                    metric = ""
            candidates.append((start, end, raw, metric))

    add(_CI_MATCH_RE)
    add(_METRIC_MATCH_RE, metric_from_group=True)
    add(_RANGE_MATCH_RE)
    add(_PM_CENTER_MATCH_RE)
    add(_PM_PREFIX_MATCH_RE)
    add(_SCI_MATCH_RE)
    add(_GENERIC_MATCH_RE)

    # Prefer longest match at the earliest position; drop overlapping matches.
    candidates.sort(key=lambda item: (item[0], -(item[1] - item[0]), -len(item[2])))
    selected: list[tuple[int, int, str, str]] = []
    last_end = -1
    for start, end, raw, metric in candidates:
        if start < last_end:
            continue
        # Drop exact duplicates
        if selected and selected[-1][0] == start and selected[-1][2] == raw:
            continue
        selected.append((start, end, raw, metric))
        last_end = end

    results: list[dict] = []
    for start, end, raw, metric in selected:
        if not metric and re.match(r"^\s*±", raw):
            metric = ""
        parsed = parse_scientific_value(raw, metric_name=metric)
        item = dict(parsed)
        item.update(
            {
                "raw": raw,
                "metric": metric,
                "metricName": metric,
                "start": start,
                "end": end,
                "context": source[max(0, start - 30): min(len(source), end + 30)],
            }
        )
        results.append(item)
    return results


__all__ = [
    "parse_scientific_value",
    "format_preserving_precision",
    "build_value_record",
    "extract_all_measurements",
]
