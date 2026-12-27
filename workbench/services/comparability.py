"""Comparability assessment and Meta-analysis safety checks for P3.

Four comparability states are defined:

* ``comparable`` – may be compared directly and, when other metadata is valid,
  pooled / ranked;
* ``partially_comparable`` – may be discussed side by side with explicit
  caveats, but must not be pooled or ranked;
* ``not_comparable`` – fundamentally different metric, error basis, physical
  reference or protocol;
* ``insufficient_information`` – required metadata (metric, unit, full-scale
  context) is missing so comparability cannot be established.

Public API
----------
``assess_comparability(rec_a, rec_b)``
``assess_group_comparability(records)``
``assert_no_invalid_meta_inference(records)``
"""

from __future__ import annotations

import re
from typing import Any

from .scientific_values import parse_scientific_value
from .unit_normalizer import (
    FAMILY_DIMENSIONLESS,
    FAMILY_PCT_FS,
    FAMILY_PCT_READING,
    FAMILY_PERCENT,
    FAMILY_PRESSURE,
    FAMILY_TEMPERATURE,
    FAMILY_TEMPERATURE_DELTA,
    FAMILY_UNKNOWN,
    canonicalize_unit,
    convert_value,
    default_target_unit,
    unit_family,
)


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

COMPARABLE = "comparable"
PARTIALLY_COMPARABLE = "partially_comparable"
NOT_COMPARABLE = "not_comparable"
INSUFFICIENT_INFO = "insufficient_information"

# Alias for callers that use the full state name.
INSUFFICIENT_INFORMATION = INSUFFICIENT_INFO

STATES = (
    COMPARABLE,
    PARTIALLY_COMPARABLE,
    NOT_COMPARABLE,
    INSUFFICIENT_INFO,
)

_SEVERITY = {
    COMPARABLE: 0,
    PARTIALLY_COMPARABLE: 1,
    INSUFFICIENT_INFO: 2,
    NOT_COMPARABLE: 3,
}


# ---------------------------------------------------------------------------
# Generic field lookup helpers
# ---------------------------------------------------------------------------

def _containers(rec: dict) -> list[dict]:
    if not isinstance(rec, dict):
        return [{}]
    items = [rec]
    for key in ("parsed", "normalized", "scientific", "extraction", "value"):
        nested = rec.get(key)
        if isinstance(nested, dict):
            items.append(nested)
    return items


def _lookup(rec: dict, keys: tuple[str, ...], *, allow_empty: bool = False) -> Any:
    for container in _containers(rec):
        for key in keys:
            if key in container:
                value = container[key]
                if value is None:
                    continue
                if not allow_empty and isinstance(value, str) and not value.strip():
                    continue
                return value
    return None


def _to_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _compact(value: Any) -> str:
    return re.sub(r"[\s_\-]+", "", _to_text(value).lower())


# ---------------------------------------------------------------------------
# Metric normalisation
# ---------------------------------------------------------------------------

_METRIC_ALIASES = {
    "mae": "mae",
    "meanabsoluteerror": "mae",
    "meanabsoluteerr": "mae",
    "平均绝对误差": "mae",
    "rmse": "rmse",
    "rootmeansquarederror": "rmse",
    "rootmeansquareerror": "rmse",
    "均方根误差": "rmse",
    "mse": "mse",
    "meansquarederror": "mse",
    "均方误差": "mse",
    "mape": "mape",
    "meanabsolutepercentageerror": "mape",
    "max": "max_error",
    "maxerror": "max_error",
    "maximumerror": "max_error",
    "maximumabsoluteerror": "max_error",
    "maxabsoluteerror": "max_error",
    "maximum": "max_error",
    "最大误差": "max_error",
    "p95": "p95",
    "p99": "p99",
    "95thpercentile": "p95",
    "99thpercentile": "p99",
    "r2": "r2",
    "coefficientofdetermination": "r2",
    "决定系数": "r2",
}

_METRIC_KEYS = (
    "metric",
    "metricName",
    "metric_name",
    "indicator",
    "name",
    "measure",
    "outcome",
    "field",
    "label",
    "metricType",
)


def _norm_metric(value: Any) -> str:
    if value is None:
        return ""
    text = _to_text(value)
    if not text:
        return ""
    lowered = text.lower()
    compact = _compact(lowered.replace("²", "2").replace("^2", "2"))
    if not compact:
        return ""
    if compact in _METRIC_ALIASES:
        return _METRIC_ALIASES[compact]
    # Chinese substrings
    if "平均绝对误差" in lowered:
        return "mae"
    if "均方根误差" in lowered:
        return "rmse"
    if "均方误差" in lowered:
        return "mse"
    if "最大误差" in lowered:
        return "max_error"
    if "决定系数" in lowered:
        return "r2"
    # Substring matching for decorated names like "RMSE_kPa" / "MAE(%)"
    for token, normalized in (
        ("rmse", "rmse"),
        ("mape", "mape"),
        ("mae", "mae"),
        ("mse", "mse"),
        ("max", "max_error"),
        ("p95", "p95"),
        ("p99", "p99"),
        ("r2", "r2"),
    ):
        if token in compact:
            return normalized
    return compact


def _metric_of(rec: dict) -> str:
    return _norm_metric(_lookup(rec, _METRIC_KEYS))


# ---------------------------------------------------------------------------
# Unit / basis / delta helpers
# ---------------------------------------------------------------------------

_UNIT_KEYS = (
    "unit",
    "unitCanonical",
    "normalizedUnit",
    "rawUnit",
    "units",
    "unitName",
)


def _unit_of(rec: dict) -> str | None:
    value = _lookup(rec, _UNIT_KEYS, allow_empty=True)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    return _to_text(value)


_ERROR_BASIS_KEYS = (
    "errorBasis",
    "errorBaseline",
    "metricBasis",
    "errorType",
    "basis",
    "errorDefinition",
    "definition",
    "metricDefinition",
    "unitBasis",
    "evaluationBasis",
)


def _norm_error_basis(value: Any) -> str | None:
    if value is None:
        return None
    text = _to_text(value)
    if not text:
        return None
    lowered = text.lower()
    compact = _compact(lowered)
    if (
        "%fs" in lowered
        or "% fs" in lowered
        or "percentfs" in compact
        or "pctfs" in compact
        or "fullscale" in compact
        or "full-scale" in lowered
        or "满量程" in text
        or compact == "fs"
        or re.search(r"(?<![a-z])fs(?![a-z])", lowered)
    ):
        return "pct_fs"
    if (
        "%reading" in lowered
        or "%reading" in compact
        or "reading" in compact
        or "读数" in text
        or compact in ("%rd", "%rdg", "rd", "%ofreading")
    ):
        return "pct_reading"
    if (
        "absolute" in lowered
        or "absolute" in compact
        or "绝对" in text
        or compact in ("abs", "absolutepressure", "pressure", "pa", "kpa")
    ):
        return "absolute"
    if "percent" in compact or "百分比" in text:
        return "percent"
    return None


