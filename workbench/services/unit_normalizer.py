"""Reliable engineering-unit normalization and conversion for ResearchFlow P3.

Design rules:

* All physical conversions are executed by :mod:`pint` (``UnitRegistry``).
  A few families are handled explicitly on top of ``pint`` because they need
  semantic context that a pure dimensional engine cannot infer:

  - memory uses binary multiples (``1 KB = 1024 B``);
  - temperature distinguishes **absolute** temperature from a **delta**
    (``10 °C`` delta == ``10 K`` delta, not ``283.15 K``);
  - relative error units (``%FS`` / ``%Reading``) are *not* physical units and
    are never converted to absolute pressure without complete full-scale
    context; ``%FS`` and ``%Reading`` are never inter-converted.

Public API
----------
``canonicalize_unit(unit)``
``unit_family(unit)``
``convert_value(value, from_unit, to_unit, *, is_delta=False, fs_span_value=None,
                fs_span_unit=None, fs_definition=None)``
``default_target_unit(family)``
"""

from __future__ import annotations

from typing import Any

import pint


_UREG = pint.UnitRegistry()

# ---------------------------------------------------------------------------
# Canonical units and families
# ---------------------------------------------------------------------------

FAMILY_PRESSURE = "pressure"
FAMILY_TEMPERATURE = "temperature"
FAMILY_TEMPERATURE_DELTA = "temperature_delta"
FAMILY_TIME = "time"
FAMILY_POWER = "power"
FAMILY_MEMORY = "memory"
FAMILY_FREQUENCY = "frequency"
FAMILY_PCT_FS = "pct_fs"
FAMILY_PCT_READING = "pct_reading"
FAMILY_PERCENT = "percent"
FAMILY_DIMENSIONLESS = "dimensionless"
FAMILY_UNKNOWN = "unknown"

FAMILIES = (
    FAMILY_PRESSURE,
    FAMILY_TEMPERATURE,
    FAMILY_TEMPERATURE_DELTA,
    FAMILY_TIME,
    FAMILY_POWER,
    FAMILY_MEMORY,
    FAMILY_FREQUENCY,
    FAMILY_PCT_FS,
    FAMILY_PCT_READING,
    FAMILY_PERCENT,
    FAMILY_DIMENSIONLESS,
    FAMILY_UNKNOWN,
)

# canonical unit -> family
_UNIT_FAMILY = {
    "Pa": FAMILY_PRESSURE,
    "kPa": FAMILY_PRESSURE,
    "MPa": FAMILY_PRESSURE,
    "hPa": FAMILY_PRESSURE,
    "mbar": FAMILY_PRESSURE,
    "bar": FAMILY_PRESSURE,
    "psi": FAMILY_PRESSURE,
    "°C": FAMILY_TEMPERATURE,
    "K": FAMILY_TEMPERATURE,
    "Δ°C": FAMILY_TEMPERATURE_DELTA,
    "ΔK": FAMILY_TEMPERATURE_DELTA,
    "s": FAMILY_TIME,
    "ms": FAMILY_TIME,
    "μs": FAMILY_TIME,
    "W": FAMILY_POWER,
    "mW": FAMILY_POWER,
    "μW": FAMILY_POWER,
    "B": FAMILY_MEMORY,
    "KB": FAMILY_MEMORY,
    "MB": FAMILY_MEMORY,
    "Hz": FAMILY_FREQUENCY,
    "kHz": FAMILY_FREQUENCY,
    "MHz": FAMILY_FREQUENCY,
    "%FS": FAMILY_PCT_FS,
    "%Reading": FAMILY_PCT_READING,
    "%": FAMILY_PERCENT,
    "": FAMILY_DIMENSIONLESS,
}