def _basis_of(rec: dict, unit_family_value: str) -> tuple[str | None, bool]:
    """Return ``(basis, unit_basis_conflict)``."""
    explicit = _norm_error_basis(_lookup(rec, _ERROR_BASIS_KEYS))
    inferred = None
    if unit_family_value == FAMILY_PCT_FS:
        inferred = "pct_fs"
    elif unit_family_value == FAMILY_PCT_READING:
        inferred = "pct_reading"
    elif unit_family_value == FAMILY_PRESSURE:
        inferred = "absolute"
    elif unit_family_value == FAMILY_PERCENT:
        inferred = "percent"

    if explicit is None:
        return inferred, False
    if inferred is not None and explicit != inferred:
        # e.g. unit says kPa but errorBasis says %FS -> conflicting metadata
        if inferred in ("pct_fs", "pct_reading", "absolute") and explicit in (
            "pct_fs",
            "pct_reading",
            "absolute",
        ):
            return explicit, True
    return explicit, False


def _is_delta_record(rec: dict, family: str) -> bool:
    for container in _containers(rec):
        for key in ("isDelta", "is_delta", "delta"):
            if key in container and isinstance(container[key], bool):
                return container[key]
    if family == FAMILY_TEMPERATURE_DELTA:
        return True
    unit = _unit_of(rec) or ""
    if unit.startswith("Δ") or "delta" in unit.lower():
        return True
    probe = " ".join(
        _to_text(rec.get(key))
        for key in ("metric", "metricName", "field", "label", "rawValue", "name")
    ).lower()
    if "δ" in probe or "δ" in probe:
        return True
    if re.search(r"(?:^|[^a-z])delta(?:[^a-z]|$)", probe):
        return True
    if "温差" in probe or "温度变化" in probe or "变化量" in probe:
        return True
    return False


# ---------------------------------------------------------------------------
# Protocol / metadata normalisation
# ---------------------------------------------------------------------------

_SPLIT_KEYS = (
    "split",
    "datasetSplit",
    "dataSplit",
    "evaluationSplit",
    "evaluationSet",
    "evalSet",
    "dataset",
    "set",
    "testSet",
    "dataPartition",
    "partition",
    "dataType",
)


def _norm_split(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = _to_text(value)
    if not text:
        return None
    lowered = text.lower()
    compact = _compact(lowered)
    has_train = "train" in compact or "训练" in text
    has_test = (
        "test" in compact
        or "holdout" in compact
        or "hold-out" in lowered
        or "validation" in compact
        or compact in ("val", "valset", "validationset")
        or "测试" in text
        or "验证" in text
        or "独立" in text
    )
    if has_train and has_test:
        return "mixed"
    if has_train:
        return "train"
    if has_test:
        return "test"
    if "crossvalidation" in compact or compact == "cv":
        return "cv"
    return None


_ENV_KEYS = (
    "environment",
    "evaluationEnvironment",
    "experimentEnvironment",
    "environmentType",
    "setup",
    "platform",
    "dataSource",
    "sourceType",
    "studyType",
    "experimentType",
    "evaluationMode",
    "testbed",
    "dataOrigin",
)


def _norm_environment(value: Any) -> str | None:
    if value is None:
        return None
    text = _to_text(value)
    if not text:
        return None
    lowered = text.lower()
    compact = _compact(lowered)
    if (
        "simulat" in compact
        or "simulation" in lowered
        or compact in ("sim", "仿真", "有限元")
        or "仿真" in text
        or "有限元" in text
        or "fea" in compact
        or "comsol" in compact
        or "numerical" in compact
        or "synthetic" in compact
        or "合成" in text
    ):
        return "simulation"
    if (
        any(
            token in compact
            for token in (
                "bench",
                "real",
                "experiment",
                "hardware",
                "testbed",
                "physical",
                "laboratory",
                "lab",
                "measurement",
            )
        )
        or "台架" in text
        or "实测" in text
        or "实验" in text
        or "实物" in text
        or "物理" in text
        or "样机" in text
    ):
        return "bench"
    return None


_DEVICE_KEYS = (
    "deviceScope",
    "device",
    "devices",
    "deviceCount",
    "deploymentScope",
    "hardwareScope",
    "generalization",
    "crossDevice",
    "multiDevice",
    "deviceType",
    "scope",
)


def _norm_device_scope(rec: dict) -> str | None:
    for key in ("crossDevice", "multiDevice"):
        if key in rec and isinstance(rec[key], bool):
            return "cross" if rec[key] else "single"
    # Explicit numeric / list device-scope fields take precedence over a generic
    # "deviceScope" default that may already be present.
    for key in ("deviceCount", "devices"):
        if key in rec and rec[key] is not None:
            direct = rec[key]
            if isinstance(direct, bool):
                return "cross" if direct else "single"
            if isinstance(direct, (int, float)):
                return "cross" if direct > 1 else ("single" if direct == 1 else None)
            if isinstance(direct, (list, tuple, set)):
                return "cross" if len(direct) > 1 else ("single" if len(direct) == 1 else None)
    value = _lookup(rec, _DEVICE_KEYS)
    if value is None:
        return None
    if isinstance(value, bool):
        return "cross" if value else "single"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "cross" if value > 1 else ("single" if value == 1 else None)
    if isinstance(value, (list, tuple, set)):
        return "cross" if len(value) > 1 else ("single" if len(value) == 1 else None)
    text = _to_text(value)
    if not text:
        return None
    lowered = text.lower()
    compact = _compact(lowered)
    if any(
        token in compact
        for token in ("cross", "multi", "multiple", "different", "generaliz")
    ) or any(token in text for token in ("跨设备", "跨器件", "多设备", "跨批次", "泛化")):
        return "cross"
    if any(token in compact for token in ("single", "onedevice", "same")) or any(
        token in text for token in ("单设备", "单一设备", "同一设备", "同设备")
    ):
        return "single"
    if compact in ("1", "1device"):
        return "single"
    if re.search(r"\b([2-9]|\d{2,})\b", lowered) and (
        "device" in compact or "传感器" in text or "台" in text
    ):
        return "cross"
    return None


_CONDITION_KEYS = (
    "condition",
    "conditionType",
    "operatingCondition",
    "operatingConditions",
    "workingCondition",
    "conditionMode",
    "operatingMode",
    "testCondition",
    "conditionRegime",
)


def _norm_condition(rec: dict) -> str | None:
    value = _lookup(rec, _CONDITION_KEYS)
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        value = " ".join(_to_text(item) for item in value)
    text = _to_text(value)
    if not text:
        return None
    lowered = text.lower()
    compact = _compact(lowered)
    if any(
        token in compact
        for token in (
            "dynamic",
            "vary",
            "varying",
            "variable",
            "transient",
            "changing",
            "nonstationary",
            "random",
        )
    ) or any(token in text for token in ("动态", "变工况", "变化", "随机", "瞬态")):
        return "dynamic"
    if any(
        token in compact
        for token in ("fixed", "static", "steady", "constant", "stable", "stationary")
    ) or any(token in text for token in ("固定", "静态", "稳态", "恒温", "稳定")):
        return "fixed"
    return None


_PRESSURE_TYPE_KEYS = (
    "pressureType",
    "pressureKind",
    "pressureMode",
    "measurementType",
    "sensorType",
    "pressureReference",
    "pressureClass",
    "referencePressureType",
)


def _norm_pressure_type(rec: dict) -> str | None:
    value = _lookup(rec, _PRESSURE_TYPE_KEYS)
    if value is None:
        return None
    text = _to_text(value)
    if not text:
        return None
    lowered = text.lower()
    compact = _compact(lowered)
    if (
        "differential" in compact
        or compact in ("diff", "dp")
        or "差压" in text
        or "压差" in text
    ):
        return "differential"
    if (
        "absolute" in compact
        or compact in ("abs", "ap")
        or "绝压" in text
        or "绝对压力" in text
        or "绝对压" in text
    ):
        return "absolute"
    if (
        "gauge" in compact
        or "relative" in compact
        or compact in ("gp", "rel")
        or "表压" in text
        or "相对压力" in text
    ):
        return "gauge"
    return None


# ---------------------------------------------------------------------------
# Temperature range parsing
# ---------------------------------------------------------------------------

_TEMP_RANGE_KEYS = (
    "temperatureRange",
    "tempRange",
    "operatingTemperature",
    "operatingTempRange",
    "temperature",
    "temperatureInterval",
    "tempInterval",
    "operatingTemperatureRange",
    "temperatureRangeC",
    "tempRangeC",
)


def _temp_bounds_from_value(
    value: Any, unit_hint: str | None = None
) -> tuple[float, float, str] | None:
    """Return ``(min_c, max_c, unit)`` in Celsius."""
    if value is None:
        return None
    if isinstance(value, dict):
        low = value.get("min", value.get("low", value.get("from", value.get("start"))))
        high = value.get("max", value.get("high", value.get("to", value.get("end"))))
        if low is None or high is None:
            return None
        try:
            a = float(low)
            b = float(high)
        except (TypeError, ValueError):
            return None
        return min(a, b), max(a, b), "°C"
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            a = float(value[0])
            b = float(value[1])
        except (TypeError, ValueError):
            parsed0 = parse_scientific_value(str(value[0]))
            parsed1 = parse_scientific_value(str(value[1]))
            if parsed0["numericValue"] is None or parsed1["numericValue"] is None:
                return None
            a, b = parsed0["numericValue"], parsed1["numericValue"]
            unit = parsed0["unit"] or parsed1["unit"] or "°C"
            return min(a, b), max(a, b), unit
        return min(a, b), max(a, b), "°C"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number, number, "°C"
    text = _to_text(value)
    if not text:
        return None
    parsed = parse_scientific_value(text, metric_name="temperature")
    if parsed["parseStatus"] != "ok" and unit_hint:
        parsed = parse_scientific_value(f"{text} {unit_hint}", metric_name="temperature")
    if parsed["parseStatus"] != "ok":
        return None
    low = parsed["numericMin"]
    high = parsed["numericMax"]
    if low is None or high is None:
        low = high = parsed["numericValue"]
    if low is None or high is None:
        return None
    unit = parsed["unit"] or "°C"
    return min(low, high), max(low, high), unit


def _to_celsius(value: float, unit: str, *, is_delta: bool = False) -> float | None:
    canon = canonicalize_unit(unit or "°C")
    fam = unit_family(canon)
    if fam not in (FAMILY_TEMPERATURE, FAMILY_TEMPERATURE_DELTA):
        # Unknown/empty unit is conservatively assumed to be °C for numeric
        # temperature-range fields.
        if not canon or fam == FAMILY_UNKNOWN:
            return float(value)
        return None
    converted = convert_value(value, canon, "°C", is_delta=is_delta)
    if not converted["ok"]:
        return None
    return converted["value"]


def _temperature_range(rec: dict) -> tuple[float, float] | None:
    unit_hint = _lookup(rec, ("temperatureUnit", "tempUnit", "temperatureRangeUnit"))
    value = _lookup(rec, _TEMP_RANGE_KEYS)
    if value is not None:
        bounds = _temp_bounds_from_value(value, unit_hint=unit_hint)
        if bounds is not None:
            low, high, unit = bounds
            delta = _is_delta_record(rec, unit_family(canonicalize_unit(unit)))
            low_c = _to_celsius(low, unit, is_delta=delta)
            high_c = _to_celsius(high, unit, is_delta=delta)
            if low_c is not None and high_c is not None:
                return min(low_c, high_c), max(low_c, high_c)
    temp_min = _lookup(
        rec, ("tempMin", "temperatureMin", "minTemperature", "temp_min", "temperature_min")
    )
    temp_max = _lookup(
        rec, ("tempMax", "temperatureMax", "maxTemperature", "temp_max", "temperature_max")
    )
    if temp_min is not None or temp_max is not None:
        try:
            low = float(temp_min if temp_min is not None else temp_max)
            high = float(temp_max if temp_max is not None else temp_min)
        except (TypeError, ValueError):
            return None
        return min(low, high), max(low, high)
    return None


# ---------------------------------------------------------------------------
# Full-scale context / sampling budget / study identity
# ---------------------------------------------------------------------------

_FS_VALUE_KEYS = (
    "fsSpanValue",
    "fs_span_value",
    "fullScaleValue",
    "fullScale",
    "spanValue",
    "fsValue",
)
_FS_UNIT_KEYS = (
    "fsSpanUnit",
    "fs_span_unit",
    "fullScaleUnit",
    "spanUnit",
    "fsUnit",
)
_FS_DEF_KEYS = (
    "fsDefinition",
    "fs_definition",
    "fullScaleDefinition",
    "spanDefinition",
    "fsDefinitionText",
)


def _fs_context(rec: dict) -> tuple[Any, Any, Any]:
    return (
        _lookup(rec, _FS_VALUE_KEYS),
        _lookup(rec, _FS_UNIT_KEYS),
        _lookup(rec, _FS_DEF_KEYS),
    )


def _fs_context_valid(rec: dict) -> tuple[bool, tuple[Any, Any, Any], dict]:
    span_value, span_unit, definition = _fs_context(rec)
    probe = convert_value(
        1.0,
        "%FS",
        "kPa",
        fs_span_value=span_value,
        fs_span_unit=span_unit,
        fs_definition=definition,
    )
    return bool(probe["ok"]), (span_value, span_unit, definition), probe


def _span_in_kpa(ctx: tuple[Any, Any, Any]) -> float | None:
    value, unit, definition = ctx
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    converted = convert_value(number, unit, "kPa")
    if not converted["ok"]:
        return None
    return converted["value"]


_SAMPLE_COUNT_KEYS = (
    "referenceSampleBudget",
    "referenceBudget",
    "samplingBudget",
    "calibrationBudget",
    "referenceSamples",
    "referenceSampleCount",
    "sampleSize",
    "sampleCount",
    "numSamples",
    "calibrationSamples",
    "calibrationSampleCount",
    "calibrationPoints",
    "referencePoints",
    "n",
)

_SAMPLE_ID_KEYS = (
    "referenceSampleIds",
    "sampleIds",
    "samplePointIds",
    "calibrationSampleIds",
    "referenceIds",
    "measurementIds",
    "dataPointIds",
    "samplingPoints",
    "samplePoints",
    "measurementPoints",
    "calibrationPoints",
)


def _sample_budget(rec: dict) -> float | None:
    value = _lookup(rec, _SAMPLE_COUNT_KEYS)
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (list, tuple, set)):
        return float(len(value))
    if isinstance(value, dict):
        for key in ("count", "n", "size", "value"):
            if key in value and isinstance(value[key], (int, float)):
                return float(value[key])
        return None
    text = _to_text(value)
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if match:
        try:
            return float(match.group(0))
        except ValueError:
            return None
    return None