_DEFAULT_TARGETS = {
    FAMILY_PRESSURE: "kPa",
    FAMILY_TEMPERATURE: "°C",
    FAMILY_TEMPERATURE_DELTA: "K",
    FAMILY_TIME: "ms",
    FAMILY_POWER: "mW",
    FAMILY_MEMORY: "KB",
    FAMILY_FREQUENCY: "Hz",
    FAMILY_PCT_FS: "%FS",
    FAMILY_PCT_READING: "%Reading",
    FAMILY_PERCENT: "%",
    FAMILY_DIMENSIONLESS: "",
    FAMILY_UNKNOWN: None,
}

# pint spellings for canonical units
_PINT_NAMES = {
    "Pa": "Pa",
    "kPa": "kPa",
    "MPa": "MPa",
    "hPa": "hPa",
    "mbar": "mbar",
    "bar": "bar",
    "psi": "psi",
    "s": "s",
    "ms": "ms",
    "μs": "us",
    "W": "W",
    "mW": "mW",
    "μW": "uW",
    "Hz": "Hz",
    "kHz": "kHz",
    "MHz": "MHz",
}

_MEMORY_BYTES = {"B": 1, "KB": 1024, "MB": 1024 * 1024}

# explicit alias table (compact lowercase form without spaces)
_ALIASES = {
    # temperature
    "°c": "°C",
    "℃": "°C",
    "degc": "°C",
    "deg c": "°C",
    "celsius": "°C",
    "k": "K",
    "kelvin": "K",
    "δ°c": "Δ°C",
    "δ℃": "Δ°C",
    "δc": "Δ°C",
    "δk": "ΔK",
    "δ°c": "Δ°C",
    "delta°c": "Δ°C",
    "deltac": "Δ°C",
    "deltak": "ΔK",
    "delta_k": "ΔK",
    "℃δ": "Δ°C",
    # pressure
    "pa": "Pa",
    "pascal": "Pa",
    "kpa": "kPa",
    "kilopascal": "kPa",
    "mpa": "MPa",
    "megapascal": "MPa",
    "hpa": "hPa",
    "hectopascal": "hPa",
    "mbar": "mbar",
    "millibar": "mbar",
    "bar": "bar",
    "psi": "psi",
    # time
    "s": "s",
    "sec": "s",
    "second": "s",
    "seconds": "s",
    "ms": "ms",
    "msec": "ms",
    "millisecond": "ms",
    "milliseconds": "ms",
    "μs": "μs",
    "µs": "μs",
    "us": "μs",
    "microsecond": "μs",
    "microseconds": "μs",
    # power (checked separately for case-sensitive MW)
    "w": "W",
    "watt": "W",
    "watts": "W",
    "mw": "mW",
    "milliwatt": "mW",
    "μw": "μW",
    "µw": "μW",
    "uw": "μW",
    "microwatt": "μW",
    # memory
    "b": "B",
    "byte": "B",
    "bytes": "B",
    "kb": "KB",
    "kib": "KB",
    "kilobyte": "KB",
    "kilobytes": "KB",
    "mb": "MB",
    "mib": "MB",
    "megabyte": "MB",
    "megabytes": "MB",
    # frequency
    "hz": "Hz",
    "hertz": "Hz",
    "khz": "kHz",
    "kilohertz": "kHz",
    "mhz": "MHz",
    "megahertz": "MHz",
    # relative percentages
    "%": "%",
    "percent": "%",
    "pct": "%",
    "%fs": "%FS",
    "%f.s.": "%FS",
    "%f.s": "%FS",
    "%fullscale": "%FS",
    "%full-scale": "%FS",
    "%full_scale": "%FS",
    "%offullscale": "%FS",
    "%offull-scale": "%FS",
    "percentfs": "%FS",
    "%reading": "%Reading",
    "%rd": "%Reading",
    "%ofreading": "%Reading",
    "%ofreadingvalue": "%Reading",
    # dimensionless
    "": "",
    "1": "",
    "dimensionless": "",
    "ratio": "",
    "unitless": "",
    "无": "",
    "无量纲": "",
}


def _clean_unit_text(unit: Any) -> str:
    if unit is None:
        return ""
    text = str(unit).strip()
    text = text.replace("％", "%")
    # normalize micro sign U+00B5 to Greek mu U+03BC
    text = text.replace("\u00b5", "\u03bc")
    text = text.replace("\u2126", "Ω")
    return text