def _sample_ids(rec: dict) -> list[str]:
    for container in _containers(rec):
        for key in _SAMPLE_ID_KEYS:
            value = container.get(key)
            if isinstance(value, (list, tuple, set)):
                return [str(item) for item in value if str(item).strip()]
            # Only free-text split for explicit *Ids fields; numeric point
            # counts like calibrationPoints="10" are budgets, not IDs.
            if isinstance(value, str) and value.strip() and key.lower().endswith("ids"):
                return [
                    part.strip()
                    for part in re.split(r"[,;，；\s]+", value)
                    if part.strip()
                ]
            if isinstance(value, dict):
                for nested_key in ("ids", "sampleIds", "pointIds", "points"):
                    nested = value.get(nested_key)
                    if isinstance(nested, (list, tuple, set)):
                        return [str(item) for item in nested if str(item).strip()]
    return []


_STUDY_KEYS = (
    "studyId",
    "study_id",
    "study",
    "paperId",
    "documentId",
    "sourceId",
    "studyLabel",
)


def _study_id(rec: dict) -> str:
    return _to_text(_lookup(rec, _STUDY_KEYS))


def _verification_issue(rec: dict) -> str | None:
    if "verified" in rec:
        value = rec.get("verified")
        if value is False:
            return "verified=False"
        if isinstance(value, str) and value.strip().lower() in (
            "false",
            "no",
            "pending",
            "unverified",
            "未复核",
            "待复核",
        ):
            return f"verified={value}"
    status = _lookup(rec, ("verificationStatus", "verification_status", "reviewStatus"))
    if status is not None:
        lowered = _to_text(status).lower()
        if lowered in (
            "pending",
            "unverified",
            "rejected",
            "draft",
            "待复核",
            "未复核",
            "待确认",
        ):
            return f"verificationStatus={status}"
    return None


# ---------------------------------------------------------------------------
# Pairwise comparability
# ---------------------------------------------------------------------------

def assess_comparability(rec_a: dict, rec_b: dict) -> dict:
    """Assess comparability of two extracted scientific records."""
    a = rec_a if isinstance(rec_a, dict) else {}
    b = rec_b if isinstance(rec_b, dict) else {}

    reasons: list[str] = []
    warnings: list[str] = []
    blocked: list[str] = []
    status = COMPARABLE
    shared_unit: str | None = None

    def reach(state: str) -> None:
        nonlocal status
        if _SEVERITY[state] > _SEVERITY[status]:
            status = state

    def block(reason: str) -> None:
        reasons.append(reason)
        blocked.append(reason)
        reach(NOT_COMPARABLE)

    def insufficient(reason: str) -> None:
        reasons.append(reason)
        blocked.append(reason)
        reach(INSUFFICIENT_INFO)

    def partial(reason: str, *, also_warning: bool = True) -> None:
        reasons.append(reason)
        if also_warning:
            warnings.append(reason)
        reach(PARTIALLY_COMPARABLE)

    def warn(reason: str) -> None:
        if reason not in warnings:
            warnings.append(reason)

    # 1. Metric name -------------------------------------------------------
    metric_a = _metric_of(a)
    metric_b = _metric_of(b)
    if not metric_a or not metric_b:
        missing = "双方" if not metric_a and not metric_b else ("A" if not metric_a else "B")
        insufficient(
            f"MISSING_METRIC: {missing}缺少指标名，无法判断 MAE/RMSE/MSE/Max/P95/R² 是否一致"
        )
    elif metric_a != metric_b:
        block(
            f"METRIC_MISMATCH: 指标不同（{metric_a} vs {metric_b}）；"
            "MAE/RMSE/MSE/Max/P95/R² 对应不同统计含义，不可直接比较或排名"
        )

    # 2. Units -------------------------------------------------------------
    unit_a = _unit_of(a)
    unit_b = _unit_of(b)
    family_a = FAMILY_UNKNOWN
    family_b = FAMILY_UNKNOWN
    canon_a = ""
    canon_b = ""
    units_ok = True

    if unit_a is None or unit_b is None:
        missing = "双方" if unit_a is None and unit_b is None else ("A" if unit_a is None else "B")
        insufficient(f"MISSING_UNIT: {missing}缺少单位，无法确认量纲一致性")
        units_ok = False
    else:
        canon_a = canonicalize_unit(unit_a)
        canon_b = canonicalize_unit(unit_b)
        family_a = unit_family(canon_a)
        family_b = unit_family(canon_b)

        if (
            family_a == FAMILY_TEMPERATURE
            or family_a == FAMILY_TEMPERATURE_DELTA
            or family_b == FAMILY_TEMPERATURE
            or family_b == FAMILY_TEMPERATURE_DELTA
        ):
            if family_a not in (FAMILY_TEMPERATURE, FAMILY_TEMPERATURE_DELTA) or family_b not in (
                FAMILY_TEMPERATURE,
                FAMILY_TEMPERATURE_DELTA,
            ):
                block(
                    f"UNIT_INCOMPATIBLE: 温度单位与非温度单位不可换算（{canon_a} vs {canon_b}）"
                )
                units_ok = False
            else:
                delta_a = _is_delta_record(a, family_a)
                delta_b = _is_delta_record(b, family_b)
                if delta_a != delta_b:
                    block(
                        "TEMPERATURE_ABSOLUTE_VS_DELTA: 绝对温度与温差/温度区间语义不同，不可直接比较"
                    )
                    units_ok = False
                else:
                    shared_unit = "K" if delta_a else "°C"
        elif family_a == family_b:
            if family_a == FAMILY_PRESSURE:
                shared_unit = "kPa"
            elif family_a in ("time", "power", "memory", "frequency"):
                shared_unit = default_target_unit(family_a)
            elif family_a == FAMILY_PCT_FS:
                shared_unit = "%FS"
            elif family_a == FAMILY_PCT_READING:
                shared_unit = "%Reading"
            elif family_a == FAMILY_PERCENT:
                shared_unit = "%"
            elif family_a == FAMILY_DIMENSIONLESS:
                shared_unit = ""
            elif family_a == FAMILY_UNKNOWN:
                if canon_a == canon_b:
                    shared_unit = canon_a
                    warn(
                        f"UNSUPPORTED_UNIT: 单位 {canon_a} 不在换算支持列表中，仅按字面相同视为可比较"
                    )
                else:
                    insufficient(
                        f"UNSUPPORTED_UNIT: 无法确认未知单位 {canon_a} 与 {canon_b} 是否可换算"
                    )
                    units_ok = False
        else:
            fs_pressure_pair = {family_a, family_b} == {FAMILY_PCT_FS, FAMILY_PRESSURE}
            if fs_pressure_pair:
                # handled in the error-basis section below
                pass
            elif FAMILY_PCT_READING in (family_a, family_b):
                block(
                    f"UNIT_INCOMPATIBLE: %Reading 与 {canon_b if family_a == FAMILY_PCT_READING else canon_a} 不可直接换算（%Reading 需读数基准）"
                )
                units_ok = False
            elif family_a == FAMILY_UNKNOWN or family_b == FAMILY_UNKNOWN:
                if canon_a == canon_b:
                    shared_unit = canon_a
                else:
                    insufficient(
                        f"UNSUPPORTED_UNIT: 无法验证未知单位 {canon_a} 与 {canon_b} 的兼容性"
                    )
                    units_ok = False
            else:
                block(
                    f"UNIT_INCOMPATIBLE: 单位家族不兼容（{canon_a}[{family_a}] vs {canon_b}[{family_b}]）"
                )
                units_ok = False

    # 3. Error basis -------------------------------------------------------
    basis_a, conflict_a = _basis_of(a, family_a)
    basis_b, conflict_b = _basis_of(b, family_b)
    if conflict_a:
        warn("UNIT_BASIS_CONFLICT: 记录 A 的单位与误差基准声明不一致")
    if conflict_b:
        warn("UNIT_BASIS_CONFLICT: 记录 B 的单位与误差基准声明不一致")

    if basis_a and basis_b and basis_a != basis_b:
        pair = {basis_a, basis_b}
        if pair == {"pct_fs", "pct_reading"}:
            block(
                "ERROR_BASIS_INCOMPATIBLE: %FS（相对满量程）与 %Reading（相对读数）绝不可互转或直接比较"
            )
            shared_unit = None
        elif "pct_reading" in pair:
            block(
                f"ERROR_BASIS_INCOMPATIBLE: %Reading 与 {basis_b if basis_a == 'pct_reading' else basis_a} 误差基准不同，不可直接比较"
            )
            shared_unit = None
        elif pair == {"pct_fs", "absolute"}:
            pct_rec = a if basis_a == "pct_fs" else b
            ok_ctx, ctx, probe = _fs_context_valid(pct_rec)
            if not ok_ctx:
                insufficient(
                    "MISSING_FULL_SCALE_CONTEXT: %FS 与绝对压力比较/换算必须同时提供满量程值、"
                    "满量程压力单位与满量程定义；" + str(probe.get("conversionNote", ""))
                )
                shared_unit = None
            else:
                warn(
                    "PCT_FS_CONVERTED_WITH_FULL_SCALE_CONTEXT: 已具备完整满量程上下文，"
                    "可将 %FS 换算为绝对压力后比较"
                )
                shared_unit = "kPa"
        elif pair == {"percent", "pct_fs"}:
            block("ERROR_BASIS_INCOMPATIBLE: 普通百分比 % 与相对满量程误差 %FS 不可直接比较")
            shared_unit = None
        elif pair == {"percent", "absolute"}:
            block("ERROR_BASIS_INCOMPATIBLE: 百分比与绝对压力误差基准不同，不可直接比较")
            shared_unit = None
        else:
            block(f"ERROR_BASIS_INCOMPATIBLE: 误差基准不同（{basis_a} vs {basis_b}）")
            shared_unit = None

    # Both %FS: cross-study comparison requires full-scale spans.
    if basis_a == "pct_fs" and basis_b == "pct_fs" and status != NOT_COMPARABLE:
        ok_a, ctx_a, probe_a = _fs_context_valid(a)
        ok_b, ctx_b, probe_b = _fs_context_valid(b)
        if not (ok_a and ok_b):
            missing_side = "A" if not ok_a else "B"
            insufficient(
                "MISSING_FULL_SCALE_CONTEXT: %FS 跨研究比较/排名需要双方完整的满量程上下文"
                f"（记录 {missing_side} 缺失或不完整）"
            )
            shared_unit = None
        else:
            span_a = _span_in_kpa(ctx_a)
            span_b = _span_in_kpa(ctx_b)
            if span_a is not None and span_b is not None:
                if abs(span_a - span_b) > max(1e-9, 1e-9 * max(abs(span_a), abs(span_b))):
                    partial(
                        f"FULL_SCALE_SPAN_MISMATCH: 满量程不同（{ctx_a[0]} {ctx_a[1]} vs "
                        f"{ctx_b[0]} {ctx_b[1]}），相同 %FS 对应的绝对误差不同，不可直接排名或合并"
                    )

    # 4. Train vs independent test set ------------------------------------
    split_a = _norm_split(_lookup(a, _SPLIT_KEYS))
    split_b = _norm_split(_lookup(b, _SPLIT_KEYS))
    if split_a == "train" and split_b == "test" or split_a == "test" and split_b == "train":
        block(
            f"TRAIN_VS_INDEPENDENT_TEST: 数据集划分不同（{split_a} vs {split_b}），"
            "训练集拟合指标与独立测试集指标不可直接比较或合并"
        )
    elif split_a and split_b and split_a != split_b and "mixed" not in (split_a, split_b):
        warn(f"SPLIT_MISMATCH: 数据集划分不一致（{split_a} vs {split_b}）")
    elif not split_a or not split_b:
        warn(
            f"SPLIT_UNDISCLOSED: 数据集划分信息不完整（A={split_a or '未注明'}, "
            f"B={split_b or '未注明'}）"
        )

    # 5. Simulation vs real bench -----------------------------------------
    env_a = _norm_environment(_lookup(a, _ENV_KEYS))
    env_b = _norm_environment(_lookup(b, _ENV_KEYS))
    if {env_a, env_b} == {"simulation", "bench"}:
        partial(
            "SIMULATION_VS_REAL_BENCH: 仿真结果与真实台架/实测结果来源不同，"
            "仅可受限叙述性比较，不可直接合并或排名"
        )
    elif env_a is None or env_b is None:
        warn(
            f"ENVIRONMENT_UNDISCLOSED: 评估环境来源信息不完整（A={env_a or '未注明'}, "
            f"B={env_b or '未注明'}）"
        )

    # 6. Single device vs cross device ------------------------------------
    device_a = _norm_device_scope(a)
    device_b = _norm_device_scope(b)
    if {device_a, device_b} == {"single", "cross"}:
        partial(
            "SINGLE_VS_CROSS_DEVICE: 单设备验证与跨设备/泛化验证证据层级不同，"
            "仅可受限比较，不可直接合并或排名"
        )
    elif device_a is None or device_b is None:
        warn(
            f"DEVICE_SCOPE_UNDISCLOSED: 设备范围信息不完整（A={device_a or '未注明'}, "
            f"B={device_b or '未注明'}）"
        )

    # 7. Fixed vs dynamic conditions --------------------------------------
    cond_a = _norm_condition(a)
    cond_b = _norm_condition(b)
    if {cond_a, cond_b} == {"fixed", "dynamic"}:
        partial(
            "FIXED_VS_DYNAMIC_CONDITION: 固定/静态工况与动态工况试验条件不同，"
            "仅可受限比较，不可直接合并或排名"
        )
    elif cond_a is None or cond_b is None:
        warn(
            f"CONDITION_UNDISCLOSED: 工况信息不完整（A={cond_a or '未注明'}, "
            f"B={cond_b or '未注明'}）"
        )

    # 8. Absolute / differential / gauge pressure -------------------------
    ptype_a = _norm_pressure_type(a)
    ptype_b = _norm_pressure_type(b)
    pressure_relevant = (
        ptype_a is not None
        or ptype_b is not None
        or family_a == FAMILY_PRESSURE
        or family_b == FAMILY_PRESSURE
        or family_a == FAMILY_PCT_FS
        or family_b == FAMILY_PCT_FS
    )
    if ptype_a and ptype_b and ptype_a != ptype_b:
        block(
            f"PRESSURE_TYPE_MISMATCH: 压力参考类型不同（{ptype_a} vs {ptype_b}）；"
            "绝压/差压/表压不可直接比较"
        )
    elif pressure_relevant and (ptype_a is None or ptype_b is None):
        warn(
            f"PRESSURE_TYPE_UNDISCLOSED: 压力类型信息不完整（A={ptype_a or '未注明'}, "
            f"B={ptype_b or '未注明'}）"
        )

    # 9. Temperature range overlap ----------------------------------------
    range_a = _temperature_range(a)
    range_b = _temperature_range(b)
    if range_a is not None and range_b is not None:
        low = max(range_a[0], range_b[0])
        high = min(range_a[1], range_b[1])
        if low > high + 1e-9:
            block(
                f"TEMPERATURE_RANGE_NO_OVERLAP: 温度区间不重叠（A={range_a[0]:g}–{range_a[1]:g} °C，"
                f"B={range_b[0]:g}–{range_b[1]:g} °C）"
            )
        elif abs(range_a[0] - range_b[0]) > 1e-9 or abs(range_a[1] - range_b[1]) > 1e-9:
            containment = (
                range_a[0] <= range_b[0] + 1e-9 and range_a[1] >= range_b[1] - 1e-9
            ) or (range_b[0] <= range_a[0] + 1e-9 and range_b[1] >= range_a[1] - 1e-9)
            if containment:
                partial(
                    f"TEMPERATURE_RANGE_DIFFERS: 温度区间不一致但存在包含/重叠"
                    f"（A={range_a[0]:g}–{range_a[1]:g} °C，B={range_b[0]:g}–{range_b[1]:g} °C）"
                )
            else:
                partial(
                    f"TEMPERATURE_RANGE_PARTIAL_OVERLAP: 温度区间仅部分重叠"
                    f"（A={range_a[0]:g}–{range_a[1]:g} °C，B={range_b[0]:g}–{range_b[1]:g} °C）"
                )
    elif range_a is not None or range_b is not None:
        warn(
            f"TEMPERATURE_RANGE_MISSING: 温度区间信息不完整（A="
            f"{'未注明' if range_a is None else f'{range_a[0]:g}–{range_a[1]:g} °C'}, B="
            f"{'未注明' if range_b is None else f'{range_b[0]:g}–{range_b[1]:g} °C'}）"
        )
    elif family_a == FAMILY_TEMPERATURE or family_b == FAMILY_TEMPERATURE:
        warn("TEMPERATURE_RANGE_MISSING: 温度类记录未提供工作温度区间")

    # 10. Reference sampling budget and shared sampling points ------------
    ids_a = _sample_ids(a)
    ids_b = _sample_ids(b)
    shared_ids = sorted(set(ids_a).intersection(ids_b))
    if shared_ids:
        preview = ", ".join(shared_ids[:5])
        block(
            f"SHARED_REFERENCE_SAMPLES: 两条记录共享参考采样点（{preview}），"
            "重复采样点不得当作独立研究送入 Meta 分析"
        )

    budget_a = _sample_budget(a)
    budget_b = _sample_budget(b)
    if budget_a is None or budget_b is None:
        warn(
            f"MISSING_REFERENCE_SAMPLE_BUDGET: 参考采样预算/样本量信息不完整（A="
            f"{'未注明' if budget_a is None else f'{budget_a:g}'}, B="
            f"{'未注明' if budget_b is None else f'{budget_b:g}'}）"
        )
    else:
        if budget_a <= 0 or budget_b <= 0:
            warn(
                f"INVALID_REFERENCE_SAMPLE_BUDGET: 参考采样预算必须为正数（{budget_a:g} vs {budget_b:g}）"
            )
        elif min(budget_a, budget_b) > 0 and max(budget_a, budget_b) / min(
            budget_a, budget_b
        ) > 5:
            warn(
                f"REFERENCE_SAMPLE_BUDGET_IMBALANCE: 参考采样预算差异较大"
                f"（{budget_a:g} vs {budget_b:g}），合并时需按样本量/精度加权"
            )

    # 11. Study identity (independence) -----------------------------------
    study_a = _study_id(a)
    study_b = _study_id(b)
    if study_a and study_b and study_a == study_b:
        partial(
            f"SAME_STUDY_SOURCE: 两条记录来自同一研究标识（{study_a}），"
            "若用于 Meta 分析不得视为独立研究"
        )

    # 12. Human verification state ----------------------------------------
    for label, rec in (("A", a), ("B", b)):
        issue = _verification_issue(rec)
        if issue is not None:
            message = f"UNVERIFIED_RECORD: 记录 {label} 尚未通过人工复核（{issue}），禁止用于 Meta 分析"
            blocked.append(message)
            if message not in reasons:
                reasons.append(message)
            warn(message)

    # Final compatibility flags -------------------------------------------
    if not units_ok:
        shared_unit = None

    comparable = status == COMPARABLE
    meta_eligible = bool(
        comparable
        and not blocked
        and metric_a
        and metric_b
        and unit_a is not None
        and unit_b is not None
    )

    return {
        "status": status,
        "comparable": comparable,
        "reasons": _unique(reasons),
        "warnings": _unique(warnings),
        "blockedReasons": _unique(blocked),
        "sharedUnit": shared_unit,
        "metaEligible": meta_eligible,
    }


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