def canonicalize_unit(unit: str) -> str:
    """Return the canonical spelling of *unit* (or the trimmed input if unknown)."""
    text = _clean_unit_text(unit)
    if not text:
        return ""
    compact = "".join(text.split())
    # keep the original internal spacing in "deg c" style aliases
    low = compact.lower()

    # Case-sensitive guard: MW/kW/GW are megawatt/kilowatt/gigawatt, not mW.
    if compact in ("MW", "kW", "GW", "TW"):
        return compact

    delta_aliases = {
        "δ°c": "Δ°C",
        "δ℃": "Δ°C",
        "δc": "Δ°C",
        "δk": "ΔK",
        "δ°c": "Δ°C",
        "delta°c": "Δ°C",
        "delta℃": "Δ°C",
        "deltac": "Δ°C",
        "deltak": "ΔK",
        "delta_k": "ΔK",
        "delta_kelvin": "ΔK",
        "δ:℃": "Δ°C",
    }
    if low in delta_aliases:
        return delta_aliases[low]

    # "% FS" / "% F.S." etc.
    if low.startswith("%"):
        rest = low[1:]
        if rest in ("fs", "f.s.", "f.s", "fullscale", "full-scale", "full_scale",
                    "of full scale", "offullscale"):
            return "%FS"
        if rest in ("reading", "rd", "ofreading"):
            return "%Reading"

    if low in _ALIASES:
        return _ALIASES[low]

    # %FS with spacing/degree variants e.g. "% FS"
    if compact in ("%FS", "%fs"):
        return "%FS"
    if compact in ("%Reading", "%reading"):
        return "%Reading"

    # Additive/multiplicative unit strings with whitespace removed
    if low == "℃":
        return "°C"

    # Unknown: keep the stripped original spelling (whitespace collapsed).
    return " ".join(text.split())


def unit_family(unit: str) -> str:
    """Return the semantic family of *unit*."""
    canonical = canonicalize_unit(unit)
    return _UNIT_FAMILY.get(canonical, FAMILY_UNKNOWN)


def default_target_unit(family: str) -> str | None:
    """Preferred normalization target for a family (``None`` if unknown)."""
    return _DEFAULT_TARGETS.get(family)


# ---------------------------------------------------------------------------
# Conversion helpers
# ---------------------------------------------------------------------------

def _result(
    *,
    ok: bool,
    value: float | None = None,
    unit: str | None = None,
    formula: str | None = None,
    note: str = "",
    error: str | None = None,
) -> dict:
    return {
        "ok": ok,
        "value": value,
        "unit": unit,
        "formula": formula,
        "conversionNote": note,
        "error": error,
        "engine": "pint",
    }


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _pint_convert(value: float, from_canon: str, to_canon: str) -> float:
    from_name = _PINT_NAMES[from_canon]
    to_name = _PINT_NAMES[to_canon]
    quantity = _UREG.Quantity(value, from_name)
    return float(quantity.to(to_name).magnitude)


def _pint_factor(from_canon: str, to_canon: str) -> float:
    from_name = _PINT_NAMES[from_canon]
    to_name = _PINT_NAMES[to_canon]
    return float(_UREG.Quantity(1.0, from_name).to(to_name).magnitude)


def _fs_context_problem(
    fs_span_value: float | None,
    fs_span_unit: str | None,
    fs_definition: str | None,
) -> str | None:
    """Return a human readable problem if full-scale context is incomplete."""
    problems: list[str] = []
    span = _as_float(fs_span_value)
    if span is None or span <= 0:
        problems.append("fs_span_value 必须为正数")
    span_unit_canon = canonicalize_unit(fs_span_unit or "")
    if not span_unit_canon or unit_family(span_unit_canon) != FAMILY_PRESSURE:
        problems.append("fs_span_unit 必须为压力单位（Pa/kPa/MPa/hPa/mbar/bar/psi）")
    if not (fs_definition and str(fs_definition).strip()):
        problems.append("fs_definition 不能为空")
    if problems:
        return "；".join(problems)
    return None