# ---------------------------------------------------------------------------
# Group comparability
# ---------------------------------------------------------------------------

def _record_id(rec: dict, index: int) -> str:
    for key in ("recordId", "record_id", "id", "studyId", "study_id", "study", "label"):
        value = rec.get(key) if isinstance(rec, dict) else None
        if value not in (None, ""):
            return str(value)
    return f"record-{index}"


def assess_group_comparability(records: list[dict]) -> dict:
    """Assess all pairs in a group and decide whether direct ranking is allowed."""
    items = list(records or [])
    count = len(items)
    ids = [_record_id(rec if isinstance(rec, dict) else {}, index) for index, rec in enumerate(items)]
    matrix: list[list[str | None]] = [[None] * count for _ in range(count)]
    status_counts: dict[str, int] = {state: 0 for state in STATES}
    reason_counts: dict[str, int] = {}
    pairwise: list[dict] = []
    reasons: list[str] = []
    warnings: list[str] = []
    blocked: list[str] = []

    if count < 2:
        reason = (
            "INSUFFICIENT_RECORDS: 记录不足 2 条，无法评估组内成对可比性或直接排名"
        )
        return {
            "status": INSUFFICIENT_INFO,
            "comparable": False,
            "rankingAllowed": False,
            "metaEligible": False,
            "reasons": [reason],
            "warnings": [reason],
            "blockedReasons": [reason],
            "pairwise": [],
            "matrix": matrix,
            "pairwiseMatrix": matrix,
            "recordIds": ids,
            "statusCounts": status_counts,
            "reasonSummary": {"INSUFFICIENT_RECORDS": 1},
            "sharedUnit": None,
        }

    overall = COMPARABLE
    for i in range(count):
        for j in range(i + 1, count):
            result = assess_comparability(items[i], items[j])
            pair_entry = {
                "indexA": i,
                "indexB": j,
                "recordIdA": ids[i],
                "recordIdB": ids[j],
                **result,
            }
            pairwise.append(pair_entry)
            matrix[i][j] = result["status"]
            matrix[j][i] = result["status"]
            status_counts[result["status"]] = status_counts.get(result["status"], 0) + 1
            if _SEVERITY[result["status"]] > _SEVERITY[overall]:
                overall = result["status"]
            for reason in result["reasons"]:
                reasons.append(reason)
                code = reason.split(":", 1)[0].strip()
                reason_counts[code] = reason_counts.get(code, 0) + 1
            warnings.extend(result["warnings"])
            blocked.extend(result["blockedReasons"])

    ranking_allowed = (
        count >= 2
        and all(pair["status"] == COMPARABLE for pair in pairwise)
        and not blocked
    )
    meta_check = assert_no_invalid_meta_inference(items)
    meta_eligible = bool(ranking_allowed and meta_check["metaInferenceAllowed"])
    shared_units = {pair.get("sharedUnit") for pair in pairwise}
    shared_unit = next(iter(shared_units)) if len(shared_units) == 1 else None

    return {
        "status": overall,
        "comparable": overall == COMPARABLE,
        "rankingAllowed": ranking_allowed,
        "metaEligible": meta_eligible,
        "reasons": _unique(reasons),
        "warnings": _unique(warnings),
        "blockedReasons": _unique(blocked),
        "pairwise": pairwise,
        "matrix": matrix,
        "pairwiseMatrix": matrix,
        "recordIds": ids,
        "statusCounts": status_counts,
        "reasonSummary": reason_counts,
        "sharedUnit": shared_unit,
        "metaCheck": meta_check,
    }