def _temp_convert(value: float, from_canon: str, to_canon: str, *, is_delta: bool) -> tuple[float, str, str]:
    """Convert temperature with explicit absolute/delta semantics."""
    from_base = "°C" if from_canon.startswith("Δ") else from_canon
    to_base = "°C" if to_canon.startswith("Δ") else to_canon

    if is_delta:
        # Delta °C and delta K have identical magnitude.
        result = value
        formula = f"{value:g} {from_canon} (温差) = {result:g} {to_canon}"
        note = (
            "温差/温度区间采用线性换算：1 Δ°C = 1 ΔK，"
            "不添加 273.15 绝对温度偏移（例如 ΔT=10 °C = 10 K）。"
        )
        return result, formula, note

    if from_base == "°C":
        kelvin = value + 273.15
        from_desc = f"{value:g} °C + 273.15"
    else:
        kelvin = value
        from_desc = f"{value:g} K"

    if to_base == "K":
        result = kelvin
        formula = f"{from_desc} = {result:.12g} K"
    else:
        result = kelvin - 273.15
        formula = f"{from_desc} - 273.15 = {result:.12g} °C"
    note = "绝对温度按 T(K) = t(°C) + 273.15 进行偏移换算。"
    return result, formula, note


def convert_value(
    value: float,
    from_unit: str,
    to_unit: str,
    *,
    is_delta: bool = False,
    fs_span_value: float | None = None,
    fs_span_unit: str | None = None,
    fs_definition: str | None = None,
) -> dict:
    """Convert *value* between engineering units.

    Returns ``{ok, value, unit, formula, conversionNote, error, engine}``.
    ``%FS``/``%Reading`` conversions never happen unless explicitly allowed by
    the rules below, and ``%FS`` <-> absolute pressure requires a complete
    full-scale context (positive span value, pressure span unit, definition).
    """
    number = _as_float(value)
    if number is None:
        return _result(
            ok=False,
            error="INVALID_VALUE",
            note="待换算数值不是有限数字。",
        )

    raw_from = _clean_unit_text(from_unit)
    raw_to = _clean_unit_text(to_unit)
    from_canon = canonicalize_unit(raw_from)
    to_canon = canonicalize_unit(raw_to)
    from_family = _UNIT_FAMILY.get(from_canon, FAMILY_UNKNOWN)
    to_family = _UNIT_FAMILY.get(to_canon, FAMILY_UNKNOWN)

    if from_family == FAMILY_UNKNOWN:
        return _result(
            ok=False,
            error="UNKNOWN_UNIT",
            note=f"无法识别来源单位 “{raw_from}”，拒绝换算。",
        )
    if to_family == FAMILY_UNKNOWN:
        return _result(
            ok=False,
            error="UNKNOWN_UNIT",
            note=f"无法识别目标单位 “{raw_to}”，拒绝换算。",
        )

    # --- temperature (absolute vs delta) ---------------------------------
    if from_family in (FAMILY_TEMPERATURE, FAMILY_TEMPERATURE_DELTA) or to_family in (
        FAMILY_TEMPERATURE,
        FAMILY_TEMPERATURE_DELTA,
    ):
        if from_family not in (FAMILY_TEMPERATURE, FAMILY_TEMPERATURE_DELTA) or to_family not in (
            FAMILY_TEMPERATURE,
            FAMILY_TEMPERATURE_DELTA,
        ):
            return _result(
                ok=False,
                error="INCOMPATIBLE_UNITS",
                note=(
                    f"温度单位 {from_canon} 不能直接换算为 {to_canon}；"
                    "温度只与温度（绝对或温差）互换。"
                ),
            )
        delta_mode = bool(
            is_delta
            or from_family == FAMILY_TEMPERATURE_DELTA
            or to_family == FAMILY_TEMPERATURE_DELTA
        )
        converted, formula, note = _temp_convert(
            number, from_canon, to_canon, is_delta=delta_mode
        )
        return _result(
            ok=True,
            value=converted,
            unit=to_canon,
            formula=formula,
            note=note,
        )

    # --- %FS / %Reading safety rules -------------------------------------
    pct_families = (FAMILY_PCT_FS, FAMILY_PCT_READING)
    if from_family in pct_families or to_family in pct_families:
        # %FS <-> absolute pressure is the ONLY cross-family conversion that
        # may be allowed, and only with complete full-scale context.
        fs_pressure_pair = {from_family, to_family} == {
            FAMILY_PCT_FS,
            FAMILY_PRESSURE,
        }

        if from_family != to_family and not fs_pressure_pair:
            specifically_forbidden = {
                FAMILY_PCT_FS,
                FAMILY_PCT_READING,
            } == {from_family, to_family}
            if specifically_forbidden:
                note = (
                    "%FS（相对满量程）与 %Reading（相对读数）语义不同，"
                    "绝不允许直接互转。"
                )
            elif FAMILY_PCT_FS in (from_family, to_family) and (
                FAMILY_PERCENT in (from_family, to_family)
                or FAMILY_DIMENSIONLESS in (from_family, to_family)
            ):
                note = "%FS 是相对满量程的专用误差表示，不能当作普通百分比换算。"
            elif FAMILY_PCT_READING in (from_family, to_family):
                note = "%Reading 必须依赖读数基准，不能与其它单位直接互换。"
            else:
                note = f"{from_canon} 与 {to_canon} 不属于同一可换算语义。"
            return _result(ok=False, error="INCOMPATIBLE_UNITS", note=note)

        # same relative family but different spellings impossible after canonicalization
        if from_family == FAMILY_PCT_READING:
            if from_canon == to_canon:
                return _result(
                    ok=True,
                    value=number,
                    unit=to_canon,
                    formula=None,
                    note=(
                        "单位一致（%Reading），无需换算；读数百分比依赖具体读数，"
                        "不能换算为绝对单位。"
                    ),
                )
            return _result(
                ok=False,
                error="INCOMPATIBLE_UNITS",
                note="%Reading 不能与其他单位直接互换。",
            )

        # FAMILY_PCT_FS: only allowed with absolute pressure + FS context,
        # or identity.
        if from_family == to_family == FAMILY_PCT_FS:
            return _result(
                ok=True,
                value=number,
                unit=to_canon,
                formula=None,
                note=(
                    "单位一致（%FS），无需换算；若需换算为绝对压力，"
                    "必须提供满量程值、满量程压力单位与定义。"
                ),
            )

        other_family = to_family if from_family == FAMILY_PCT_FS else from_family
        if other_family != FAMILY_PRESSURE:
            return _result(
                ok=False,
                error="INCOMPATIBLE_UNITS",
                note=f"%FS 只能与绝对压力在有满量程上下文时换算，不能与 {to_canon if from_family == FAMILY_PCT_FS else from_canon} 互换。",
            )

        context_problem = _fs_context_problem(fs_span_value, fs_span_unit, fs_definition)
        if context_problem is not None:
            return _result(
                ok=False,
                error="MISSING_FS_CONTEXT",
                note=(
                    "%FS 与绝对压力换算缺少完整满量程上下文（必须同时提供 "
                    f"fs_span_value > 0、fs_span_unit 为压力单位、fs_definition 非空）：{context_problem}"
                ),
            )

        span = float(fs_span_value)  # validated above
        definition = str(fs_definition).strip()

        if from_family == FAMILY_PCT_FS and to_family == FAMILY_PRESSURE:
            # span in target unit
            span_in_target = _pint_convert(span, canonicalize_unit(fs_span_unit), to_canon)
            converted = number / 100.0 * span_in_target
            formula = (
                f"{number:g} %FS / 100 × {span:g} {canonicalize_unit(fs_span_unit)}"
                f" = {converted:.12g} {to_canon}"
            )
            note = (
                f"已使用满量程上下文换算：满量程 = {span:g} {canonicalize_unit(fs_span_unit)}，"
                f"定义：{definition}。%FS 表示相对满量程的百分比误差。"
            )
            return _result(ok=True, value=converted, unit=to_canon, formula=formula, note=note)

        # pressure -> %FS
        span_in_source = _pint_convert(span, canonicalize_unit(fs_span_unit), from_canon)
        converted = number / span_in_source * 100.0
        formula = (
            f"{number:g} {from_canon} / {span_in_source:.12g} {from_canon}"
            f" × 100 = {converted:.12g} %FS"
        )
        note = (
            f"已使用满量程上下文换算：满量程 = {span:g} {canonicalize_unit(fs_span_unit)}，"
            f"定义：{definition}。结果表示相对满量程的百分比。"
        )
        return _result(ok=True, value=converted, unit=to_canon, formula=formula, note=note)

    # --- ordinary families -------------------------------------------------
    if from_family != to_family:
        return _result(
            ok=False,
            error="INCOMPATIBLE_UNITS",
            note=(
                f"单位家族不兼容：{from_canon}（{from_family}）与 "
                f"{to_canon}（{to_family}）不能直接换算。"
            ),
        )

    if from_canon == to_canon:
        identity_note = f"单位一致（{to_canon}），无需换算。"
        if from_family == FAMILY_MEMORY:
            identity_note += "存储单位按二进制换算：1 KB = 1024 B（非 SI 千进制）。"
        return _result(
            ok=True,
            value=number,
            unit=to_canon,
            formula=None,
            note=identity_note,
        )

    if from_family == FAMILY_MEMORY:
        from_factor = _MEMORY_BYTES[from_canon]
        to_factor = _MEMORY_BYTES[to_canon]
        converted = number * from_factor / to_factor
        formula = f"{number:g} {from_canon} × {from_factor} / {to_factor} = {converted:.12g} {to_canon}"
        note = "存储单位按二进制换算：1 KB = 1024 B，1 MB = 1024 KB（非 SI 千进制）。"
        return _result(ok=True, value=converted, unit=to_canon, formula=formula, note=note)

    if from_family in (
        FAMILY_PRESSURE,
        FAMILY_TIME,
        FAMILY_POWER,
        FAMILY_FREQUENCY,
    ):
        converted = _pint_convert(number, from_canon, to_canon)
        factor = _pint_factor(from_canon, to_canon)
        formula = f"{number:g} {from_canon} × {factor:.12g} = {converted:.12g} {to_canon}"
        note = f"使用 pint 0.26 换算：1 {from_canon} = {factor:.12g} {to_canon}。"
        return _result(ok=True, value=converted, unit=to_canon, formula=formula, note=note)

    if from_family in (FAMILY_PERCENT, FAMILY_DIMENSIONLESS):
        # dimensionless and plain percent only convert within themselves
        if from_family == to_family:
            return _result(
                ok=True,
                value=number,
                unit=to_canon,
                formula=None,
                note=f"单位一致（{to_canon or '无量纲'}），无需换算。",
            )
        return _result(
            ok=False,
            error="INCOMPATIBLE_UNITS",
            note=f"{from_canon or '无量纲'} 与 {to_canon or '无量纲'} 不能直接换算。",
        )

    return _result(
        ok=False,
        error="INCOMPATIBLE_UNITS",
        note=f"无法处理 {from_canon} -> {to_canon} 的换算。",
    )


__all__ = [
    "FAMILY_PRESSURE",
    "FAMILY_TEMPERATURE",
    "FAMILY_TEMPERATURE_DELTA",
    "FAMILY_TIME",
    "FAMILY_POWER",
    "FAMILY_MEMORY",
    "FAMILY_FREQUENCY",
    "FAMILY_PCT_FS",
    "FAMILY_PCT_READING",
    "FAMILY_PERCENT",
    "FAMILY_DIMENSIONLESS",
    "FAMILY_UNKNOWN",
    "FAMILIES",
    "canonicalize_unit",
    "unit_family",
    "default_target_unit",
    "convert_value",
]