# ---------------------------------------------------------------------------
# Meta-analysis safety assertions
# ---------------------------------------------------------------------------

def _se_present(rec: dict) -> tuple[bool, Any]:
    keys = (
        "sei",
        "se",
        "SE",
        "standardError",
        "stdError",
        "seOfEffect",
        "ste",
        "standard_error",
    )
    for container in _containers(rec):
        for key in keys:
            if key in container and container[key] not in (None, ""):
                value = container[key]
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    return False, value
                if number > 0:
                    return True, number
                return False, value
    return False, None


def _rmse_present(rec: dict) -> bool:
    for container in _containers(rec):
        for key in ("rmse", "RMSE", "rootMeanSquareError"):
            if key in container and container[key] not in (None, ""):
                return True
    return _metric_of(rec) == "rmse" or _norm_metric(_lookup(rec, _UNIT_KEYS)) == "rmse"


def _has_ci(rec: dict) -> tuple[bool, dict]:
    low = _lookup(
        rec,
        ("ciLow", "ci_low", "ciLower", "ciLowerBound", "confidenceIntervalLow", "ci_lower"),
    )
    high = _lookup(
        rec,
        ("ciHigh", "ci_high", "ciUpper", "ciUpperBound", "confidenceIntervalHigh", "ci_upper"),
    )
    interval = _lookup(rec, ("confidenceInterval", "ci", "CI"))
    ci: dict[str, Any] = {}
    if low is not None:
        ci["low"] = low
    if high is not None:
        ci["high"] = high
    if interval is not None:
        ci["interval"] = interval
        if isinstance(interval, dict):
            ci.setdefault("low", interval.get("low", interval.get("min")))
            ci.setdefault("high", interval.get("high", interval.get("max")))
        elif isinstance(interval, (list, tuple)) and len(interval) == 2:
            ci.setdefault("low", interval[0])
            ci.setdefault("high", interval[1])
    return bool(ci), ci


def _ci_has_provenance(rec: dict, ci: dict) -> bool:
    source = _lookup(rec, ("ciSource", "ci_source", "ciProvenance"))
    if source is not None:
        lowered = _to_text(source).lower()
        if lowered in ("reported", "paper", "original", "extracted", "text", "原文", "论文"):
            return True
        if lowered in ("derived", "constructed", "estimated", "auto", "computed", "inferred"):
            return False
    if rec.get("ciReported") is True or rec.get("ci_reported") is True:
        return True
    if _lookup(rec, ("ciBasis", "ci_basis", "ciDerivationBasis")) not in (None, ""):
        return True
    # An evidence quote/source alongside the CI counts as provenance
    if _lookup(rec, ("source", "sourceId", "pageNumber", "page", "quote", "evidence")) not in (None, ""):
        return True
    # CI bounds declared in raw text are considered reported from the paper
    raw = _to_text(rec.get("rawValue"))
    if raw and re.search(r"(?:ci|置信区间|confidence\s*interval|\[\s*-?\d)", raw, re.IGNORECASE):
        return True
    return False


def assert_no_invalid_meta_inference(records: list[dict]) -> dict:
    """Check that records are not used for invalid Meta-analysis inference.

    Enforces four prohibitions:

    1. never derive ``SE`` automatically from ``RMSE``;
    2. never treat repeated sampling points as independent studies;
    3. never construct a confidence interval without reported basis;
    4. never send records that are not fully comparable to Meta-analysis.
    """
    items = list(records or [])
    violations: list[str] = []
    warnings: list[str] = []
    blocked: list[str] = []

    def violate(message: str) -> None:
        if message not in violations:
            violations.append(message)
        if message not in blocked:
            blocked.append(message)

    if not items:
        violate("NO_RECORDS: 没有可复核的记录，禁止进行 Meta 推断")
        return {
            "ok": False,
            "metaInferenceAllowed": False,
            "metaAnalysisAllowed": False,
            "metaAllowed": False,
            "allowed": False,
            "violations": violations,
            "blockedReasons": blocked,
            "warnings": warnings,
            "pairwise": [],
        }

    if len(items) == 1:
        violate("INSUFFICIENT_STUDIES: 仅 1 条记录，禁止进行 Meta 合并或效应量推断")

    # --- Per-record checks ------------------------------------------------
    seen_study_ids: dict[str, int] = {}
    sample_owner: dict[str, int] = {}
    for index, rec in enumerate(items):
        record = rec if isinstance(rec, dict) else {}
        label = _record_id(record, index)

        # 1) SE / RMSE
        se_ok, se_value = _se_present(record)
        rmse_present = _rmse_present(record)
        se_source = _lookup(record, ("seSource", "seiSource", "se_source", "sei_source"))
        se_source_text = _to_text(se_source).lower()
        auto_derived = bool(
            record.get("seiDerivedFromRmse")
            or record.get("seDerivedFromRmse")
            or record.get("deriveSeFromRmse")
            or record.get("deriveSEFromRMSE")
            or record.get("seFromRmse")
            or record.get("seFromRMSE")
            or record.get("seDerived")
            or record.get("seiDerived")
            or record.get("derivedSEFromRMSE")
            or "rmse" in _to_text(record.get("seDerivation")).lower()
            or "rmse" in _to_text(record.get("seiDerivation")).lower()
            or se_source_text in ("rmse", "derived", "auto", "computed", "inferred")
        )
        if auto_derived:
            violate(
                f"SE_DERIVED_FROM_RMSE: 记录 {label} 标注了从 RMSE 自动推导 SE，"
                "严禁从 RMSE 自动推导 SE，必须使用原文报告或人工确认的标准误"
            )
        if not se_ok:
            if rmse_present:
                violate(
                    f"CANNOT_DERIVE_SE_FROM_RMSE: 记录 {label} 缺少显式 SE 且仅有 RMSE，"
                    "严禁从 RMSE 自动推导 SE"
                )
            else:
                violate(
                    f"MISSING_SEI: 记录 {label} 缺少显式标准误 sei，禁止无依据构造"
                )
        elif se_source is not None and se_source_text and se_source_text not in (
            "reported",
            "paper",
            "manual",
            "extracted",
            "original",
            "原文",
            "人工",
        ):
            warnings.append(
                f"SE_PROVENANCE: 记录 {label} 的标准误来源为 {se_source}，请确认出处"
            )

        # 2) Duplicate study / sampling points
        study_id = _study_id(record)
        if study_id:
            if study_id in seen_study_ids:
                violate(
                    f"DUPLICATE_STUDY_AS_INDEPENDENT: 研究标识 {study_id} 重复出现"
                    f"（记录 {seen_study_ids[study_id]} 与 {index}），"
                    "不得把重复研究/重复采样点当作独立研究"
                )
            else:
                seen_study_ids[study_id] = index

        ids = _sample_ids(record)
        if len(ids) != len(set(ids)):
            violate(
                f"DUPLICATE_SAMPLE_POINTS_WITHIN_RECORD: 记录 {label} 内部存在重复采样点标识"
            )
        for sample_id in ids:
            if sample_id in sample_owner and sample_owner[sample_id] != index:
                violate(
                    f"SHARED_SAMPLE_POINTS_NOT_INDEPENDENT: 采样点 {sample_id} 同时出现在"
                    f"记录 {sample_owner[sample_id]} 与 {index}，不得当作独立研究"
                )
            else:
                sample_owner.setdefault(sample_id, index)

        # 3) Confidence interval construction
        has_ci, ci = _has_ci(record)
        ci_construct_flag = bool(
            record.get("ciConstructed")
            or record.get("constructCI")
            or record.get("ciDerived")
            or record.get("inferredCI")
            or record.get("ciDerivedFromRmse")
            or record.get("ciFromRmse")
            or record.get("derivedCI")
            or record.get("ciEstimated")
            or record.get("estimatedCI")
        )
        ci_source_text = _to_text(
            _lookup(record, ("ciSource", "ci_source", "ciProvenance"))
        ).lower()
        ci_construct_flag = ci_construct_flag or ci_source_text in (
            "derived",
            "constructed",
            "estimated",
            "auto",
            "computed",
            "inferred",
        )
        if has_ci:
            ci_basis = _lookup(record, ("ciBasis", "ci_basis", "ciDerivationBasis"))
            ci_source_lookup = _lookup(record, ("ciSource", "ci_source", "ciProvenance"))
            ci_source_reported = _to_text(ci_source_lookup).lower() in (
                "reported",
                "paper",
                "original",
                "extracted",
                "text",
                "原文",
                "论文",
            )
            explicit_basis = bool(
                (ci_basis is not None and _to_text(ci_basis))
                or ci_source_reported
                or record.get("ciReported") is True
                or record.get("ci_reported") is True
            )
            if ci_construct_flag and not explicit_basis:
                violate(
                    f"UNFOUNDED_CI_CONSTRUCTION: 记录 {label} 构造了置信区间但没有给出"
                    "原文依据/推导基础，禁止无依据构造 CI"
                )
            elif not _ci_has_provenance(record, ci):
                violate(
                    f"UNFOUNDED_CI: 记录 {label} 存在置信区间数值但缺少原文出处或依据，禁止无依据构造 CI"
                )
            low, high = ci.get("low"), ci.get("high")
            if low is not None and high is not None:
                try:
                    if float(low) > float(high):
                        violate(
                            f"INVALID_CI_BOUNDS: 记录 {label} 置信区间下界大于上界"
                        )
                except (TypeError, ValueError):
                    violate(
                        f"INVALID_CI_BOUNDS: 记录 {label} 置信区间边界不是数值"
                    )
        elif ci_construct_flag:
            violate(
                f"UNFOUNDED_CI_CONSTRUCTION: 记录 {label} 试图无依据构造 CI"
            )
        if (not has_ci) and (not se_ok) and rmse_present:
            violate(
                f"CANNOT_CONSTRUCT_CI_WITHOUT_BASIS: 记录 {label} 缺少 SE/CI 原文依据，"
                "禁止由 RMSE 构造置信区间"
            )

        # 4) Human verification
        verification_issue = _verification_issue(record)
        if verification_issue is not None:
            violate(
                f"UNVERIFIED_RECORD: 记录 {label} 未通过人工复核（{verification_issue}），"
                "禁止送入 Meta 分析"
            )
        elif rec.get("verified") is True or _lookup(
            record, ("verificationStatus", "verification_status", "reviewStatus")
        ) in ("verified", "confirmed", "approved", "已复核", "已确认"):
            pass
        else:
            warnings.append(f"MISSING_VERIFICATION_STATUS: 记录 {label} 未注明人工复核状态")

    # --- Pairwise comparability ------------------------------------------
    pairwise: list[dict] = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            result = assess_comparability(items[i], items[j])
            pair_entry = {
                "indexA": i,
                "indexB": j,
                "recordIdA": _record_id(items[i] if isinstance(items[i], dict) else {}, i),
                "recordIdB": _record_id(items[j] if isinstance(items[j], dict) else {}, j),
                **result,
            }
            pairwise.append(pair_entry)
            if result["status"] != COMPARABLE:
                detail = "；".join(result["blockedReasons"] or result["reasons"]) or result["status"]
                violate(
                    f"INCOMPARABLE_RECORDS_IN_META: 记录 {i} 与 {j} 可比性状态为 "
                    f"{result['status']}，禁止送入 Meta 分析；{detail}"
                )

    allowed = len(items) >= 2 and not violations
    return {
        "ok": not violations,
        "metaInferenceAllowed": allowed,
        "metaAnalysisAllowed": allowed,
        "metaAllowed": allowed,
        "allowed": allowed,
        "violations": violations,
        "blockedReasons": _unique(blocked),
        "warnings": _unique(warnings),
        "pairwise": pairwise,
        "prohibitions": {
            "deriveSEFromRMSE": False,
            "treatDuplicateSamplesAsIndependent": False,
            "constructCIWithoutBasis": False,
            "sendIncomparableToMeta": False,
        },
    }


__all__ = [
    "COMPARABLE",
    "PARTIALLY_COMPARABLE",
    "NOT_COMPARABLE",
    "INSUFFICIENT_INFO",
    "INSUFFICIENT_INFORMATION",
    "STATES",
    "assess_comparability",
    "assess_group_comparability",
    "assert_no_invalid_meta_inference",
]
