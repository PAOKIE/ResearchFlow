"""Multi-paper comparison matrices with strict evidence provenance.

This module deliberately has **no** network or LLM dependencies.  Every cell in
every comparison matrix is derived from the structured extraction records that
callers pass in (or, when present, the shared ``comparability`` helper module).
Missing values are represented with the five-state vocabulary defined by the P3
contract (``reported`` / ``not_reported`` / ``uncertain`` / ``conflicting`` /
``not_applicable``) and are never turned into zero.

Public entry point::

    run_comparison(documents, *, field_names=None, title="", comparability_fn=None)

The returned dictionary contains four matrices (``methods``, ``performance``,
``deployment``, ``evidence``), distribution statistics computed from the real
input, structured domain answers with citations, and an explicit ranking gate
for the performance matrix.  When any performance row is not strictly
comparable, ``rankingAllowed`` is ``False`` and ``rankingWarning`` explains why.
"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import inspect
import json
import math
import re
from typing import Any, Iterable


# ---------------------------------------------------------------------------
# Constants and field vocabulary
# ---------------------------------------------------------------------------

MISSING = "未报告"
NOT_APPLICABLE = "不适用"
UNCERTAIN = "不确定"

STATUS_REPORTED = "reported"
STATUS_NOT_REPORTED = "not_reported"
STATUS_UNCERTAIN = "uncertain"
STATUS_CONFLICTING = "conflicting"
STATUS_NOT_APPLICABLE = "not_applicable"

VALID_STATUSES = (
    STATUS_REPORTED,
    STATUS_NOT_REPORTED,
    STATUS_UNCERTAIN,
    STATUS_CONFLICTING,
    STATUS_NOT_APPLICABLE,
)

COMPARABILITY_COMPARABLE = "comparable"
COMPARABILITY_PARTIAL = "partially_comparable"
COMPARABILITY_NOT = "not_comparable"
COMPARABILITY_INSUFFICIENT = "insufficient_information"

VALID_COMPARABILITY = (
    COMPARABILITY_COMPARABLE,
    COMPARABILITY_PARTIAL,
    COMPARABILITY_NOT,
    COMPARABILITY_INSUFFICIENT,
)

MATRIX_NAMES = ("methods", "performance", "deployment", "evidence")

FIELD_LABELS = {
    "researchQuestion": "研究问题",
    "sensorType": "传感器类型",
    "pressureMode": "压力模式",
    "algorithm": "算法名称",
    "coreMethod": "核心方法",
    "inputFeatures": "输入特征",
    "onlineUpdate": "在线更新能力",
    "validation": "验证方式",
    "sensorRange": "传感器量程",
    "temperatureRange": "温度范围",
    "metric": "评价指标",
    "rawResult": "原始结果",
    "normalizedResult": "统一单位结果",
    "conditions": "实验条件",
    "fullScaleRange": "满量程范围",
    "deploymentPlatform": "部署平台",
    "mcu": "MCU 型号",
    "parameterCount": "参数量",
    "flash": "Flash",
    "ram": "RAM",
    "inferenceSpeed": "推理速度",
    "power": "功耗",
    "actuallyDeployed": "是否实际部署",
    "evidenceRole": "证据角色",
    "realBenchExperiment": "真实台架实验",
    "independentTestSet": "独立测试集",
    "crossDeviceValidation": "跨器件验证",
    "crossTimeValidation": "跨时间验证",
    "longTermDrift": "长期漂移报告",
    "referenceSamplingOverhead": "参考采样开销",
    "authorLimitations": "作者报告局限",
}

# Canonical field key -> accepted spellings in extraction output.
FIELD_ALIASES = {
    "researchQuestion": (
        "researchQuestion", "research_question", "question", "research objective",
        "researchObjective", "objective", "research_objective", "研究问题",
        "研究目标", "研究目的", "研究问题与目标",
    ),
    "sensorType": (
        "sensorType", "sensor_type", "sensor", "sensor type", "传感器类型", "传感器",
        "传感器种类", "被测对象", "device_type", "deviceType",
    ),
    "pressureMode": (
        "pressureMode", "pressure_mode", "pressure mode", "measurementMode",
        "measurement_mode", "pressure_type", "pressureType", "压力模式", "压力类型",
        "测量模式", "测量方式",
    ),
    "algorithm": (
        "algorithm", "algorithmName", "algorithm_name", "model", "modelName",
        "model_name", "method_name", "algorithm_type", "algorithmType",
        "算法名称", "算法", "模型", "模型名称", "算法类型",
    ),
    "coreMethod": (
        "coreMethod", "core_method", "method", "mainMethod", "main_method",
        "methodology", "research_method", "model_structure", "modelStructure",
        "核心方法", "方法", "主要方法", "研究方法", "模型结构",
    ),
    "inputFeatures": (
        "inputFeatures", "input_features", "features", "input", "inputs",
        "inputVariables", "input_variables", "输入特征", "特征", "输入变量",
    ),
    "onlineUpdate": (
        "onlineUpdate", "online_update", "onlineUpdateCapability", "online_update_capability",
        "onlineCapability", "online_capability", "onlineCalibration", "online_calibration",
        "在线更新能力", "在线更新", "是否在线更新", "在线校准", "在线补偿",
    ),
    "validation": (
        "validation", "validationMethod", "validation_method", "evaluationMethod",
        "evaluation_method", "validation_type", "validationType", "validation_methods",
        "validationMethods", "验证方式", "验证方法", "验证", "实验验证方式", "评估方式",
    ),
    "sensorRange": (
        "sensorRange", "sensor_range", "range", "measurementRange", "measurement_range",
        "fullScale", "full_scale", "fullScaleRange", "full_scale_range",
        "传感器量程", "量程", "测量量程", "满量程",
    ),
    "temperatureRange": (
        "temperatureRange", "temperature_range", "tempRange", "temp_range",
        "operatingTemperature", "operating_temperature", "temperature", "温度范围",
        "工作温度", "温度区间", "测试温度",
    ),
    "metric": (
        "metric", "metrics", "evaluationMetric", "evaluation_metric", "indicator",
        "errorMetric", "error_metric", "评价指标", "指标", "误差指标", "评价标准",
    ),
    "rawResult": (
        "rawResult", "raw_result", "result", "reportedResult", "reported_result",
        "rawValue", "raw_value", "error", "rawError", "raw_error", "原始结果",
        "结果", "原始误差", "报告结果",
    ),
    "normalizedResult": (
        "normalizedResult", "normalized_result", "normalizedValue", "normalized_value",
        "convertedResult", "converted_result", "unifiedResult", "unified_result",
        "统一单位结果", "统一单位", "规范化结果", "换算结果",
    ),
    "conditions": (
        "conditions", "condition", "experimentConditions", "experiment_conditions",
        "experimentalConditions", "experimental_conditions", "testConditions",
        "test_conditions", "experiment_setup", "experimentSetup", "实验条件",
        "测试条件", "实验工况", "实验平台",
    ),
    "fullScaleRange": (
        "fullScaleRange", "full_scale_range", "fullScale", "full_scale",
        "fullScaleSpan", "full_scale_span", "满量程范围", "满量程值", "满量程跨度",
    ),
    "deploymentPlatform": (
        "deploymentPlatform", "deployment_platform", "platform", "targetPlatform",
        "target_platform", "deploymentTarget", "deployment_target", "部署平台",
        "目标平台", "运行平台", "平台",
    ),
    "mcu": (
        "mcu", "mcuModel", "mcu_model", "microcontroller", "processor", "chip",
        "mcu_platform", "mcuPlatform", "MCU", "MCU 型号", "MCU型号", "微控制器",
        "主控芯片", "芯片型号", "MCU/嵌入式平台",
    ),
    "parameterCount": (
        "parameterCount", "parameter_count", "parameters", "params", "modelParameters",
        "model_parameters", "paramCount", "param_count", "参数量", "参数数量", "模型参数量",
    ),
    "flash": (
        "flash", "flashMemory", "flash_memory", "flashUsage", "flash_usage",
        "Flash", "Flash 占用", "Flash占用", "flash存储", "flash大小",
    ),
    "ram": (
        "ram", "ramMemory", "ram_memory", "ramUsage", "ram_usage", "sram",
        "RAM", "RAM 占用", "RAM占用", "内存", "内存占用", "RAM大小",
    ),
    "inferenceSpeed": (
        "inferenceSpeed", "inference_speed", "inferenceTime", "inference_time",
        "inferenceLatency", "inference_latency", "latency", "推理速度", "推理时延",
        "推理时间", "推理延迟", "单次推理耗时",
    ),
    "power": (
        "power", "powerConsumption", "power_consumption", "energy", "energyConsumption",
        "energy_consumption", "update_energy", "updateEnergy", "功耗", "功率", "能耗",
    ),
    "actuallyDeployed": (
        "actuallyDeployed", "actually_deployed", "deployed", "realDeployment",
        "real_deployment", "deploymentStatus", "deployment_status", "isDeployed",
        "is_deployed", "是否实际部署", "实际部署", "部署情况", "是否部署",
    ),
    "evidenceRole": (
        "evidenceRole", "evidence_role", "role", "evidenceType", "evidence_type",
        "证据角色", "证据类型", "研究角色",
    ),
    "realBenchExperiment": (
        "realBenchExperiment", "real_bench_experiment", "realBench", "real_bench",
        "benchExperiment", "bench_experiment", "realExperiment", "real_experiment",
        "experiment_type", "experimentType", "真实台架实验", "台架实验", "真实实验",
        "实测", "真实传感器实验", "实验类型",
    ),
    "independentTestSet": (
        "independentTestSet", "independent_test_set", "independentTest",
        "independent_test", "独立测试集", "独立测试", "独立验证集",
    ),
    "crossDeviceValidation": (
        "crossDeviceValidation", "cross_device_validation", "crossDevice",
        "cross_device", "crossDeviceGeneralization", "cross_device_generalization",
        "跨器件验证", "跨器件", "跨器件泛化", "多器件验证",
    ),
    "crossTimeValidation": (
        "crossTimeValidation", "cross_time_validation", "crossTime", "cross_time",
        "跨时间验证", "跨时间", "跨时段验证",
    ),
    "longTermDrift": (
        "longTermDrift", "long_term_drift", "longTermDriftReport",
        "long_term_drift_report", "longTermStability", "long_term_stability",
        "长期漂移报告", "长期漂移", "长期稳定性", "长期老化",
    ),
    "referenceSamplingOverhead": (
        "referenceSamplingOverhead", "reference_sampling_overhead",
        "referenceSampling", "reference_sampling", "referenceSamplingCost",
        "reference_sampling_cost", "samplingOverhead", "sampling_overhead",
        "参考采样开销", "参考采样", "参考源采样", "采样开销",
    ),
    "authorLimitations": (
        "authorLimitations", "author_limitations", "limitations", "limitation",
        "studyLimitations", "study_limitations", "limits", "局限", "作者局限",
        "研究局限", "局限性", "作者指出的局限",
    ),
}

_NORMALIZED_ALIAS_LOOKUP: dict[str, str] = {}


def _norm_token(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip().lower()
    text = text.replace("（", "(").replace("）", ")")
    text = text.replace("－", "-").replace("—", "-")
    text = re.sub(r"[\s_\-/\\:：\.·,，、]+", "", text)
    return text


for _canonical, _aliases in FIELD_ALIASES.items():
    _NORMALIZED_ALIAS_LOOKUP.setdefault(_norm_token(_canonical), _canonical)
    for _alias in _aliases:
        _NORMALIZED_ALIAS_LOOKUP.setdefault(_norm_token(_alias), _canonical)

# Metric fields from the shared ``sensor_ml_v1`` extraction template.  Each
# template field is a specific metric (e.g. ``rmse``), not a generic
# ``metric`` + ``rawResult`` pair, so comparison maps them into performance rows.
SCHEMA_METRIC_LABELS = {
    "rmse": "RMSE",
    "mae": "MAE",
    "mse": "MSE",
    "r2": "R²",
    "max_error": "Max Error",
    "p95_error": "P95",
    "full_scale_error": "%FS error",
    "zero_drift": "Zero Drift",
    "temp_coefficient": "Temperature Coefficient",
}
_SCHEMA_METRIC_NORMALIZED = {
    _norm_token(key): (key, label) for key, label in SCHEMA_METRIC_LABELS.items()
}

_META_ID_KEYS = ("documentId", "document_id", "docId", "doc_id", "id")
_META_REPORT_KEYS = ("reportId", "report_id", "report", "报告ID", "报告 ID")
_META_TITLE_KEYS = ("title", "paperTitle", "paper_title", "name", "论文", "论文标题", "题目")
_META_YEAR_KEYS = ("year", "publicationYear", "publication_year", "pubYear", "年份", "发表年份")
_FIELDS_CONTAINER_KEYS = (
    "fields", "fieldRecords", "field_records", "extractedFields", "extracted_fields",
    "fieldData", "field_data", "提取字段",
)
_EXPERIMENTS_CONTAINER_KEYS = (
    "experiments", "experimentRecords", "experiment_records", "experiment", "实验",
)
_RESULTS_CONTAINER_KEYS = ("results", "resultRecords", "result_records")
_LIMITATION_KEYS = (
    "author_limitations", "authorLimitations", "limitations", "study_limitations",
    "studyLimitations", "limits", "局限", "作者局限", "研究局限",
)

_RESERVED_TOP_LEVEL = {
    "documentId", "document_id", "docId", "doc_id", "id", "reportId", "report_id",
    "title", "paperTitle", "paper_title", "name", "year", "publicationYear",
    "publication_year", "pubYear", "fields", "fieldRecords", "field_records",
    "extractedFields", "extracted_fields", "fieldData", "field_data", "experiments",
    "experimentRecords", "experiment_records", "experiment", "results",
    "resultRecords", "result_records", "document", "paper", "record", "meta",
    "metadata", "projectId", "project_id", "status", "createdAt", "updatedAt",
    "verificationStatus", "reviewStatus", "evidence", "evidenceList", "citations",
}


def canonical_field_key(name: Any) -> str | None:
    """Return the canonical key for a field name, or ``None`` if unknown."""
    if not isinstance(name, str):
        return None
    raw = name.strip()
    if not raw:
        return None
    if raw in FIELD_LABELS:
        return raw
    direct = _NORMALIZED_ALIAS_LOOKUP.get(_norm_token(raw))
    if direct:
        return direct
    # Tolerate namespaced keys such as ``methods.sensor_type``.
    if "." in raw:
        tail = raw.rsplit(".", 1)[-1]
        found = _NORMALIZED_ALIAS_LOOKUP.get(_norm_token(tail))
        if found:
            return found
    return None


def _pick_value(mapping: Any, names: Iterable[str]) -> Any:
    """Return the first non-empty value among ``names`` (preserving 0/False)."""
    if not isinstance(mapping, dict):
        return None
    lowered = {str(k).strip().lower(): v for k, v in mapping.items()}
    normalized = {_norm_token(k): v for k, v in mapping.items()}
    for name in names:
        if name in mapping:
            value = mapping[name]
            if value is not None and value != "":
                return value
        low = str(name).strip().lower()
        if low in lowered:
            value = lowered[low]
            if value is not None and value != "":
                return value
        norm = _norm_token(name)
        if norm in normalized:
            value = normalized[norm]
            if value is not None and value != "":
                return value
    return None


def _is_empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set)):
        return len(value) == 0
    if isinstance(value, dict):
        return len(value) == 0
    return False


def _to_display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return str(int(value))
        return ("%.12g" % value)
    if isinstance(value, (list, tuple)):
        parts = [_to_display(item) for item in value]
        return "；".join(part for part in parts if part)
    if isinstance(value, dict):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)
    return str(value).strip()


def _normalize_status(raw: Any, value: Any = None, *, quote: str = "") -> str:
    if isinstance(raw, bool):
        raw_text = "reported" if raw else "not_reported"
    else:
        raw_text = str(raw).strip().lower() if raw is not None else ""
    mapping = {
        "reported": STATUS_REPORTED, "report": STATUS_REPORTED, "ok": STATUS_REPORTED,
        "valid": STATUS_REPORTED, "present": STATUS_REPORTED, "yes": STATUS_REPORTED,
        "true": STATUS_REPORTED, "已报告": STATUS_REPORTED, "有": STATUS_REPORTED,
        "已提取": STATUS_REPORTED, "available": STATUS_REPORTED,
        "not_reported": STATUS_NOT_REPORTED, "not reported": STATUS_NOT_REPORTED,
        "unreported": STATUS_NOT_REPORTED, "missing": STATUS_NOT_REPORTED,
        "absent": STATUS_NOT_REPORTED, "none": STATUS_NOT_REPORTED, "null": STATUS_NOT_REPORTED,
        "no": STATUS_NOT_REPORTED, "false": STATUS_NOT_REPORTED, "未报告": STATUS_NOT_REPORTED,
        "缺失": STATUS_NOT_REPORTED, "未提供": STATUS_NOT_REPORTED, "未提取": STATUS_NOT_REPORTED,
        "uncertain": STATUS_UNCERTAIN, "unsure": STATUS_UNCERTAIN, "unknown": STATUS_UNCERTAIN,
        "ambiguous": STATUS_UNCERTAIN, "不确定": STATUS_UNCERTAIN, "待确认": STATUS_UNCERTAIN,
        "疑似": STATUS_UNCERTAIN, "有疑问": STATUS_UNCERTAIN,
        "conflicting": STATUS_CONFLICTING, "conflict": STATUS_CONFLICTING,
        "contradictory": STATUS_CONFLICTING, "disputed": STATUS_CONFLICTING,
        "有分歧": STATUS_CONFLICTING, "冲突": STATUS_CONFLICTING, "矛盾": STATUS_CONFLICTING,
        "not_applicable": STATUS_NOT_APPLICABLE, "not applicable": STATUS_NOT_APPLICABLE,
        "n/a": STATUS_NOT_APPLICABLE, "na": STATUS_NOT_APPLICABLE, "不适用": STATUS_NOT_APPLICABLE,
    }
    value_text = value.strip() if isinstance(value, str) else ""
    missing_markers = {"未报告", "缺失", "未提供", "未提取", "n/a", "N/A", "na", "-", "—", "未报告。"}
    if raw_text in mapping:
        status = mapping[raw_text]
        if status == STATUS_REPORTED and _is_empty_value(value) and not str(quote or "").strip():
            return STATUS_NOT_REPORTED
        if status == STATUS_REPORTED and value_text in missing_markers:
            return STATUS_NOT_REPORTED
        return status
    if value_text in {"不适用", "不适用。", "N/A", "n/a"}:
        return STATUS_NOT_APPLICABLE
    if value_text in {"不确定", "待确认", "存疑"}:
        return STATUS_UNCERTAIN
    if value_text in missing_markers or (_is_empty_value(value) and not str(quote or "").strip()):
        return STATUS_NOT_REPORTED
    return STATUS_REPORTED


def _normalize_verification(raw: Any) -> str:
    if raw is None or raw == "":
        return "pending"
    if isinstance(raw, bool):
        return "verified" if raw else "pending"
    text = str(raw).strip().lower()
    mapping = {
        "pending": "pending", "待复核": "pending", "待审核": "pending", "未复核": "pending",
        "needs_review": "pending", "needs review": "pending", "no": "pending", "false": "pending",
        "verified": "verified", "已复核": "verified", "已确认": "verified",
        "confirmed": "verified", "yes": "verified", "true": "verified",
        "reviewed": "verified", "approved": "verified",
        "modified": "modified", "已修改": "modified", "人工修改": "modified",
        "edited": "modified", "corrected": "modified", "changed": "modified",
        "rejected": "rejected", "已拒绝": "rejected", "有分歧": "rejected",
        "disputed": "rejected", "conflict": "rejected",
    }
    return mapping.get(text, text or "pending")


def _coerce_page(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        value = int(raw)
        return value if value > 0 else None
    if isinstance(raw, str):
        match = re.search(r"\d+", raw)
        if match:
            value = int(match.group(0))
            return value if value > 0 else None
    return None


def _format_citation(evidence: dict) -> str:
    """Human-readable citation strictly from available evidence fields."""
    report_id = evidence.get("reportId") or "未关联报告"
    title = evidence.get("title") or ""
    page = evidence.get("pageNumber")
    section = evidence.get("section") or ""
    quote = evidence.get("quote") or ""
    parts = [str(report_id)]
    if title:
        parts.append(f"《{title}》")
    if page:
        parts.append(f"p.{page}")
    elif section:
        parts.append(str(section))
    else:
        parts.append("页码未报告")
    text = " · ".join(parts)
    if quote:
        text += f"：“{quote}”"
    return text


def _normalize_evidence_list(raw: Any, doc_meta: dict, *, field_name: str = "",
                             canonical: str = "", fallback_quote: str = "",
                             fallback_page: Any = None, fallback_section: str = "",
                             fallback_source: str = "") -> list[dict]:
    items: list[Any] = []
    if isinstance(raw, list):
        items.extend(raw)
    elif isinstance(raw, dict):
        # A single evidence dict, unless it is a wrapper containing a list.
        nested = raw.get("evidence") or raw.get("evidences") or raw.get("citations")
        if isinstance(nested, list) and not any(
            key in raw for key in ("quote", "text", "pageNumber", "page", "chunkId")
        ):
            items.extend(nested)
        else:
            items.append(raw)
    elif isinstance(raw, str) and raw.strip():
        items.append(raw)

    collected: list[dict] = []
    seen: set[tuple] = set()

    def add(entry: dict) -> None:
        quote = str(entry.get("quote") or "").strip()
        page = _coerce_page(entry.get("pageNumber"))
        section = str(entry.get("section") or "").strip()
        source = str(entry.get("source") or "").strip()
        key = (quote, page, section, source, entry.get("experimentId") or "")
        if key in seen:
            return
        if not (quote or page or section or source):
            return
        seen.add(key)
        built = {
            "documentId": doc_meta.get("documentId") or "",
            "reportId": doc_meta.get("reportId") or "",
            "title": doc_meta.get("title") or "",
            "year": doc_meta.get("year"),
            "field": canonical or entry.get("field") or field_name,
            "fieldName": field_name or entry.get("fieldName") or canonical or "",
            "pageNumber": page,
            "section": section,
            "quote": quote,
            "source": source,
        }
        for extra in ("chunkId", "evidenceId", "paragraph", "table", "figure"):
            if entry.get(extra) not in (None, ""):
                built[extra] = entry.get(extra)
        if entry.get("experimentId") not in (None, ""):
            built["experimentId"] = entry.get("experimentId")
        built["sourceLabel"] = source or _citation_label(built)
        collected.append(built)

    for item in items:
        if isinstance(item, str):
            add({"quote": item})
        elif isinstance(item, dict):
            wrapper = item.get("evidence") if isinstance(item.get("evidence"), list) else None
            if wrapper and not _pick_value(item, ("quote", "text", "pageNumber", "page", "source")):
                for sub in wrapper:
                    if isinstance(sub, dict):
                        add(sub)
                    elif isinstance(sub, str):
                        add({"quote": sub})
                continue
            quote = _pick_value(item, (
                "quote", "evidenceQuote", "evidence_quote", "verbatim", "excerpt",
                "text", "quoteText", "quote_text", "原文引句", "原文",
            ))
            page = _pick_value(item, (
                "pageNumber", "page_number", "page", "pageNo", "page_no",
                "sourcePage", "source_page", "页码",
            ))
            section = _pick_value(item, ("section", "chapter", "章节"))
            source = _pick_value(item, (
                "source", "sourceLabel", "source_label", "location", "citation",
                "出处", "来源",
            ))
            part = {
                "quote": _to_display(quote),
                "pageNumber": page if page is not None else item.get("pageNumber"),
                "section": _to_display(section),
                "source": _to_display(source),
            }
            for extra in ("chunkId", "evidenceId", "paragraph", "table", "figure"):
                if item.get(extra) not in (None, ""):
                    part[extra] = item.get(extra)
            add(part)

    if fallback_quote or fallback_page or fallback_section or fallback_source:
        add({
            "quote": fallback_quote,
            "pageNumber": fallback_page,
            "section": fallback_section,
            "source": fallback_source,
        })
    return collected


def _citation_label(evidence: dict) -> str:
    report_id = evidence.get("reportId") or "未关联报告"
    page = evidence.get("pageNumber")
    return f"{report_id} p.{page}" if page else str(report_id)


# ---------------------------------------------------------------------------
# Field and document normalization
# ---------------------------------------------------------------------------

def _normalize_field_entry(name: Any, entry: Any, doc_meta: dict,
                           exp_meta: dict | None = None) -> dict:
    exp_meta = exp_meta or {}
    canonical = canonical_field_key(name)
    raw_name = str(name or (canonical or "")).strip()
    if canonical is None and not raw_name:
        canonical = ""

    if isinstance(entry, dict):
        # Unwrap a nested ``value`` object carrying metadata.
        inner_value = entry.get("value")
        raw_value = _pick_value(entry, (
            "rawValue", "raw_value", "raw", "reportedValue", "reported_value",
            "originalValue", "original_value", "原始值", "原值",
        ))
        value = inner_value
        if isinstance(inner_value, dict):
            nested_raw = _pick_value(inner_value, (
                "rawValue", "raw_value", "raw", "value", "原始值", "原值",
            ))
            nested_value = _pick_value(inner_value, ("value", "display", "text", "displayValue"))
            if value is None:
                value = nested_value
            if raw_value is None:
                raw_value = nested_raw if nested_raw is not None else nested_value
            if not entry.get("unit") and inner_value.get("unit"):
                entry = {**entry, "unit": inner_value.get("unit")}
            if not entry.get("evidence") and inner_value.get("evidence"):
                entry = {**entry, "evidence": inner_value.get("evidence")}
        if raw_value is None:
            raw_value = _pick_value(entry, (
                "value", "reported", "text", "result", "测量值", "数值",
            ))
        unit = _pick_value(entry, (
            "unit", "units", "unitText", "unit_text", "unitLabel", "单位",
        ))
        unit = _to_display(unit)
        normalized = _pick_value(entry, (
            "normalizedValue", "normalized_value", "convertedValue",
            "converted_value", "unifiedValue", "unified_value", "normalized",
            "规范化值", "统一值",
        ))
        numeric_value = _pick_value(entry, (
            "numericValue", "numeric_value", "numberValue", "parsedValue",
        ))
        input_label = _pick_value(entry, (
            "label", "fieldLabel", "field_label", "displayName", "display_name", "标题",
        ))
        input_experiment_id = _pick_value(entry, (
            "experimentId", "experiment_id", "实验ID",
        ))
        input_evidence_id = _pick_value(entry, (
            "evidenceId", "evidence_id", "证据ID",
        ))
        normalized_unit = _pick_value(entry, (
            "normalizedUnit", "normalized_unit", "convertedUnit", "converted_unit",
            "unifiedUnit", "unified_unit", "规范单位", "统一单位",
        ))
        if isinstance(normalized, dict):
            nested_norm_unit = _pick_value(normalized, ("unit", "units"))
            normalized = _pick_value(normalized, (
                "value", "normalizedValue", "convertedValue", "display",
            ))
            if not normalized_unit:
                normalized_unit = nested_norm_unit
        normalized_unit = _to_display(normalized_unit)
        status_raw = _pick_value(entry, (
            "status", "evidenceStatus", "evidence_status", "valueStatus",
            "value_status", "presence", "state", "可信状态", "状态",
        ))
        verification_raw = _pick_value(entry, (
            "verificationStatus", "verification_status", "reviewStatus",
            "review_status", "verified", "reviewState", "review_state",
            "verification", "复核状态", "审核状态",
        ))
        quote = _pick_value(entry, (
            "quote", "evidenceQuote", "evidence_quote", "verbatim", "excerpt",
            "quoteText", "quote_text", "原文引句", "原文引文",
        ))
        page = _pick_value(entry, (
            "pageNumber", "page_number", "page", "pageNo", "page_no",
            "sourcePage", "source_page", "页码",
        ))
        section = _pick_value(entry, ("section", "chapter", "章节"))
        source = _pick_value(entry, (
            "source", "sourceLabel", "source_label", "location", "citation",
            "出处", "来源",
        ))
        notes = _pick_value(entry, (
            "notes", "note", "comment", "remark", "备注", "说明",
        ))
        raw_evidence = _pick_value(entry, (
            "evidence", "evidences", "evidenceList", "evidence_list", "citations",
            "quotes", "evidenceItems", "evidence_items",
        ))
        evidence = _normalize_evidence_list(
            raw_evidence, doc_meta,
            field_name=raw_name,
            canonical=canonical or "",
            fallback_quote=_to_display(quote),
            fallback_page=page,
            fallback_section=_to_display(section),
            fallback_source=_to_display(source),
        )
        # If evidence exists and top-level quote/page/section/source were empty,
        # lift the first evidence entry for convenient display.
        if evidence:
            first = evidence[0]
            if not quote and first.get("quote"):
                quote = first["quote"]
            if page is None and first.get("pageNumber") is not None:
                page = first["pageNumber"]
            if not section and first.get("section"):
                section = first["section"]
            if not source and first.get("source"):
                source = first["source"]
        primary_value = value if not _is_empty_value(value) else raw_value
        status = _normalize_status(status_raw, primary_value, quote=_to_display(quote))
        verification = _normalize_verification(verification_raw)
    else:
        primary_value = entry
        raw_value = entry
        unit = ""
        normalized = None
        normalized_unit = ""
        numeric_value = None
        input_label = None
        input_experiment_id = None
        input_evidence_id = None
        quote = ""
        page = None
        section = ""
        source = ""
        notes = ""
        evidence = []
        status = _normalize_status(None, primary_value)
        verification = "pending"

    if evidence and isinstance(evidence, list):
        first = evidence[0]
        if not quote and first.get("quote"):
            quote = first["quote"]
        if page is None and first.get("pageNumber") is not None:
            page = first["pageNumber"]

    return {
        "name": raw_name,
        "rawName": raw_name,
        "canonical": canonical or raw_name,
        "isKnownField": canonical is not None,
        "value": primary_value,
        "rawValue": raw_value if raw_value is not None else primary_value,
        "unit": _to_display(unit),
        "normalizedValue": normalized,
        "normalizedUnit": _to_display(normalized_unit),
        "numericValue": numeric_value,
        "label": _to_display(input_label),
        "status": status,
        "verificationStatus": verification,
        "quote": _to_display(quote),
        "pageNumber": _coerce_page(page),
        "section": _to_display(section),
        "source": _to_display(source),
        "notes": _to_display(notes),
        "evidence": evidence,
        "evidenceId": _to_display(input_evidence_id),
        "experimentId": exp_meta.get("experimentId") or _to_display(input_experiment_id),
        "experimentName": exp_meta.get("name") or "",
    }


def _iter_container_fields(container: Any) -> list[tuple[str, Any]]:
    """Turn a ``fields``-like container into (field name, entry) pairs."""
    entries: list[tuple[str, Any]] = []
    if isinstance(container, list):
        for item in container:
            if not isinstance(item, dict):
                continue
            name = _pick_value(item, (
                "fieldName", "field_name", "fieldKey", "field_key",
                "canonicalName", "canonical_name", "field", "name",
                "key", "字段名", "字段名称", "字段",
            ))
            if name is None:
                nested = item.get("field")
                if isinstance(nested, dict):
                    name = _pick_value(nested, ("name", "key", "fieldName", "field_name"))
            if name is None:
                # A single-key wrapper such as {"sensor_type": {...}}.
                if len(item) == 1:
                    only_key = next(iter(item))
                    entries.append((str(only_key), item[only_key]))
                continue
            entries.append((str(name), item))
    elif isinstance(container, dict):
        for key, value in container.items():
            if isinstance(value, dict) and _pick_value(value, (
                "fieldName", "field_name", "fieldKey", "field_key", "name",
            )) is not None and "value" not in value and "rawValue" not in value:
                nested_name = _pick_value(value, ("fieldName", "field_name", "fieldKey", "field_key", "name"))
                entries.append((str(nested_name), value))
            else:
                entries.append((str(key), value))
    elif isinstance(container, str) and container.strip():
        entries.append(("note", container))
    return entries


def _direct_canonical_entries(mapping: dict, exclude: set[str] | None = None) -> list[tuple[str, Any]]:
    exclude = exclude or set()
    entries: list[tuple[str, Any]] = []
    for key, value in mapping.items():
        if key in exclude:
            continue
        if key in _RESERVED_TOP_LEVEL or str(key) in _RESERVED_TOP_LEVEL:
            continue
        canonical = canonical_field_key(str(key))
        if canonical:
            entries.append((canonical, value))
    return entries


def _result_overlay_from_dict(item: Any, doc_meta: dict, exp_meta: dict) -> list[dict]:
    if not isinstance(item, dict):
        raw_entry = {"value": item}
        return [_normalize_field_entry("rawResult", raw_entry, doc_meta, exp_meta)]
    evidence_raw = _pick_value(item, (
        "evidence", "evidences", "evidenceList", "citations", "quotes",
    ))
    quote = _pick_value(item, ("quote", "evidenceQuote", "evidence_quote", "verbatim", "excerpt"))
    page = _pick_value(item, ("pageNumber", "page_number", "page", "pageNo", "页码"))
    section = _pick_value(item, ("section", "chapter", "章节"))
    source = _pick_value(item, ("source", "location", "citation", "出处"))
    common = {
        "evidence": evidence_raw,
        "quote": quote,
        "pageNumber": page,
        "section": section,
        "source": source,
    }

    def clean(d: dict) -> dict:
        return {k: v for k, v in d.items() if v is not None and v != ""}

    fields: list[dict] = []
    metric = _pick_value(item, (
        "metric", "metricName", "metric_name", "indicator", "name", "label",
        "criterion", "指标", "评价指标",
    ))
    if not _is_empty_value(metric):
        fields.append(_normalize_field_entry(
            "metric", {**clean(common), "value": metric}, doc_meta, exp_meta))
    raw_result = _pick_value(item, (
        "rawResult", "raw_result", "rawValue", "raw_value", "value", "result",
        "error", "reading", "output", "原始结果", "结果",
    ))
    unit = _pick_value(item, ("unit", "units", "resultUnit", "result_unit", "单位"))
    normalized = _pick_value(item, (
        "normalizedResult", "normalized_result", "normalizedValue",
        "normalized_value", "convertedValue", "converted_value",
    ))
    normalized_unit = _pick_value(item, ("normalizedUnit", "normalized_unit", "convertedUnit"))
    if raw_result is not None:
        fields.append(_normalize_field_entry(
            "rawResult",
            {**clean(common), "value": raw_result, "unit": unit or "",
             "normalizedValue": normalized, "normalizedUnit": normalized_unit or "",
             "status": _pick_value(item, ("status", "evidenceStatus"))},
            doc_meta, exp_meta))
    elif normalized is not None:
        fields.append(_normalize_field_entry(
            "normalizedResult",
            {**clean(common), "value": normalized, "unit": normalized_unit or ""},
            doc_meta, exp_meta))
    conditions = _pick_value(item, (
        "conditions", "condition", "testConditions", "experimentConditions", "实验条件",
    ))
    if not _is_empty_value(conditions):
        fields.append(_normalize_field_entry(
            "conditions", {**clean(common), "value": conditions}, doc_meta, exp_meta))
    status = _pick_value(item, ("status", "evidenceStatus", "evidence_status"))
    if status is not None and raw_result is not None:
        # Preserve an explicit status on the raw-result field.
        for field in fields:
            if field["canonical"] == "rawResult":
                field["status"] = _normalize_status(status, field["value"], quote=field["quote"])
    for key, value in item.items():
        if key in {
            "metric", "metricName", "metric_name", "indicator", "name", "label",
            "criterion", "rawResult", "raw_result", "rawValue", "raw_value",
            "value", "result", "error", "reading", "output", "unit", "units",
            "resultUnit", "result_unit", "normalizedResult", "normalized_result",
            "normalizedValue", "normalized_value", "convertedValue",
            "converted_value", "normalizedUnit", "normalized_unit", "convertedUnit",
            "conditions", "condition", "testConditions", "experimentConditions",
            "status", "evidenceStatus", "evidence_status", "evidence", "evidences",
            "evidenceList", "citations", "quotes", "quote", "evidenceQuote",
            "evidence_quote", "verbatim", "excerpt", "pageNumber", "page_number",
            "page", "pageNo", "页码", "section", "chapter", "章节", "source",
            "location", "citation", "出处",
        }:
            continue
        canonical = canonical_field_key(str(key))
        if canonical:
            fields.append(_normalize_field_entry(canonical, value, doc_meta, exp_meta))
    return fields


def _normalize_results(raw_results: Any, doc_meta: dict, exp_meta: dict) -> list[list[dict]]:
    overlays: list[list[dict]] = []
    if raw_results is None:
        return overlays
    if isinstance(raw_results, dict):
        result_keys = {"metric", "metricName", "metric_name", "indicator", "value",
                       "rawResult", "raw_result", "rawValue", "raw_value", "result", "error"}
        normalized_keys = {_norm_token(k) for k in raw_results.keys()}
        is_single = any(_norm_token(k) in normalized_keys for k in result_keys)
        if is_single:
            overlays.append(_result_overlay_from_dict(raw_results, doc_meta, exp_meta))
        else:
            shared_unit = raw_results.get("unit")
            for key, value in raw_results.items():
                if _norm_token(key) in {"unit", "units", "source", "page", "pagenumber", "quote"}:
                    continue
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("metric", key)
                    overlays.append(_result_overlay_from_dict(item, doc_meta, exp_meta))
                else:
                    item = {"metric": key, "value": value}
                    if shared_unit:
                        item["unit"] = shared_unit
                    overlays.append(_result_overlay_from_dict(item, doc_meta, exp_meta))
    elif isinstance(raw_results, list):
        for item in raw_results:
            overlays.append(_result_overlay_from_dict(item, doc_meta, exp_meta))
    elif not _is_empty_value(raw_results):
        overlays.append(_result_overlay_from_dict(raw_results, doc_meta, exp_meta))
    return overlays


def normalize_document(document: dict) -> dict:
    """Normalize one extraction document into a stable internal structure.

    The accepted input is deliberately permissive: ``fields`` may be a list or
    mapping; ``experiments`` may be a list or mapping; domain fields may also be
    supplied directly at the top level.  All other unknown keys are preserved in
    ``raw`` so callers can still inspect them.
    """
    if not isinstance(document, dict):
        raise TypeError("document 必须为 dict")

    nested = document.get("document")
    if not isinstance(nested, dict):
        nested = document.get("paper") if isinstance(document.get("paper"), dict) else {}
    meta_source = {**nested, **document} if nested else document

    document_id = _pick_value(meta_source, _META_ID_KEYS) or ""
    report_id = _pick_value(meta_source, _META_REPORT_KEYS) or ""
    title = _pick_value(meta_source, _META_TITLE_KEYS) or ""
    year = _pick_value(meta_source, _META_YEAR_KEYS)
    doc_meta = {
        "documentId": _to_display(document_id),
        "reportId": _to_display(report_id),
        "title": _to_display(title),
        "year": year if isinstance(year, int) else _to_display(year),
    }

    fields: list[dict] = []
    fields_container = _pick_value(meta_source, _FIELDS_CONTAINER_KEYS)
    if fields_container is None and "fields" in document:
        fields_container = document.get("fields")
    if fields_container is not None:
        for name, entry in _iter_container_fields(fields_container):
            fields.append(_normalize_field_entry(name, entry, doc_meta))
    # Top-level direct domain fields are accepted as a convenience.
    for name, value in _direct_canonical_entries(meta_source):
        fields.append(_normalize_field_entry(name, value, doc_meta))

    experiments_raw = _pick_value(meta_source, _EXPERIMENTS_CONTAINER_KEYS)
    experiments_list: list[Any] = []
    if isinstance(experiments_raw, list):
        experiments_list = experiments_raw
    elif isinstance(experiments_raw, dict):
        # A single experiment dict vs mapping experimentId -> experiment dict.
        if any(key in experiments_raw for key in (
            "experimentId", "experiment_id", "name", "fields", "results", "conditions",
        )):
            experiments_list = [experiments_raw]
        else:
            for key, value in experiments_raw.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("experimentId", key)
                    experiments_list.append(item)

    experiments: list[dict] = []
    for index, exp_raw in enumerate(experiments_list):
        if not isinstance(exp_raw, dict):
            continue
        exp_id = _pick_value(exp_raw, ("experimentId", "experiment_id", "id", "实验ID")) or ""
        exp_name = _pick_value(exp_raw, (
            "name", "experimentName", "experiment_name", "label", "title", "实验名称",
        )) or ""
        exp_meta = {"experimentId": _to_display(exp_id), "name": _to_display(exp_name)}
        exp_fields: list[dict] = []
        exp_fields_container = _pick_value(exp_raw, _FIELDS_CONTAINER_KEYS)
        if exp_fields_container is not None:
            for name, entry in _iter_container_fields(exp_fields_container):
                exp_fields.append(_normalize_field_entry(name, entry, doc_meta, exp_meta))
        for name, value in _direct_canonical_entries(exp_raw, exclude={
            "results", "resultRecords", "result_records",
        }):
            exp_fields.append(_normalize_field_entry(name, value, doc_meta, exp_meta))
        # Experiment metadata fields (label / conditions) are not extraction
        # fields but are useful fallbacks when explicit fields are absent.
        exp_conditions = _pick_value(exp_raw, (
            "conditions", "label", "experimentType", "experiment_type",
        ))
        if exp_conditions not in (None, "") and not any(
            f.get("canonical") == "conditions" for f in exp_fields
        ):
            # Keep the raw metadata separately; only expose as field fallback
            # if no extracted conditions/test_conditions exists for the exp.
            pass
        raw_results = _pick_value(exp_raw, _RESULTS_CONTAINER_KEYS)
        exp_result_overlays = _normalize_results(raw_results, doc_meta, exp_meta)
        experiments.append({
            "experimentId": _to_display(exp_id),
            "name": _to_display(exp_name),
            "conditionsMeta": _to_display(exp_conditions),
            "fields": exp_fields,
            "resultOverlays": exp_result_overlays,
            "raw": exp_raw,
        })

    # Shared extraction output (``extract_document`` / extraction_store) has a
    # flat fields list where each record carries ``experimentId`` plus a separate
    # experiments metadata list.  Group those fields under the matching
    # experiment so performance rows are per experiment, and keep doc-level
    # fields only when they have no experiment association.
    pending_experiment_fields = [f for f in fields if f.get("experimentId")]
    doc_fields = [f for f in fields if not f.get("experimentId")]
    if pending_experiment_fields:
        by_exp_id: dict[str, list[dict]] = {}
        for field in pending_experiment_fields:
            by_exp_id.setdefault(str(field.get("experimentId") or ""), []).append(field)
        existing_ids = {str(exp.get("experimentId") or "") for exp in experiments}
        for exp in experiments:
            exp_id = str(exp.get("experimentId") or "")
            matching = by_exp_id.pop(exp_id, [])
            if matching:
                for field in matching:
                    field["experimentName"] = exp.get("name") or ""
                exp["fields"] = list(exp.get("fields") or []) + matching
        for exp_id, matching in by_exp_id.items():
            if not exp_id:
                doc_fields.extend(matching)
                continue
            for field in matching:
                field["experimentName"] = exp_id
            experiments.append({
                "experimentId": exp_id,
                "name": exp_id,
                "conditionsMeta": "",
                "fields": matching,
                "resultOverlays": [],
                "raw": {},
                "derived": True,
            })
        fields = doc_fields
    else:
        fields = doc_fields if doc_fields else fields

    # Merge evidenceMap entries (extraction output keeps evidence separately).
    evidence_map_raw = _pick_value(meta_source, (
        "evidenceMap", "evidence_map", "evidenceItems", "evidence_items", "evidenceById",
    ))
    evidence_map: dict[str, dict] = {}
    if isinstance(evidence_map_raw, dict):
        evidence_map = {str(k): v for k, v in evidence_map_raw.items() if isinstance(v, dict)}
    elif isinstance(evidence_map_raw, list):
        for item in evidence_map_raw:
            if isinstance(item, dict):
                eid = item.get("evidenceId") or item.get("evidence_id") or item.get("id")
                if eid:
                    evidence_map[str(eid)] = item
    if evidence_map:
        def enrich_field(field: dict) -> None:
            evidence_id = str(field.get("evidenceId") or "")
            item = evidence_map.get(evidence_id)
            if not item:
                return
            quote = item.get("quote") or item.get("text") or item.get("textContent") or ""
            page = _coerce_page(item.get("pageNumber") or item.get("page"))
            section = _to_display(item.get("section"))
            source = _to_display(item.get("source"))
            if not field.get("quote") and quote:
                field["quote"] = _to_display(quote)
            if field.get("pageNumber") is None and page is not None:
                field["pageNumber"] = page
            if not field.get("section") and section:
                field["section"] = section
            if not field.get("source") and source:
                field["source"] = source
            if not field.get("evidence") and (quote or page or section or source):
                field["evidence"] = _normalize_evidence_list(
                    item, doc_meta,
                    field_name=field.get("rawName") or "",
                    canonical=field.get("canonical") or "",
                    fallback_quote=_to_display(quote), fallback_page=page,
                    fallback_section=section, fallback_source=source,
                )
                if field["evidence"]:
                    first = field["evidence"][0]
                    if not field.get("quote"):
                        field["quote"] = first.get("quote") or ""
                    if field.get("pageNumber") is None:
                        field["pageNumber"] = first.get("pageNumber")
        for field in fields:
            enrich_field(field)
        for exp in experiments:
            for field in exp.get("fields") or []:
                enrich_field(field)
            for overlay in exp.get("resultOverlays") or []:
                for field in overlay:
                    enrich_field(field)

    # Some extraction stores place top-level ``results`` outside experiments.
    if not experiments:
        top_results = _pick_value(meta_source, _RESULTS_CONTAINER_KEYS)
        top_overlays = _normalize_results(top_results, doc_meta, {"experimentId": "", "name": ""})
        if top_overlays:
            experiments.append({
                "experimentId": "",
                "name": "论文报告结果",
                "conditionsMeta": "",
                "fields": [],
                "resultOverlays": top_overlays,
                "raw": {},
                "derived": True,
            })

    # Author limitations are kept separately for the research-gap module.
    limitation_raw = []
    for key in _LIMITATION_KEYS:
        value = meta_source.get(key)
        if value is None and key in document:
            value = document.get(key)
        if value not in (None, "", []):
            if isinstance(value, list):
                limitation_raw.extend(value)
            else:
                limitation_raw.append(value)
    all_fields_for_limits: list[dict] = list(fields)
    for exp in experiments:
        all_fields_for_limits.extend(exp.get("fields") or [])
        for overlay in exp.get("resultOverlays") or []:
            all_fields_for_limits.extend(overlay)
    for field in all_fields_for_limits:
        if field["canonical"] == "authorLimitations" and field["value"] not in (None, "", []):
            limitation_raw.append(field)

    return {
        "documentId": doc_meta["documentId"],
        "reportId": doc_meta["reportId"],
        "title": doc_meta["title"],
        "year": doc_meta["year"],
        "fields": fields,
        "experiments": experiments,
        "authorLimitationsRaw": limitation_raw,
        "raw": document,
    }


def iter_field_records(document: dict | dict) -> list[dict]:
    """Return every normalized field record for a normalized or raw document."""
    doc = document if isinstance(document, dict) and "fields" in document and "raw" in document else normalize_document(document)
    records: list[dict] = list(doc.get("fields") or [])
    for exp in doc.get("experiments") or []:
        records.extend(exp.get("fields") or [])
        for overlay in exp.get("resultOverlays") or []:
            records.extend(overlay)
    return records


# ---------------------------------------------------------------------------
# Index helpers
# ---------------------------------------------------------------------------

def _index_fields(fields: Iterable[dict]) -> dict[str, list[dict]]:
    index: dict[str, list[dict]] = {}
    for field in fields or []:
        if not isinstance(field, dict):
            continue
        key = field.get("canonical") or ""
        if key:
            index.setdefault(key, []).append(field)
        raw_key = _norm_token(field.get("rawName") or field.get("name") or "")
        if raw_key and raw_key != _norm_token(key):
            index.setdefault(raw_key, []).append(field)
    return index


def _doc_field_index(doc: dict) -> dict[str, list[dict]]:
    return _index_fields(doc.get("fields") or [])


def _exp_field_index(exp: dict) -> dict[str, list[dict]]:
    return _index_fields(exp.get("fields") or [])


def _matches_target(field: dict, target: str) -> bool:
    if field.get("canonical") == target:
        return True
    if field.get("isKnownField"):
        return False
    return _norm_token(field.get("rawName") or field.get("name") or "") == _norm_token(target)


def _fields_for_target(index: dict[str, list[dict]], target: str) -> list[dict]:
    direct = index.get(target)
    if direct:
        return direct
    normalized = _norm_token(target)
    if normalized in index:
        return index[normalized]
    # Fall back to scanning unknown raw names.
    seen: set[int] = set()
    found: list[dict] = []
    for fields in index.values():
        for field in fields:
            if id(field) in seen:
                continue
            if _matches_target(field, target):
                seen.add(id(field))
                found.append(field)
    return found


def _should_append_unit(canonical: str) -> bool:
    return canonical in {
        "sensorRange", "temperatureRange", "rawResult", "normalizedResult",
        "parameterCount", "flash", "ram", "inferenceSpeed", "power",
        "referenceSamplingOverhead", "fullScaleRange",
    }


def _field_value_text(field: dict, canonical: str) -> str:
    value = field.get("value")
    if _is_empty_value(value):
        value = field.get("rawValue")
    text = _to_display(value)
    unit = field.get("unit") or ""
    if (_should_append_unit(canonical) and unit and text
            and unit.lower() not in text.lower()):
        text = f"{text} {unit}"
    return text


def _field_normalized_text(field: dict) -> str:
    value = field.get("normalizedValue")
    if _is_empty_value(value):
        return ""
    text = _to_display(value)
    unit = field.get("normalizedUnit") or ""
    if unit and unit.lower() not in text.lower():
        text = f"{text} {unit}"
    return text


def _dedupe_evidence(evidence: Iterable[dict]) -> list[dict]:
    seen: set[tuple] = set()
    result: list[dict] = []
    for ev in evidence or []:
        if not isinstance(ev, dict):
            continue
        key = (
            ev.get("documentId"), ev.get("reportId"), ev.get("pageNumber"),
            ev.get("quote"), ev.get("source"), ev.get("field"), ev.get("experimentId"),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(ev)
    return result


def _format_evidence_source(evidence: list[dict]) -> str:
    if not evidence:
        return "未提供原文出处"
    parts: list[str] = []
    seen: set[str] = set()
    for ev in evidence:
        text = _format_citation(ev)
        if text and text not in seen:
            seen.add(text)
            parts.append(text)
    return "；".join(parts) if parts else "未提供原文出处"


def _cell_from_fields(fields: list[dict], canonical: str, *, preferred_status: str | None = None) -> dict:
    """Combine one or more normalized fields into a single matrix cell."""
    fields = [f for f in fields or [] if isinstance(f, dict)]
    reported_values: list[str] = []
    reported_fields: list[dict] = []
    conflict_fields: list[dict] = []
    uncertain_fields: list[dict] = []
    not_applicable_fields: list[dict] = []
    other_fields: list[dict] = []
    for field in fields:
        status = field.get("status") or STATUS_NOT_REPORTED
        display = _field_value_text(field, canonical)
        if status == STATUS_CONFLICTING:
            conflict_fields.append(field)
            if display:
                if display not in reported_values:
                    reported_values.append(display)
        elif status == STATUS_UNCERTAIN:
            uncertain_fields.append(field)
            if display and display not in reported_values:
                reported_values.append(display)
        elif status == STATUS_NOT_APPLICABLE:
            not_applicable_fields.append(field)
        elif status == STATUS_REPORTED and display:
            reported_fields.append(field)
            if display not in reported_values:
                reported_values.append(display)
        else:
            other_fields.append(field)

    evidence = _dedupe_evidence(
        ev for field in fields for ev in (field.get("evidence") or [])
    )
    if conflict_fields:
        status = STATUS_CONFLICTING
        display = "；".join(reported_values) if reported_values else "原文值存在冲突"
    elif reported_values:
        status = STATUS_REPORTED
        display = "；".join(reported_values)
    elif uncertain_fields:
        status = STATUS_UNCERTAIN
        display = "；".join(reported_values) if reported_values else UNCERTAIN
    elif not_applicable_fields:
        status = STATUS_NOT_APPLICABLE
        display = NOT_APPLICABLE
    else:
        status = STATUS_NOT_REPORTED
        display = MISSING
    if preferred_status:
        status = preferred_status

    primary_fields = conflict_fields or reported_fields or uncertain_fields or not_applicable_fields or fields
    first = primary_fields[0] if primary_fields else {}
    raw_value: Any = ""
    unit = ""
    normalized_value: Any = ""
    normalized_unit = ""
    normalized_text = ""
    if len(reported_fields) == 1 and not conflict_fields:
        raw_value = reported_fields[0].get("rawValue")
        unit = reported_fields[0].get("unit") or ""
        normalized_value = reported_fields[0].get("normalizedValue")
        normalized_unit = reported_fields[0].get("normalizedUnit") or ""
        normalized_text = _field_normalized_text(reported_fields[0])
    elif reported_fields:
        raw_value = "；".join(_field_value_text(f, canonical) for f in reported_fields)
        units = []
        for field in reported_fields:
            if field.get("unit") and field["unit"] not in units:
                units.append(field["unit"])
        unit = "；".join(units)
        norm_values = [_field_normalized_text(f) for f in reported_fields]
        norm_values = [item for item in norm_values if item]
        normalized_text = "；".join(norm_values)
        if normalized_text:
            normalized_value = normalized_text
    elif first:
        raw_value = first.get("rawValue")
        unit = first.get("unit") or ""
    return {
        "value": display,
        "display": display,
        "status": status,
        "rawValue": raw_value if raw_value is not None else "",
        "unit": unit,
        "normalizedValue": normalized_value,
        "normalizedUnit": normalized_unit,
        "normalized": normalized_text or NOT_APPLICABLE,
        "evidence": evidence,
        "source": _format_evidence_source(evidence),
        "fieldCount": len(fields),
        "rawFields": [
            {
                "canonical": f.get("canonical"), "rawName": f.get("rawName"),
                "value": f.get("value"), "unit": f.get("unit"),
                "status": f.get("status"),
            }
            for f in fields
        ],
    }


def _aggregate_cell(indexes: list[dict[str, list[dict]]], target: str) -> dict:
    gathered: list[dict] = []
    seen_ids: set[int] = set()
    for index in indexes:
        for field in _fields_for_target(index, target):
            if id(field) in seen_ids:
                continue
            seen_ids.add(id(field))
            gathered.append(field)
    return _cell_from_fields(gathered, target)


def _pick_chain_cell(chain: list[dict[str, list[dict]]], target: str) -> dict:
    """Prefer the first index in ``chain`` that has a reported value."""
    fallback: list[dict] = []
    seen_ids: set[int] = set()
    for index in chain:
        fields = _fields_for_target(index, target)
        fresh = [f for f in fields if id(f) not in seen_ids]
        for field in fresh:
            seen_ids.add(id(field))
        fallback.extend(fresh)
        if any(f.get("status") in (STATUS_REPORTED, STATUS_CONFLICTING) for f in fresh):
            return _cell_from_fields(fresh, target)
    return _cell_from_fields(fallback, target)


def _all_indexes_for_doc(doc: dict) -> list[dict[str, list[dict]]]:
    indexes = [_doc_field_index(doc)]
    for exp in doc.get("experiments") or []:
        indexes.append(_exp_field_index(exp))
        for overlay in exp.get("resultOverlays") or []:
            indexes.append(_index_fields(overlay))
    return indexes


# ---------------------------------------------------------------------------
# Comparability (strict built-in fallback)
# ---------------------------------------------------------------------------

_NUM_PATTERN = re.compile(r"[+\-±−]?\s*\d+(?:\.\d+)?(?:[eE][+\-]?\d+)?")
_PRESSURE_UNITS = {
    "pa": ("Pa", 1.0), "kpa": ("kPa", 1000.0), "mpa": ("MPa", 1_000_000.0),
    "hpa": ("hPa", 100.0), "bar": ("bar", 100_000.0), "mbar": ("mbar", 100.0),
    "psi": ("psi", 6894.757293168),
}
_UNIT_SCAN = re.compile(
    r"(%\s*FS|%\s*FS|FS\s*%|%FS|%Reading|%RD|%reading|%读数|%读|"
    r"mbar|MPa|kPa|hPa|Pa|bar|psi|ppm|ppb|%|"
    r"mV/V/kPa|mV/V|mV|uV|µV|V|mA|A|mW|W|°C|℃|ms|µs|us|Hz|KB|kB|MB|GB)",
    re.IGNORECASE,
)


def _normalize_unit_text(text: str) -> str:
    if not text:
        return ""
    value = str(text).strip().replace("％", "%").replace("μ", "u").replace("µ", "u")
    value = value.replace("−", "-").replace("，", ",")
    return value


def _extract_number(text: Any) -> float | None:
    if isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        if math.isfinite(float(text)):
            return float(text)
        return None
    if text is None:
        return None
    value = _normalize_unit_text(str(text))
    match = _NUM_PATTERN.search(value)
    if not match:
        return None
    token = match.group(0).replace(" ", "").replace("±", "").replace("−", "-")
    try:
        number = float(token)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _parse_unit_basis(text: str) -> dict | None:
    raw = _normalize_unit_text(text)
    if not raw:
        return None
    low = raw.lower()
    # Order matters: %FS and %Reading before plain %.
    if re.search(r"%\s*fs|fs\s*%|满量程", low):
        return {"kind": "pct_fs", "basis": "%FS", "dimension": "relative", "unit": "%FS"}
    if re.search(r"%\s*(?:rd|reading|读)", low):
        return {"kind": "pct_reading", "basis": "%Reading", "dimension": "relative", "unit": "%Reading"}
    if "%" in raw:
        return {"kind": "pct_plain", "basis": "%", "dimension": "relative", "unit": "%"}
    low_clean = low.replace(" ", "")
    if "mv/v/kpa" in low_clean:
        return {"kind": "same", "basis": "mV/V/kPa", "dimension": "sensitivity", "unit": "mV/V/kPa"}
    # Longest pressure token first.
    for token in ("mbar", "mpa", "kpa", "hpa", "pa", "bar", "psi"):
        if re.search(rf"(?<![a-z]){token}(?![a-z])", low):
            unit, factor = _PRESSURE_UNITS[token]
            return {"kind": "pressure", "basis": "Pa", "dimension": "pressure",
                    "unit": unit, "factor": factor}
    unit_match = re.search(
        r"(ppm|ppb|mv/v|mv|uv|v|ma|a|mw|w|°c|℃|ms|us|hz|kb|mb|gb)",
        low,
    )
    if unit_match:
        token = unit_match.group(1)
        canonical_unit = {"℃": "°C", "uv": "uV", "kb": "KB", "mb": "MB", "gb": "GB"}.get(token, token)
        return {"kind": "same", "basis": canonical_unit, "dimension": "other",
                "unit": canonical_unit}
    # Unknown but non-empty unit text.
    return {"kind": "same", "basis": raw.strip(), "dimension": "other", "unit": raw.strip()}


def _parse_unit_from_text(text: str, unit_hint: str = "") -> dict | None:
    raw = _normalize_unit_text(text)
    hint = _normalize_unit_text(unit_hint)
    if hint:
        parsed = _parse_unit_basis(hint)
        if parsed:
            return parsed
    # Ignore numbers when scanning for unit tokens.
    cleaned = re.sub(r"[+\-±−]?\s*\d+(?:\.\d+)?(?:[eE][+\-]?\d+)?", " ", raw)
    matches = _UNIT_SCAN.findall(cleaned)
    if not matches:
        return _parse_unit_basis(raw) if raw else None
    unique: list[str] = []
    for match in matches:
        norm = _normalize_unit_text(match)
        if norm not in unique:
            unique.append(norm)
    # %FS pattern spans spaces; collapse % FS.
    collapsed = []
    for item in unique:
        item = re.sub(r"%\s*fs", "%FS", item, flags=re.IGNORECASE)
        if item not in collapsed:
            collapsed.append(item)
    parsed = [_parse_unit_basis(item) for item in collapsed]
    parsed = [p for p in parsed if p]
    if not parsed:
        return None
    # If both % and %FS matched, prefer the more specific one.
    kinds = {p["kind"] for p in parsed}
    if "pct_fs" in kinds and "pct_plain" in kinds and len(parsed) > 1:
        parsed = [p for p in parsed if p["kind"] != "pct_plain"]
    return parsed[0]


def _metric_family(metric_text: str) -> str:
    text = _normalize_unit_text(metric_text).lower()
    if not text:
        return ""
    patterns = (
        ("rmse", r"rmse|root\s*mean\s*square|均方根误差"),
        ("mae", r"\bmae\b|mean\s*absolute\s*error|平均绝对误差"),
        ("mape", r"\bmape\b|mean\s*absolute\s*percentage|平均绝对百分比误差"),
        ("max_error", r"max(?:imum)?\s*error|最大误差|最大偏差"),
        ("relative_error", r"relative\s*error|相对误差|百分误差"),
        ("absolute_error", r"absolute\s*error|绝对误差"),
        ("repeatability", r"repeatability|重复性"),
        ("hysteresis", r"hysteresis|迟滞"),
        ("sensitivity", r"sensitivity|灵敏度"),
        ("accuracy", r"accuracy|\baccuracy\b|精度|准确度"),
        ("drift", r"drift|漂移"),
        ("r2", r"r\s*[²2]|决定系数|r-squared|r\s*squared"),
        ("resolution", r"resolution|分辨率"),
        ("response_time", r"response\s*time|响应时间"),
        ("power", r"power|功耗"),
        ("latency", r"latency|推理时延|推理时间|推理速度"),
    )
    for family, pattern in patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return family
    # Keep unknown metrics distinct so different metrics are never auto-ranked.
    return "metric:" + re.sub(r"\s+", " ", text).strip()


def _parse_range(text: Any, *, temperature: bool = False) -> tuple[float, float] | None:
    if _is_empty_value(text):
        return None
    raw = _normalize_unit_text(_to_display(text))
    # Treat a hyphen between digits as a range separator, not a negative sign
    # (e.g. "0-10 kPa" must parse as 0..10, not 0..-10).
    raw = re.sub(r"(\d)\s*[-–—~～至到]\s*(\d)", r"\1 ~ \2", raw)
    numbers: list[float] = []
    for match in re.finditer(r"[+\-±−]?\d+(?:\.\d+)?", raw):
        token = match.group(0).replace("±", "").replace("−", "-").replace(" ", "")
        try:
            numbers.append(float(token))
        except ValueError:
            continue
    if not numbers:
        return None
    if "±" in raw or "+/-" in raw or re.search(r"±\s*", raw):
        value = abs(numbers[0])
        return (-value, value)
    if len(numbers) >= 2:
        low, high = numbers[0], numbers[1]
        if high < low:
            low, high = high, low
        return (low, high)
    return (numbers[0], numbers[0])


def _ranges_equal(a: tuple[float, float] | None, b: tuple[float, float] | None) -> bool:
    if a is None or b is None:
        return False
    return all(abs(x - y) < 1e-6 for x, y in zip(a, b))


def _parse_full_scale_pa(sensor_range: Any, full_scale: Any = None) -> tuple[float | None, str]:
    """Return (full-scale span in Pa, source note) when unambiguous."""
    if not _is_empty_value(full_scale):
        raw = _normalize_unit_text(_to_display(full_scale))
        unit = _parse_unit_basis(raw)
        if unit and unit.get("kind") == "pressure":
            # Parse as span/range; for ±x treat explicit full scale value as span x
            # only if the field is explicitly a full-scale span.  For generic
            # ±x ranges, metrological span is ambiguous (x vs 2x), so refuse.
            if "±" in raw or "+/-" in raw:
                return None, "满量程值使用 ± 写法，无法唯一确定跨度"
            parsed = _parse_range(raw)
            if parsed and parsed[0] == 0 and parsed[1] > 0:
                return parsed[1] * unit["factor"], "fullScaleRange"
            if parsed and parsed[0] >= 0 and parsed[1] > 0:
                return parsed[1] * unit["factor"], "fullScaleRange"
    if not _is_empty_value(sensor_range):
        raw = _normalize_unit_text(_to_display(sensor_range))
        unit = _parse_unit_basis(raw)
        if unit and unit.get("kind") == "pressure":
            if "±" in raw or "+/-" in raw:
                return None, "传感器量程使用 ± 写法，未给出明确满量程跨度"
            parsed = _parse_range(raw)
            if parsed and parsed[1] > 0:
                if parsed[0] == 0:
                    return parsed[1] * unit["factor"], "sensorRange"
                if parsed[1] > parsed[0]:
                    return (parsed[1] - parsed[0]) * unit["factor"], "sensorRange"
    return None, ""


def _parse_result_value_unit(raw_text: str, unit_hint: str = "") -> dict:
    text = _normalize_unit_text(raw_text)
    hint = _normalize_unit_text(unit_hint)
    number = _extract_number(text)
    if number is None and hint:
        combined = f"{text} {hint}"
        number = _extract_number(combined)
    unit = _parse_unit_from_text(f"{text} {hint}".strip(), unit_hint=hint)
    return {"value": number, "unit": unit, "rawText": text, "unitHint": hint}


def _format_number(value: float) -> str:
    if value is None:
        return ""
    if abs(value) >= 1e6 or (abs(value) > 0 and abs(value) < 1e-4):
        return f"{value:.6g}"
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.10g}"


def _normalize_metric_name(value: Any) -> str:
    return re.sub(r"\s+", " ", _to_display(value)).strip()


def _build_metric_record(row: dict, doc_norm: dict, chain: list[dict[str, list[dict]]]) -> dict:
    metric_cell = _pick_chain_cell(chain, "metric")
    raw_cell = _pick_chain_cell(chain, "rawResult")
    normalized_cell = _pick_chain_cell(chain, "normalizedResult")
    range_cell = _pick_chain_cell(chain, "sensorRange")
    temp_cell = _pick_chain_cell(chain, "temperatureRange")
    conditions_cell = _pick_chain_cell(chain, "conditions")
    full_scale_cell = _pick_chain_cell(chain, "fullScaleRange")

    metric_text = ""
    if metric_cell["status"] not in (STATUS_NOT_REPORTED, STATUS_NOT_APPLICABLE) and metric_cell["value"] not in (MISSING, NOT_APPLICABLE):
        metric_text = _normalize_metric_name(metric_cell["value"])
    raw_text = ""
    if raw_cell["status"] not in (STATUS_NOT_REPORTED, STATUS_NOT_APPLICABLE) and raw_cell["value"] not in (MISSING, NOT_APPLICABLE):
        raw_text = _to_display(raw_cell["value"])
        # Prefer explicit rawValue + unit when the matrix display lacks the unit.
        if raw_cell.get("unit") and raw_cell["unit"].lower() not in raw_text.lower():
            raw_text = f"{raw_text} {raw_cell['unit']}"
    unit_hint = raw_cell.get("unit") or ""
    if not raw_text and normalized_cell["status"] == STATUS_REPORTED:
        raw_text = _to_display(normalized_cell["value"])
        unit_hint = normalized_cell.get("unit") or unit_hint
    parsed = _parse_result_value_unit(raw_text, unit_hint)
    value = parsed["value"]
    unit = parsed["unit"]
    metric_family = _metric_family(metric_text)
    if not metric_family and raw_text:
        # Do not invent a metric column, but infer only for safety checks.
        inferred = _metric_family(raw_text)
        metric_family = inferred if inferred and not inferred.startswith("metric:") else ""
    full_scale_pa, full_scale_source = _parse_full_scale_pa(
        range_cell["value"] if range_cell["status"] == STATUS_REPORTED else "",
        full_scale_cell["value"] if full_scale_cell["status"] == STATUS_REPORTED else "",
    )
    temp_range = _parse_range(
        temp_cell["value"] if temp_cell["status"] == STATUS_REPORTED else "",
        temperature=True,
    )
    sensor_range = _parse_range(
        range_cell["value"] if range_cell["status"] == STATUS_REPORTED else "",
    )
    sensor_range_pa = None
    sensor_unit = _parse_unit_basis(
        range_cell["value"] if range_cell["status"] == STATUS_REPORTED else ""
    )
    if sensor_range and sensor_unit and sensor_unit.get("kind") == "pressure":
        sensor_range_pa = (sensor_range[0] * sensor_unit["factor"],
                           sensor_range[1] * sensor_unit["factor"])

    pressure_mode_cell = _pick_chain_cell(chain, "pressureMode")
    sensor_type_cell = _pick_chain_cell(chain, "sensorType")
    real_bench_cell = _pick_chain_cell(chain, "realBenchExperiment")
    cross_device_cell = _pick_chain_cell(chain, "crossDeviceValidation")
    independent_cell = _pick_chain_cell(chain, "independentTestSet")
    record = {
        "documentId": doc_norm.get("documentId") or "",
        "reportId": doc_norm.get("reportId") or "",
        "title": doc_norm.get("title") or "",
        "year": doc_norm.get("year"),
        "experimentId": row.get("experimentId") or "",
        "experimentName": row.get("experimentName") or "",
        "sensorRangeRaw": (range_cell["value"] if range_cell["status"] == STATUS_REPORTED else ""),
        "temperatureRangeRaw": (temp_cell["value"] if temp_cell["status"] == STATUS_REPORTED else ""),
        "conditionsRaw": (conditions_cell["value"] if conditions_cell["status"] == STATUS_REPORTED else ""),
        "fullScaleRaw": (full_scale_cell["value"] if full_scale_cell["status"] == STATUS_REPORTED else ""),
        "pressureModeRaw": (pressure_mode_cell["value"] if pressure_mode_cell["status"] == STATUS_REPORTED else ""),
        "sensorTypeRaw": (sensor_type_cell["value"] if sensor_type_cell["status"] == STATUS_REPORTED else ""),
        "realBenchRaw": (real_bench_cell["value"] if real_bench_cell["status"] == STATUS_REPORTED else ""),
        "crossDeviceRaw": (cross_device_cell["value"] if cross_device_cell["status"] == STATUS_REPORTED else ""),
        "independentTestRaw": (independent_cell["value"] if independent_cell["status"] == STATUS_REPORTED else ""),
        "metric": metric_text,
        "metricFamily": metric_family,
        "rawResult": raw_text,
        "rawValue": value,
        "unit": unit,
        "unitHint": unit_hint,
        "algorithm": row.get("algorithm") or MISSING,
        "sensorRange": (range_cell["value"] if range_cell["status"] == STATUS_REPORTED else MISSING),
        "temperatureRange": (temp_cell["value"] if temp_cell["status"] == STATUS_REPORTED else MISSING),
        "conditions": (conditions_cell["value"] if conditions_cell["status"] == STATUS_REPORTED else MISSING),
        "sensorRangeParsed": sensor_range,
        "sensorRangePa": sensor_range_pa,
        "temperatureRangeParsed": temp_range,
        "fullScalePa": full_scale_pa,
        "fullScaleSource": full_scale_source,
        "conditionsCell": conditions_cell,
        "rawCell": raw_cell,
        "metricCell": metric_cell,
        "normalizedCell": normalized_cell,
        "rangeCell": range_cell,
        "tempCell": temp_cell,
        "cells": {
            "metric": metric_cell,
            "rawResult": raw_cell,
            "sensorRange": range_cell,
            "temperatureRange": temp_cell,
            "conditions": conditions_cell,
        },
    }

    # Determine unit-level self validity and canonical conversion options.
    status = COMPARABILITY_COMPARABLE
    reason_parts: list[str] = []
    if not metric_text:
        status = COMPARABILITY_INSUFFICIENT
        reason_parts.append("未报告评价指标")
    if not raw_text or value is None:
        status = COMPARABILITY_INSUFFICIENT
        reason_parts.append("未报告或无法解析原始结果数值")
    if status != COMPARABILITY_INSUFFICIENT and unit is None:
        status = COMPARABILITY_INSUFFICIENT
        reason_parts.append("未报告结果单位或无法识别单位基准")
    if unit is not None and unit.get("kind") == "pct_plain":
        status = COMPARABILITY_INSUFFICIENT if status == COMPARABILITY_INSUFFICIENT else COMPARABILITY_PARTIAL
        reason_parts.append("仅报告 %，未注明 %FS 或 %Reading 基准")
    if metric_cell.get("status") in (STATUS_CONFLICTING, STATUS_UNCERTAIN) or raw_cell.get("status") in (STATUS_CONFLICTING, STATUS_UNCERTAIN):
        status = COMPARABILITY_INSUFFICIENT
        reason_parts.append("指标或原始结果提取状态为 conflicting/uncertain，需人工复核后再比较")
    record["selfStatus"] = status
    record["selfReasons"] = reason_parts

    options: dict[str, dict] = {}
    if value is not None and unit is not None:
        kind = unit.get("kind")
        if kind == "pct_fs":
            options["pct_fs"] = {"value": value, "unit": "%FS"}
            if full_scale_pa:
                options["pressure_pa"] = {
                    "value": value / 100.0 * full_scale_pa, "unit": "Pa",
                    "converted": True,
                }
        elif kind == "pct_reading":
            options["pct_reading"] = {"value": value, "unit": "%Reading"}
        elif kind == "pct_plain":
            options["pct_plain"] = {"value": value, "unit": "%"}
        elif kind == "pressure":
            pa_value = value * unit["factor"]
            options["pressure_pa"] = {"value": pa_value, "unit": "Pa",
                                      "converted": unit["unit"] != "Pa"}
            if full_scale_pa:
                options["pct_fs"] = {
                    "value": pa_value / full_scale_pa * 100.0, "unit": "%FS",
                    "converted": True,
                }
        elif kind == "same":
            basis = unit.get("basis") or unit.get("unit") or ""
            if basis:
                options["same:" + basis] = {"value": value, "unit": unit.get("unit") or basis}
    record["options"] = options
    record["normalizedDisplay"] = "不适用"
    record["normalizedValue"] = None
    record["normalizedUnit"] = None
    return record


def _common_option(left: dict, right: dict) -> tuple[str, dict, dict] | None:
    preferred = ("pressure_pa", "pct_fs", "pct_reading", "pct_plain")
    left_opts = left.get("options") or {}
    right_opts = right.get("options") or {}
    for key in preferred:
        if key in left_opts and key in right_opts:
            return key, left_opts[key], right_opts[key]
    for key in left_opts:
        if key in right_opts and key not in preferred:
            return key, left_opts[key], right_opts[key]
    return None


def _condition_notes(left: dict, right: dict) -> list[str]:
    notes: list[str] = []
    lt = left.get("temperatureRangeParsed")
    rt = right.get("temperatureRangeParsed")
    if lt is not None and rt is not None:
        if not _ranges_equal(lt, rt):
            notes.append(
                f"实验温度范围不同（{left.get('temperatureRange')} vs {right.get('temperatureRange')}）"
            )
    elif (lt is not None) != (rt is not None):
        notes.append("实验温度范围信息不完整（部分记录未报告）")

    # Sensor range only matters directly when records use relative bases.
    basis_kinds = set()
    for record in (left, right):
        unit = record.get("unit")
        if unit:
            basis_kinds.add(unit.get("kind"))
    relative = bool(basis_kinds & {"pct_fs", "pct_reading", "pct_plain"})
    ls = left.get("sensorRangeParsed")
    rs = right.get("sensorRangeParsed")
    if ls is not None and rs is not None:
        if not _ranges_equal(ls, rs):
            notes.append(
                f"传感器量程不同（{left.get('sensorRange')} vs {right.get('sensorRange')}）"
            )
    elif relative and ((ls is not None) != (rs is not None)):
        notes.append("相对误差比较缺少一致的传感器量程信息（部分记录未报告）")

    lc = str(left.get("conditions") or "").strip()
    rc = str(right.get("conditions") or "").strip()
    if lc and rc:
        if _norm_token(lc) != _norm_token(rc):
            notes.append(f"实验条件不同（{lc} vs {rc}）")
    elif bool(lc) != bool(rc):
        notes.append("实验条件信息不完整（部分记录未报告）")
    return notes


def _compare_records(record: dict, baseline: dict | None) -> tuple[str, str]:
    """Compare one performance record against the baseline record."""
    if record.get("selfStatus") == COMPARABILITY_INSUFFICIENT:
        reasons = record.get("selfReasons") or ["信息不足"]
        return COMPARABILITY_INSUFFICIENT, "；".join(dict.fromkeys(reasons))
    if baseline is None:
        return record.get("selfStatus") or COMPARABILITY_INSUFFICIENT, "；".join(record.get("selfReasons") or [])
    if baseline.get("selfStatus") == COMPARABILITY_INSUFFICIENT:
        return COMPARABILITY_INSUFFICIENT, "基准记录信息不足，无法核对可比性"

    lf = record.get("metricFamily") or ""
    rf = baseline.get("metricFamily") or ""
    if not lf or not rf:
        return COMPARABILITY_INSUFFICIENT, "评价指标类型无法确定"
    if lf != rf:
        return COMPARABILITY_NOT, f"评价指标类型不同（{record.get('metric')} vs {baseline.get('metric')}），禁止直接排名"

    common = _common_option(record, baseline)
    unit = record.get("unit") or {}
    base_unit = baseline.get("unit") or {}
    if common is None:
        kinds = {unit.get("kind"), base_unit.get("kind")}
        if "pct_fs" in kinds and "pct_reading" in kinds:
            return COMPARABILITY_NOT, "%FS 与 %Reading 基准不同且缺少读数基准，禁止直接换算或排名"
        if "pct_reading" in kinds and ("pressure" in kinds or "pct_fs" in kinds):
            return COMPARABILITY_NOT, "%Reading 与 %FS/压力单位缺少读数基准，禁止直接换算或排名"
        if "pct_plain" in kinds:
            return COMPARABILITY_INSUFFICIENT, "相对误差未注明 %FS 或 %Reading 基准，无法确认可比性"
        # %FS vs absolute with missing full scale, or unrelated units.
        if kinds & {"pressure", "pct_fs"} and not (kinds <= {"pressure"}):
            return COMPARABILITY_INSUFFICIENT, "缺少明确满量程（full scale）信息，无法在 %FS 与压力单位之间换算"
        return COMPARABILITY_NOT, (
            f"单位或基准不兼容（{record.get('rawResult')} vs {baseline.get('rawResult')}），禁止直接比较"
        )

    key, record_opt, base_opt = common
    record["normalizedValue"] = record_opt["value"]
    record["normalizedUnit"] = record_opt["unit"]
    record["normalizedDisplay"] = f"{_format_number(record_opt['value'])} {record_opt['unit']}".strip()
    if key == "pct_plain":
        # Same display but ambiguous basis.
        return COMPARABILITY_INSUFFICIENT, "相对误差仅报告 %，未注明 %FS 或 %Reading 基准，无法确认可比性"

    notes = _condition_notes(record, baseline)
    both_pct_fs = (
        (unit.get("kind") == "pct_fs") and (base_unit.get("kind") == "pct_fs")
    )
    if both_pct_fs or key == "pct_fs":
        if not record.get("fullScalePa") or not baseline.get("fullScalePa"):
            return COMPARABILITY_INSUFFICIENT, (
                "缺少明确满量程上下文（满量程值、单位与定义），%FS 跨研究直接比较或排名不安全"
            )
        span_a = record.get("fullScalePa")
        span_b = baseline.get("fullScalePa")
        if span_a and span_b and abs(span_a - span_b) > max(1e-9, 1e-9 * max(span_a, span_b)):
            notes.append(
                f"满量程不同（{record.get('sensorRange')} vs {baseline.get('sensorRange')}），"
                "相同 %FS 对应绝对误差不同"
            )
    if notes:
        return COMPARABILITY_PARTIAL, "；".join(notes)
    return COMPARABILITY_COMPARABLE, "评价指标与单位基准一致，实验条件未发现冲突"


# ---------------------------------------------------------------------------
# Optional comparability module + comparability_fn adapters
# ---------------------------------------------------------------------------

_COMPARABILITY_FUNCTION_CANDIDATES = (
    "assess_comparability", "evaluate_comparability", "check_comparability",
    "compare_records", "compare_metrics", "assess_pair", "comparability",
)


def _load_comparability_module():
    candidates = (
        "workbench.services.comparability",
        "workbench.comparability",
        "comparability",
    )
    for name in candidates:
        try:
            module = importlib.import_module(name)
            if module is not None:
                return module, name
        except Exception:  # noqa: BLE001 - optional helper must never break fallback
            continue
    return None, None


def _parse_comparability_return(raw: Any) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return {"status": COMPARABILITY_COMPARABLE if raw else COMPARABILITY_NOT,
                "reason": "由外部可比性函数判定"}
    if isinstance(raw, str):
        text = raw.strip()
        if text in VALID_COMPARABILITY:
            return {"status": text}
        return None
    if isinstance(raw, (tuple, list)) and len(raw) >= 1:
        status = str(raw[0]).strip()
        reason = str(raw[1]).strip() if len(raw) > 1 and raw[1] is not None else ""
        if status in VALID_COMPARABILITY:
            return {"status": status, "reason": reason}
        return None
    if isinstance(raw, dict):
        status = None
        for key in ("status", "comparability", "comparabilityStatus", "level", "state", "result"):
            value = raw.get(key)
            if isinstance(value, str) and value.strip() in VALID_COMPARABILITY:
                status = value.strip()
                break
            if isinstance(value, dict):
                inner = value.get("status")
                if isinstance(inner, str) and inner.strip() in VALID_COMPARABILITY:
                    status = inner.strip()
                    break
        if status is None and isinstance(raw.get("comparable"), bool):
            status = COMPARABILITY_COMPARABLE if raw["comparable"] else COMPARABILITY_NOT
        if status is None and isinstance(raw.get("rankingAllowed"), bool):
            status = COMPARABILITY_COMPARABLE if raw["rankingAllowed"] else COMPARABILITY_NOT
        if status is None:
            return None
        reason = ""
        for key in ("reason", "comparabilityReason", "message", "detail", "details", "warning", "note"):
            value = raw.get(key)
            if value not in (None, ""):
                reason = _to_display(value)
                break
        if not reason:
            for key in ("blockedReasons", "reasons", "warnings"):
                value = raw.get(key)
                if isinstance(value, (list, tuple)):
                    candidates = [
                        _to_display(item) for item in value
                        if _to_display(item) and not _to_display(item).startswith("UNVERIFIED_RECORD")
                    ]
                    if candidates:
                        reason = "；".join(candidates[:2])
                        break
                elif value not in (None, ""):
                    reason = _to_display(value)
                    break
        out = {"status": status, "reason": reason}
        norm = _pick_value(raw, ("normalizedResult", "normalized", "result", "value"))
        if isinstance(norm, dict):
            out["normalizedValue"] = _pick_value(norm, ("value", "normalizedValue", "convertedValue"))
            out["normalizedUnit"] = _pick_value(norm, ("unit", "normalizedUnit", "convertedUnit"))
            if out["normalizedValue"] is not None:
                out["normalizedDisplay"] = (
                    f"{_format_number(float(out['normalizedValue'])) if _extract_number(out['normalizedValue']) is not None else out['normalizedValue']} "
                    f"{out.get('normalizedUnit') or ''}"
                ).strip()
        return out
    return None


def _call_with_context(fn, record: dict, baseline: dict | None):
    """Call a callback with flexible one-/two-argument or named signatures."""
    if not callable(fn):
        return None
    context = {
        "record": record,
        "left": record,
        "right": baseline,
        "baseline": baseline,
        "metric": record.get("metric"),
        "metric_name": record.get("metric"),
        "metricFamily": record.get("metricFamily"),
        "unit": (record.get("unit") or {}).get("unit") or "",
        "rawValue": record.get("rawValue"),
        "value": record.get("rawValue"),
        "sensorRange": record.get("sensorRange"),
        "sensor_range": record.get("sensorRange"),
        "temperatureRange": record.get("temperatureRange"),
        "temperature_range": record.get("temperatureRange"),
        "conditions": record.get("conditions"),
        "records": [record, baseline] if baseline is not None else [record],
        "documents": [record, baseline] if baseline is not None else [record],
    }
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        params = list(sig.parameters.values())
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        required_named = [
            p for p in params
            if p.kind in (inspect.Parameter.KEYWORD_ONLY,) and p.default is inspect.Parameter.empty
        ]
        has_var_positional = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        # Named keyword-only call first.
        if required_named or (params and all(
            p.kind == inspect.Parameter.KEYWORD_ONLY for p in params if p.default is inspect.Parameter.empty
        ) and any(p.kind == inspect.Parameter.KEYWORD_ONLY for p in params)):
            kwargs = {}
            possible = True
            for param in params:
                if param.kind == inspect.Parameter.VAR_KEYWORD:
                    continue
                if param.name in context:
                    kwargs[param.name] = context[param.name]
                elif param.default is inspect.Parameter.empty:
                    possible = False
                    break
            if possible and kwargs:
                try:
                    return fn(**kwargs)
                except Exception:  # noqa: BLE001
                    pass
        # If parameters are named like metric/unit/value, pass scalars.
        scalar_names = {"metric", "unit", "value", "raw_value", "metric_name", "sensor_range",
                        "temperature_range", "conditions"}
        if len(positional) >= 2 and all(p.name in scalar_names for p in positional[:2]):
            try:
                return fn(*[context[p.name] for p in positional[:2]])
            except Exception:  # noqa: BLE001
                pass
        if len(positional) == 1:
            name = positional[0].name
            if name in ("records", "documents", "rows") and baseline is not None:
                try:
                    return fn([record, baseline])
                except Exception:  # noqa: BLE001
                    pass
            arg = record if name not in context or name == "record" else context[name]
            try:
                return fn(arg)
            except Exception:  # noqa: BLE001
                pass
        if len(positional) >= 2 or has_var_positional:
            try:
                return fn(record, baseline)
            except Exception:  # noqa: BLE001
                pass
        if has_var_keyword:
            try:
                return fn(**{k: v for k, v in context.items() if k in ("record", "left", "right", "metric", "unit")})
            except Exception:  # noqa: BLE001
                pass
        if not positional and not required_named:
            try:
                return fn()
            except Exception:  # noqa: BLE001
                pass
        return None
    # No signature available: try common forms.
    for args in ((record, baseline), (record,), ()):
        try:
            return fn(*args)
        except Exception:  # noqa: BLE001
            continue
    return None


def _external_adapter(record: dict) -> dict:
    """Map an internal performance record to the shared comparability schema."""
    unit_info = record.get("unit") if isinstance(record.get("unit"), dict) else {}
    unit_text = unit_info.get("unit") or ""
    adapter: dict[str, Any] = {
        "documentId": record.get("documentId") or record.get("reportId") or "",
        "studyId": record.get("documentId") or record.get("reportId") or "",
        "metric": record.get("metric") or "",
        "unit": unit_text,
        "rawValue": record.get("rawValue"),
    }
    full_scale_pa = record.get("fullScalePa")
    if full_scale_pa:
        adapter["fullScaleValue"] = full_scale_pa / 1000.0
        adapter["fullScaleUnit"] = "kPa"
        source = record.get("fullScaleSource") or "量程字段"
        raw_range = record.get("fullScaleRaw") or record.get("sensorRangeRaw") or ""
        adapter["fsDefinition"] = (
            f"满量程跨度（来自 {source}：{raw_range}，换算为 {full_scale_pa / 1000.0:g} kPa）"
        )
    if record.get("temperatureRangeRaw"):
        adapter["temperatureRange"] = record.get("temperatureRangeRaw")
    if record.get("conditionsRaw"):
        adapter["condition"] = record.get("conditionsRaw")
    pressure_type = record.get("pressureModeRaw") or record.get("sensorTypeRaw")
    if pressure_type:
        adapter["pressureType"] = pressure_type
    real_bench = _tristate(record.get("realBenchRaw")) if record.get("realBenchRaw") not in (None, "") else None
    if real_bench is True:
        adapter["environment"] = "bench"
    elif real_bench is False:
        adapter["environment"] = "simulation"
    cross = _tristate(record.get("crossDeviceRaw")) if record.get("crossDeviceRaw") not in (None, "") else None
    if cross is True:
        adapter["crossDevice"] = True
    elif cross is False:
        adapter["crossDevice"] = False
    independent = _tristate(record.get("independentTestRaw")) if record.get("independentTestRaw") not in (None, "") else None
    if independent is True:
        adapter["split"] = "test"
    return adapter


def _assessment_severity(status: str) -> int:
    return {
        COMPARABILITY_COMPARABLE: 0,
        COMPARABILITY_PARTIAL: 1,
        COMPARABILITY_INSUFFICIENT: 2,
        COMPARABILITY_NOT: 3,
    }.get(status, 2)


def _external_assess_pair(module, record_a: dict, record_b: dict) -> dict | None:
    """Assess a distinct pair using the shared comparability module."""
    if module is None:
        return None
    fn = getattr(module, "assess_comparability", None)
    if callable(fn):
        try:
            parsed = _parse_comparability_return(fn(_external_adapter(record_a), _external_adapter(record_b)))
        except Exception:  # noqa: BLE001
            parsed = None
        if parsed:
            return parsed
    for name in _COMPARABILITY_FUNCTION_CANDIDATES:
        if name == "assess_comparability":
            continue
        candidate = getattr(module, name, None)
        if callable(candidate):
            parsed = _parse_comparability_return(_call_with_context(candidate, record_a, record_b))
            if parsed:
                return parsed
    return None


def _apply_assessment_result(record: dict, parsed: dict, source: str) -> None:
    status = parsed.get("status")
    if status not in VALID_COMPARABILITY:
        return
    reason = parsed.get("reason") or ""
    record["comparabilityStatus"] = status
    record["comparabilityReason"] = reason or record.get("comparabilityReason") or ""
    record["comparabilitySource"] = source
    if parsed.get("normalizedDisplay"):
        record["normalizedDisplay"] = parsed["normalizedDisplay"]
        record["normalizedValue"] = parsed.get("normalizedValue")
        record["normalizedUnit"] = parsed.get("normalizedUnit")
    elif parsed.get("normalizedValue") is not None:
        record["normalizedValue"] = parsed["normalizedValue"]
        record["normalizedUnit"] = parsed.get("normalizedUnit") or record.get("normalizedUnit")
        unit = record.get("normalizedUnit") or ""
        value = parsed["normalizedValue"]
        number = _extract_number(value)
        record["normalizedDisplay"] = (
            f"{_format_number(number) if number is not None else _to_display(value)} {unit}".strip()
        )


# ---------------------------------------------------------------------------
# Matrix builders
# ---------------------------------------------------------------------------

METHOD_COLUMNS = [
    ("paper", "论文"), ("year", "年份"), ("researchQuestion", "研究问题"),
    ("sensorType", "传感器类型"), ("pressureMode", "压力模式"),
    ("algorithm", "算法名称"), ("coreMethod", "核心方法"),
    ("inputFeatures", "输入特征"), ("onlineUpdate", "在线更新能力"),
    ("validation", "验证方式"), ("source", "原文出处"),
]
PERFORMANCE_COLUMNS = [
    ("paper", "论文"), ("algorithm", "算法"), ("sensorRange", "传感器量程"),
    ("temperatureRange", "温度范围"), ("metric", "评价指标"),
    ("rawResult", "原始结果"), ("normalizedResult", "统一单位结果"),
    ("conditions", "实验条件"), ("comparability", "可比性状态及理由"),
    ("source", "原文出处"),
]
DEPLOYMENT_COLUMNS = [
    ("paper", "论文"), ("deploymentPlatform", "部署平台"), ("mcu", "MCU 型号"),
    ("parameterCount", "参数量"), ("flash", "Flash"), ("ram", "RAM"),
    ("inferenceSpeed", "推理速度"), ("power", "功耗"),
    ("actuallyDeployed", "是否实际部署"), ("source", "原文出处"),
]
EVIDENCE_COLUMNS = [
    ("paper", "论文"), ("evidenceRole", "证据角色"),
    ("realBenchExperiment", "真实台架实验"), ("independentTestSet", "独立测试集"),
    ("crossDeviceValidation", "跨器件验证"), ("crossTimeValidation", "跨时间验证"),
    ("longTermDrift", "长期漂移报告"),
    ("referenceSamplingOverhead", "参考采样开销"), ("source", "原文出处"),
]

MATRIX_COLUMNS = {
    "methods": METHOD_COLUMNS,
    "performance": PERFORMANCE_COLUMNS,
    "deployment": DEPLOYMENT_COLUMNS,
    "evidence": EVIDENCE_COLUMNS,
}

_ROW_SNAKE_ALIASES = {
    "researchQuestion": "research_question",
    "sensorType": "sensor_type",
    "pressureMode": "pressure_mode",
    "algorithm": "algorithm_name",
    "coreMethod": "core_method",
    "inputFeatures": "input_features",
    "onlineUpdate": "online_update",
    "validation": "validation_method",
    "sensorRange": "sensor_range",
    "temperatureRange": "temperature_range",
    "rawResult": "raw_result",
    "normalizedResult": "normalized_result",
    "deploymentPlatform": "deployment_platform",
    "mcu": "mcu_model",
    "parameterCount": "parameter_count",
    "inferenceSpeed": "inference_speed",
    "actuallyDeployed": "actually_deployed",
    "evidenceRole": "evidence_role",
    "realBenchExperiment": "real_bench_experiment",
    "independentTestSet": "independent_test_set",
    "crossDeviceValidation": "cross_device_validation",
    "crossTimeValidation": "cross_time_validation",
    "longTermDrift": "long_term_drift",
    "referenceSamplingOverhead": "reference_sampling_overhead",
    "comparabilityStatus": "comparability_status",
    "comparabilityReason": "comparability_reason",
    "comparability": "comparability_summary",
    "researchQuestion": "research_question",
}

MATRIX_TITLES = {
    "methods": "研究方法比较矩阵",
    "performance": "实验性能比较矩阵",
    "deployment": "工程部署比较矩阵",
    "evidence": "研究证据比较矩阵",
}


def _paper_label(doc: dict) -> str:
    return doc.get("title") or doc.get("reportId") or doc.get("documentId") or MISSING


def _row_base(doc: dict) -> dict:
    title = doc.get("title") or ""
    report_id = doc.get("reportId") or ""
    document_id = doc.get("documentId") or ""
    paper = title or report_id or document_id or MISSING
    year = doc.get("year")
    if _is_empty_value(year):
        year = MISSING
    return {
        "paper": paper,
        "title": title,
        "documentId": document_id,
        "reportId": report_id,
        "year": year,
    }


def _make_row(doc: dict, columns: list[tuple[str, str]], cells: dict[str, dict],
              positions: dict[str, tuple]) -> dict:
    base = _row_base(doc)
    row = dict(base)
    row["cells"] = {}
    row["fieldStatus"] = {}
    row["columnPositions"] = positions
    all_evidence: list[dict] = []
    for key, label in columns:
        if key in ("paper", "year", "source"):
            continue
        cell = cells.get(key) or _cell_from_fields([], key)
        row["cells"][key] = cell
        row["fieldStatus"][key] = cell.get("status") or STATUS_NOT_REPORTED
        row[key] = cell.get("value")
        row[label] = row[key]
        all_evidence.extend(cell.get("evidence") or [])
    # Source column aggregates every citation in the row.
    all_evidence = _dedupe_evidence(all_evidence)
    row["论文"] = row["paper"]
    row["年份"] = row["year"]
    source_text = _format_evidence_source(all_evidence)
    source_cell = {
        "value": source_text, "display": source_text,
        "status": STATUS_REPORTED if all_evidence else STATUS_NOT_REPORTED,
        "evidence": all_evidence, "source": source_text,
    }
    row["cells"]["source"] = source_cell
    row["fieldStatus"]["source"] = source_cell["status"]
    row["source"] = source_text
    row["原文出处"] = source_text
    row["evidence"] = all_evidence
    row["citations"] = all_evidence
    # Cells for paper/year are metadata, not evidence-bearing extraction fields.
    paper_cell = {"value": row["paper"], "display": row["paper"], "status": STATUS_REPORTED,
                  "evidence": [], "source": ""}
    year_cell = {"value": row["year"], "display": row["year"], "status": STATUS_REPORTED,
                 "evidence": [], "source": ""}
    row["cells"]["paper"] = paper_cell
    row["cells"]["year"] = year_cell
    row["fieldStatus"].setdefault("paper", STATUS_REPORTED)
    row["fieldStatus"].setdefault("year", STATUS_REPORTED)
    for camel, snake in _ROW_SNAKE_ALIASES.items():
        if camel in row and snake not in row:
            row[snake] = row[camel]
    return row


def _make_matrix(name: str, rows: list[dict], columns: list[tuple[str, str]],
                 positions: dict[str, tuple]) -> dict:
    return {
        "name": name,
        "title": MATRIX_TITLES[name],
        "columns": [label for _, label in columns],
        "columnKeys": [key for key, _ in columns],
        "columnDefs": [{"key": key, "label": label} for key, label in columns],
        "rows": rows,
        "rowCount": len(rows),
    }


def _build_methods_matrix(docs: list[dict]) -> dict:
    columns = METHOD_COLUMNS
    positions: dict[str, tuple] = {}
    rows: list[dict] = []
    for doc in docs:
        indexes = _all_indexes_for_doc(doc)
        cells = {
            "researchQuestion": _aggregate_cell(indexes, "researchQuestion"),
            "sensorType": _aggregate_cell(indexes, "sensorType"),
            "pressureMode": _aggregate_cell(indexes, "pressureMode"),
            "algorithm": _aggregate_cell(indexes, "algorithm"),
            "coreMethod": _aggregate_cell(indexes, "coreMethod"),
            "inputFeatures": _aggregate_cell(indexes, "inputFeatures"),
            "onlineUpdate": _aggregate_cell(indexes, "onlineUpdate"),
            "validation": _aggregate_cell(indexes, "validation"),
        }
        rows.append(_make_row(doc, columns, cells, positions))
    return _make_matrix("methods", rows, columns, positions)


def _build_deployment_matrix(docs: list[dict]) -> dict:
    columns = DEPLOYMENT_COLUMNS
    positions: dict[str, tuple] = {}
    rows: list[dict] = []
    for doc in docs:
        indexes = _all_indexes_for_doc(doc)
        cells = {
            "deploymentPlatform": _aggregate_cell(indexes, "deploymentPlatform"),
            "mcu": _aggregate_cell(indexes, "mcu"),
            "parameterCount": _aggregate_cell(indexes, "parameterCount"),
            "flash": _aggregate_cell(indexes, "flash"),
            "ram": _aggregate_cell(indexes, "ram"),
            "inferenceSpeed": _aggregate_cell(indexes, "inferenceSpeed"),
            "power": _aggregate_cell(indexes, "power"),
            "actuallyDeployed": _aggregate_cell(indexes, "actuallyDeployed"),
        }
        # When a paper reports only an MCU/embedded platform, expose it in the
        # deployment platform column too (still backed by the same evidence).
        if cells["deploymentPlatform"]["status"] != STATUS_REPORTED and cells["mcu"]["status"] == STATUS_REPORTED:
            platform_cell = dict(cells["mcu"])
            platform_cell["derivedFrom"] = "mcu"
            platform_cell["source"] = (
                (platform_cell.get("source") or "") + "（派生自 MCU/嵌入式平台字段）"
            )
            cells["deploymentPlatform"] = platform_cell
        rows.append(_make_row(doc, columns, cells, positions))
    return _make_matrix("deployment", rows, columns, positions)


_ROLE_ALIASES = (
    ("核心研究", ("核心研究", "核心", "core", "primary", "main study", "核心论文")),
    ("相邻证据", ("相邻证据", "相邻", "adjacent", "related", "supporting", "邻近")),
    ("方法旁证", ("方法旁证", "旁证", "方法", "method", "review", "综述", "citational")),
)


def _canonical_role(value: Any) -> str:
    text = _to_display(value).strip()
    if not text:
        return ""
    for canonical, aliases in _ROLE_ALIASES:
        if text == canonical:
            return canonical
        low = text.lower()
        for alias in aliases:
            if low == alias.lower() or alias.lower() in low:
                return canonical
    return text


def _derived_evidence_role(doc: dict, indexes: list[dict]) -> dict | None:
    raw = doc.get("raw") or {}
    explicit_role = _pick_value(raw, (
        "evidenceRole", "evidence_role", "role", "证据角色",
    ))
    doc_type = _to_display(_pick_value(raw, (
        "documentType", "document_type", "docType", "doc_type", "文档类型",
    )))
    doc_type_low = doc_type.lower()
    if not _is_empty_value(explicit_role):
        text = _to_display(explicit_role)
        low = text.lower()
        mapped = _canonical_role(text)
        if any(token in low for token in ("review", "survey", "综述")):
            mapped = "方法旁证"
        return {
            "value": mapped, "display": mapped, "status": STATUS_REPORTED,
            "derived": True, "evidence": [], "source": "派生自文档元数据（证据角色）",
            "rawValue": text, "unit": "", "normalizedValue": "", "normalizedUnit": "",
        }
    if doc_type_low:
        if any(token in doc_type_low for token in ("review", "survey", "综述")):
            return {
                "value": "方法旁证", "display": "方法旁证", "status": STATUS_REPORTED,
                "derived": True, "evidence": [], "source": "派生自文档类型（review/survey）",
                "rawValue": doc_type, "unit": "", "normalizedValue": "", "normalizedUnit": "",
            }
        if any(token in doc_type_low for token in ("catalog", "advertisement", "广告", "目录")):
            return {
                "value": "方法旁证", "display": "方法旁证", "status": STATUS_REPORTED,
                "derived": True, "evidence": [], "source": "派生自文档类型（非科研目录/广告）",
                "rawValue": doc_type, "unit": "", "normalizedValue": "", "normalizedUnit": "",
            }
    real_bench = _aggregate_cell(indexes, "realBenchExperiment")
    if real_bench["status"] == STATUS_REPORTED:
        state = _tristate(real_bench["value"])
        if state is True:
            return {
                "value": "核心研究", "display": "核心研究", "status": STATUS_REPORTED,
                "derived": True, "evidence": real_bench.get("evidence") or [],
                "source": "派生自真实台架实验字段", "rawValue": "", "unit": "",
                "normalizedValue": "", "normalizedUnit": "",
            }
        if state is False:
            return {
                "value": "方法旁证", "display": "方法旁证", "status": STATUS_REPORTED,
                "derived": True, "evidence": real_bench.get("evidence") or [],
                "source": "派生自仿真/非台架实验字段", "rawValue": "", "unit": "",
                "normalizedValue": "", "normalizedUnit": "",
            }
    title = (doc.get("title") or "").lower()
    if any(token in title for token in ("综述", "review", "survey", "进展")):
        return {
            "value": "方法旁证", "display": "方法旁证", "status": STATUS_REPORTED,
            "derived": True, "evidence": [], "source": "派生自标题类型", "rawValue": "",
            "unit": "", "normalizedValue": "", "normalizedUnit": "",
        }
    return None


_VALIDATION_DERIVED_PATTERNS = {
    "crossDeviceValidation": (
        r"跨器件|跨传感器|多器件|cross[-_ ]?device|cross[-_ ]?sensor|multi[-_ ]?device",
        "跨器件验证",
    ),
    "crossTimeValidation": (
        r"跨时间|跨时段|cross[-_ ]?time|different\s+(?:time|session)|multi[-_ ]?time",
        "跨时间验证",
    ),
    "independentTestSet": (
        r"独立测试|独立验证|独立测试集|测试集|hold[-_ ]?out|independent\s+(?:test|validation|set)|test\s+set",
        "独立测试集",
    ),
    "longTermDrift": (
        r"长期漂移|长期稳定|长期老化|long[-_ ]?term\s+(?:drift|stability|aging)|drift\s+tracking|漂移跟踪",
        "长期漂移报告",
    ),
}

_BOOL_TOKEN_DISPLAY = {
    "true": "是", "yes": "是", "1": "是", "bench": "是", "supported": "是", "online": "是",
    "false": "否", "no": "否", "0": "否", "simulation": "否", "unsupported": "否", "offline": "否",
}


def _derive_validation_cell(indexes: list[dict], canonical: str) -> dict | None:
    spec = _VALIDATION_DERIVED_PATTERNS.get(canonical)
    if not spec:
        return None
    pattern, label = spec
    validation_cell = _aggregate_cell(indexes, "validation")
    if validation_cell.get("status") != STATUS_REPORTED:
        return None
    texts = [comparison_text for comparison_text in [
        _to_display(validation_cell.get("value")),
    ] if comparison_text]
    for ev in validation_cell.get("evidence") or []:
        if ev.get("quote"):
            texts.append(_to_display(ev.get("quote")))
    joined = " \n ".join(texts)
    if not re.search(pattern, joined, flags=re.IGNORECASE):
        return None
    return {
        "value": "是", "display": "是", "status": STATUS_REPORTED, "derived": True,
        "derivedFrom": "validation",
        "evidence": validation_cell.get("evidence") or [],
        "source": f"派生自验证方式字段（匹配“{label}”）",
        "rawValue": validation_cell.get("value"),
        "unit": "", "normalizedValue": "", "normalizedUnit": "",
    }


def _evidence_cells_for_doc(doc: dict, indexes: list[dict] | None = None) -> dict[str, dict]:
    """Return evidence-matrix cells for one normalized doc, including derived ones."""
    if indexes is None:
        indexes = _all_indexes_for_doc(doc)
    cells = {
        "evidenceRole": _aggregate_cell(indexes, "evidenceRole"),
        "realBenchExperiment": _aggregate_cell(indexes, "realBenchExperiment"),
        "independentTestSet": _aggregate_cell(indexes, "independentTestSet"),
        "crossDeviceValidation": _aggregate_cell(indexes, "crossDeviceValidation"),
        "crossTimeValidation": _aggregate_cell(indexes, "crossTimeValidation"),
        "longTermDrift": _aggregate_cell(indexes, "longTermDrift"),
        "referenceSamplingOverhead": _aggregate_cell(indexes, "referenceSamplingOverhead"),
    }
    for key in ("crossDeviceValidation", "crossTimeValidation", "independentTestSet", "longTermDrift"):
        if cells[key]["status"] != STATUS_REPORTED:
            derived = _derive_validation_cell(indexes, key)
            if derived is not None:
                cells[key] = derived
    if cells["evidenceRole"]["status"] != STATUS_REPORTED:
        derived = _derived_evidence_role(doc, indexes)
        if derived is not None:
            cells["evidenceRole"] = derived
    if cells["evidenceRole"]["status"] == STATUS_REPORTED:
        cells["evidenceRole"]["value"] = _canonical_role(
            cells["evidenceRole"].get("rawValue") or cells["evidenceRole"].get("value")
        )
        cells["evidenceRole"]["display"] = cells["evidenceRole"]["value"]
    # Normalise pure boolean tokens (bench/simulation/true/false) for the
    # evidence matrix display while keeping raw values in cell metadata.
    for key in ("realBenchExperiment", "independentTestSet", "crossDeviceValidation",
                "crossTimeValidation", "longTermDrift"):
        cell = cells[key]
        if cell.get("status") == STATUS_REPORTED and not cell.get("derived"):
            raw_text = _to_display(cell.get("value")).strip().lower()
            if raw_text in _BOOL_TOKEN_DISPLAY:
                cell["rawValue"] = cell.get("value")
                cell["value"] = _BOOL_TOKEN_DISPLAY[raw_text]
                cell["display"] = cell["value"]
    return cells


def _build_evidence_matrix(docs: list[dict]) -> dict:
    columns = EVIDENCE_COLUMNS
    positions: dict[str, tuple] = {}
    rows: list[dict] = []
    for doc in docs:
        indexes = _all_indexes_for_doc(doc)
        cells = _evidence_cells_for_doc(doc, indexes)
        rows.append(_make_row(doc, columns, cells, positions))
    return _make_matrix("evidence", rows, columns, positions)


def _schema_metric_overlay(metric_key: str, label: str, field: dict, doc: dict,
                           exp_meta: dict) -> list[dict]:
    """Create synthetic ``metric`` + ``rawResult`` fields from a template metric field."""
    raw = field.get("rawValue")
    if _is_empty_value(raw):
        raw = field.get("value")
    if _is_empty_value(raw):
        raw = field.get("numericValue")
    unit = field.get("unit") or ""
    common = {
        "status": field.get("status") or STATUS_REPORTED,
        "verificationStatus": field.get("verificationStatus") or "pending",
        "evidence": field.get("evidence") or [],
        "quote": field.get("quote") or "",
        "pageNumber": field.get("pageNumber"),
        "section": field.get("section") or "",
        "source": field.get("source") or "",
        "notes": field.get("notes") or "",
    }
    metric_field = _normalize_field_entry(
        "metric", {**common, "value": label, "rawValue": label}, doc, exp_meta,
    )
    raw_field = _normalize_field_entry(
        "rawResult",
        {**common, "value": raw, "rawValue": raw, "unit": unit},
        doc, exp_meta,
    )
    return [metric_field, raw_field]


def _schema_metric_rows(doc: dict, chain: list[dict[str, list[dict]]],
                        exp_meta: dict, columns: list[tuple[str, str]]) -> list[tuple[dict, list[dict[str, list[dict]]]]]:
    rows: list[tuple[dict, list[dict[str, list[dict]]]]] = []
    for metric_key, label in SCHEMA_METRIC_LABELS.items():
        for index in chain:
            fields = _fields_for_target(index, metric_key)
            for source_field in fields:
                status = source_field.get("status") or STATUS_NOT_REPORTED
                if status in (STATUS_NOT_REPORTED, STATUS_NOT_APPLICABLE):
                    continue
                if _is_empty_value(source_field.get("value")) and _is_empty_value(source_field.get("rawValue")) and _is_empty_value(source_field.get("numericValue")):
                    continue
                overlay = _schema_metric_overlay(metric_key, label, source_field, doc, exp_meta)
                overlay_index = _index_fields(overlay)
                new_chain = [overlay_index] + chain
                row = _make_row(doc, columns, {
                    "algorithm": _pick_chain_cell(new_chain, "algorithm"),
                    "sensorRange": _pick_chain_cell(new_chain, "sensorRange"),
                    "temperatureRange": _pick_chain_cell(new_chain, "temperatureRange"),
                    "metric": _pick_chain_cell(new_chain, "metric"),
                    "rawResult": _pick_chain_cell(new_chain, "rawResult"),
                    "conditions": _pick_chain_cell(new_chain, "conditions"),
                }, {})
                row["experimentId"] = exp_meta.get("experimentId") or ""
                row["experimentName"] = exp_meta.get("name") or ""
                rows.append((row, new_chain))
    return rows


def _build_performance_rows(doc: dict) -> list[tuple[dict, list[dict[str, list[dict]]]]]:
    """Return (row, chain_indexes) for each experiment/result/metric record."""
    doc_index = _doc_field_index(doc)
    outputs: list[tuple[dict, list[dict[str, list[dict]]]]] = []
    experiments = doc.get("experiments") or []
    columns = PERFORMANCE_COLUMNS

    def build_regular_row(chain: list[dict[str, list[dict]]], exp_meta: dict) -> None:
        metric_cell = _pick_chain_cell(chain, "metric")
        if metric_cell.get("status") == STATUS_REPORTED:
            row = _make_row(doc, columns, {
                "algorithm": _pick_chain_cell(chain, "algorithm"),
                "sensorRange": _pick_chain_cell(chain, "sensorRange"),
                "temperatureRange": _pick_chain_cell(chain, "temperatureRange"),
                "metric": metric_cell,
                "rawResult": _pick_chain_cell(chain, "rawResult"),
                "conditions": _pick_chain_cell(chain, "conditions"),
            }, {})
            row["experimentId"] = exp_meta.get("experimentId") or ""
            row["experimentName"] = exp_meta.get("name") or ""
            outputs.append((row, chain))
            return
        # No explicit generic metric field: try template metric fields (rmse, mae, ...).
        schema_rows = _schema_metric_rows(doc, chain, exp_meta, columns)
        if schema_rows:
            outputs.extend(schema_rows)
            return
        row = _make_row(doc, columns, {
            "algorithm": _pick_chain_cell(chain, "algorithm"),
            "sensorRange": _pick_chain_cell(chain, "sensorRange"),
            "temperatureRange": _pick_chain_cell(chain, "temperatureRange"),
            "metric": metric_cell,
            "rawResult": _pick_chain_cell(chain, "rawResult"),
            "conditions": _pick_chain_cell(chain, "conditions"),
        }, {})
        row["experimentId"] = exp_meta.get("experimentId") or ""
        row["experimentName"] = exp_meta.get("name") or ""
        outputs.append((row, chain))

    if not experiments:
        build_regular_row([doc_index], {})
        return outputs

    for exp in experiments:
        exp_meta = {
            "experimentId": exp.get("experimentId") or "",
            "name": exp.get("name") or "",
        }
        exp_index = _exp_field_index(exp)
        overlays = exp.get("resultOverlays") or []
        if overlays:
            for overlay in overlays:
                overlay_index = _index_fields(overlay)
                chain = [overlay_index, exp_index, doc_index]
                # Result overlays already carry metric/rawResult; if only generic
                # fields exist fall back to schema metric fields on the chain.
                metric_cell = _pick_chain_cell(chain, "metric")
                if metric_cell.get("status") != STATUS_REPORTED:
                    schema_rows = _schema_metric_rows(doc, chain, exp_meta, columns)
                    if schema_rows:
                        outputs.extend(schema_rows)
                        continue
                row = _make_row(doc, columns, {
                    "algorithm": _pick_chain_cell(chain, "algorithm"),
                    "sensorRange": _pick_chain_cell(chain, "sensorRange"),
                    "temperatureRange": _pick_chain_cell(chain, "temperatureRange"),
                    "metric": metric_cell,
                    "rawResult": _pick_chain_cell(chain, "rawResult"),
                    "conditions": _pick_chain_cell(chain, "conditions"),
                }, {})
                row["experimentId"] = exp_meta.get("experimentId") or ""
                row["experimentName"] = exp_meta.get("name") or ""
                outputs.append((row, chain))
        else:
            chain = [exp_index, doc_index]
            build_regular_row(chain, exp_meta)
    return outputs

def _build_performance_matrix(docs: list[dict], comparability_fn=None) -> dict:
    columns = PERFORMANCE_COLUMNS
    positions: dict[str, tuple] = {}
    entries: list[dict] = []
    for doc in docs:
        for row, chain in _build_performance_rows(doc):
            metric_record = _build_metric_record(row, doc, chain)
            entries.append({"row": row, "record": metric_record, "doc": doc})

    # Find the first self-valid record as baseline for row-level checks.
    baseline = None
    baseline_index = None
    for index, entry in enumerate(entries):
        if entry["record"].get("selfStatus") != COMPARABILITY_INSUFFICIENT:
            baseline = entry["record"]
            baseline_index = index
            break

    for entry in entries:
        record = entry["record"]
        status, reason = _compare_records(record, baseline)
        record["comparabilityStatus"] = status
        record["comparabilityReason"] = reason
        record["comparabilitySource"] = "builtin"

    # Optional external module (another P3 component) may refine assessments.
    module, module_name = _load_comparability_module()
    comparability_engine = {
        "module": module_name,
        "mode": "builtin_fallback" if module is None else "external_module",
        "note": (
            "未检测到可用的 comparability 模块，已使用内置严格可比性回退（%FS/%Reading/Pa 等不可直接换算）。"
            if module is None else
            f"已安全加载 {module_name}，并在其返回有效状态时采用；否则回退到内置规则。"
        ),
    }

    # Every distinct pair is checked for the ranking gate.  Row-level status
    # compares a record against the baseline so one incompatible metric does
    # not mislabel otherwise compatible records.
    pair_gate: list[dict] = []
    if len(entries) >= 2:
        for i in range(len(entries)):
            for j in range(i + 1, len(entries)):
                record_i = entries[i]["record"]
                record_j = entries[j]["record"]
                parsed = None
                if module is not None:
                    parsed = _external_assess_pair(module, record_i, record_j)
                    source_name = f"module:{module_name}"
                if parsed:
                    pair_gate.append({
                        "i": i, "j": j, "status": parsed["status"],
                        "reason": parsed.get("reason") or "", "source": source_name,
                    })
                    if module is not None and baseline_index is not None:
                        if j == baseline_index and i != baseline_index:
                            _apply_assessment_result(record_i, parsed, source_name)
                        elif i == baseline_index and j != baseline_index:
                            _apply_assessment_result(record_j, parsed, source_name)
                else:
                    if module is not None and baseline_index is not None:
                        # Module result was unusable: fall back to built-in
                        # pairwise assessment without mutating stored values.
                        copy_i = dict(record_i)
                        copy_j = dict(record_j)
                        builtin_status, builtin_reason = _compare_records(copy_i, copy_j)
                        pair_gate.append({
                            "i": i, "j": j, "status": builtin_status,
                            "reason": builtin_reason, "source": "builtin_fallback",
                        })
                    elif module is None:
                        copy_i = dict(record_i)
                        copy_j = dict(record_j)
                        builtin_status, builtin_reason = _compare_records(copy_i, copy_j)
                        pair_gate.append({
                            "i": i, "j": j, "status": builtin_status,
                            "reason": builtin_reason, "source": "builtin",
                        })
    pairwise_ok = all(pair["status"] == COMPARABILITY_COMPARABLE for pair in pair_gate)

    if comparability_fn is not None and callable(comparability_fn):
        for entry in entries:
            parsed = _parse_comparability_return(_call_with_context(
                comparability_fn, entry["record"], baseline,
            ))
            if parsed:
                _apply_assessment_result(entry["record"], parsed, "comparability_fn")

    rows: list[dict] = []
    for entry in entries:
        row = entry["row"]
        record = entry["record"]
        # Update cells with normalized and comparability information.
        final_status = record.get("comparabilityStatus")
        if final_status in (COMPARABILITY_NOT, COMPARABILITY_INSUFFICIENT):
            record["normalizedDisplay"] = NOT_APPLICABLE
            record["normalizedValue"] = None
            record["normalizedUnit"] = ""
        normalized_display = record.get("normalizedDisplay") or NOT_APPLICABLE
        normalized_cell = {
            "value": normalized_display, "display": normalized_display,
            "status": STATUS_REPORTED if record.get("normalizedValue") is not None else STATUS_NOT_APPLICABLE,
            "rawValue": record.get("normalizedValue"),
            "unit": record.get("normalizedUnit") or "",
            "normalizedValue": record.get("normalizedValue"),
            "normalizedUnit": record.get("normalizedUnit") or "",
            "evidence": (record.get("rawCell") or {}).get("evidence") or [],
            "source": (record.get("rawCell") or {}).get("source") or "",
        }
        comparability_text = (
            f"{record['comparabilityStatus']}：{record['comparabilityReason']}"
            if record.get("comparabilityReason") else record.get("comparabilityStatus", "")
        )
        comparability_cell = {
            "value": comparability_text, "display": comparability_text,
            "status": STATUS_REPORTED,
            "comparabilityStatus": record.get("comparabilityStatus"),
            "reason": record.get("comparabilityReason") or "",
            "evidence": [],
            "source": "规则判定（基于评价指标、单位/满量程与实验条件）",
        }
        row["cells"]["normalizedResult"] = normalized_cell
        row["fieldStatus"]["normalizedResult"] = normalized_cell["status"]
        row["cells"]["comparability"] = comparability_cell
        row["fieldStatus"]["comparability"] = STATUS_REPORTED
        row["normalizedResult"] = normalized_display
        row["normalized_result"] = normalized_display
        row["统一单位结果"] = normalized_display
        row["normalizedValue"] = record.get("normalizedValue")
        row["normalizedUnit"] = record.get("normalizedUnit") or ""
        row["comparabilityStatus"] = record.get("comparabilityStatus")
        row["comparabilityReason"] = record.get("comparabilityReason") or ""
        row["comparability"] = comparability_text
        row["comparability_summary"] = comparability_text
        row["comparability_status"] = record.get("comparabilityStatus")
        row["comparability_reason"] = record.get("comparabilityReason") or ""
        row["可比性状态及理由"] = comparability_text
        row["可比性状态"] = record.get("comparabilityStatus")
        row["理由"] = record.get("comparabilityReason") or ""
        row["comparabilitySource"] = record.get("comparabilitySource") or "builtin"
        row["comparabilityInfo"] = {
            "status": record.get("comparabilityStatus"),
            "reason": record.get("comparabilityReason") or "",
            "display": comparability_text,
        }
        row["normalized"] = {
            "value": record.get("normalizedValue"),
            "unit": record.get("normalizedUnit"),
            "display": normalized_display,
            "status": normalized_cell["status"],
        }
        row["metricFamily"] = record.get("metricFamily") or ""
        # Preserve raw parsing details under a non-conflicting key.
        row["parsedResult"] = {
            "metric": record.get("metric"),
            "metricFamily": record.get("metricFamily"),
            "value": record.get("rawValue"),
            "unit": (record.get("unit") or {}).get("unit") if record.get("unit") else None,
            "basis": (record.get("unit") or {}).get("basis") if record.get("unit") else None,
            "fullScalePa": record.get("fullScalePa"),
        }
        row["source"] = row.get("source") or "未提供原文出处"
        row["原文出处"] = row["source"]
        rows.append(row)

    status_counts = {status: 0 for status in VALID_COMPARABILITY}
    for row in rows:
        status = row.get("comparabilityStatus")
        if status in status_counts:
            status_counts[status] += 1
    non_comparable = [
        row for row in rows if row.get("comparabilityStatus") != COMPARABILITY_COMPARABLE
    ]
    ranking_allowed = bool(rows) and not non_comparable and pairwise_ok
    if not rows:
        ranking_warning = "未提供可比较的性能记录，无法进行性能排名。"
    elif non_comparable or not pairwise_ok:
        parts = []
        for status in (COMPARABILITY_NOT, COMPARABILITY_INSUFFICIENT, COMPARABILITY_PARTIAL):
            count = status_counts.get(status, 0)
            if count:
                parts.append(f"{status} {count} 条")
        if not parts:
            bad_pairs = [pair for pair in pair_gate if pair["status"] != COMPARABILITY_COMPARABLE]
            if bad_pairs:
                parts.append(f"成对不可比 {len(bad_pairs)} 对")
        ranking_allowed = False
        ranking_warning = (
            "存在不可比或信息不足的性能记录（" + "、".join(parts) +
            "），已禁止对性能结果进行直接优劣排名；请先统一评价指标、单位/满量程基准与实验条件，并核对原文后再比较。"
        )
    else:
        ranking_warning = None

    matrix = {
        "name": "performance",
        "title": MATRIX_TITLES["performance"],
        "columns": [label for _, label in columns],
        "columnKeys": [key for key, _ in columns],
        "columnDefs": [{"key": key, "label": label} for key, label in columns],
        "rows": rows,
        "rowCount": len(rows),
        "rankingAllowed": ranking_allowed,
        "rankingWarning": ranking_warning,
        "comparabilityCounts": status_counts,
        "comparabilityEngine": comparability_engine,
        "pairwiseComparable": pairwise_ok,
        "pairwiseCount": len(pair_gate),
    }
    return matrix


# ---------------------------------------------------------------------------
# Truthy / tri-state helpers
# ---------------------------------------------------------------------------

def _tristate(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    text = _to_display(value).strip()
    if not text or text in (MISSING, NOT_APPLICABLE, UNCERTAIN, "待验证", "未知", "unknown", "n/a"):
        return None
    low = text.lower()
    negative_patterns = (
        "不支持", "不提供", "不包含", "不具备", "无法", "未实现", "未进行", "未部署",
        "未报告", "未做", "未验证", "无在线", "否", "没有", "不能", "仅离线", "离线",
        "not ", "no ", "no", "false", "unsupported", "without", "offline", "none",
        "not applicable", "n/a", "simulation", "simulated", "仿真", "未", "不",
    )
    positive_patterns = (
        "支持", "是", "有", "具备", "实现", "完成", "已部署", "实际部署", "在线",
        "yes", "true", "supported", "available", "implemented", "deployed", "online",
        "台架", "实测", "真实", "bench", "real", "field",
    )
    # Check negatives first: "不支持在线更新" must be False, not True.
    if any(pat in low for pat in negative_patterns if len(pat) > 0):
        # Avoid treating "在线" in "在线更新：否" as positive: negative checked first.
        if any(pat in low for pat in ("不支持", "仅离线", "离线", "未实现", "未部署",
                                      "未报告", "否", "没有", "不能", "无法", "无",
                                      "not ", "false", "unsupported", "without", "offline",
                                      "n/a", "not applicable")):
            return False
        if any(pat in low for pat in ("未", "不")):
            return False
    if any(pat in low for pat in positive_patterns):
        return True
    return None


def _collect_author_limitations(doc: dict) -> list[dict]:
    """Extract author-stated limitations with evidence from a normalized doc."""
    results: list[dict] = []
    seen: set[str] = set()
    raw_entries = doc.get("authorLimitationsRaw") or []

    def add(text: str, evidence: list[dict], *, page: Any = None, quote: str = "",
            section: str = "", source: str = "") -> None:
        clean = re.sub(r"\s+", " ", _to_display(text)).strip()
        if not clean:
            return
        key = _norm_token(clean)
        if key in seen:
            return
        seen.add(key)
        ev = list(evidence or [])
        if not ev and (quote or page or source or section):
            ev = [{
                "documentId": doc.get("documentId") or "",
                "reportId": doc.get("reportId") or "",
                "title": doc.get("title") or "",
                "year": doc.get("year"),
                "field": "authorLimitations",
                "fieldName": "authorLimitations",
                "pageNumber": _coerce_page(page),
                "section": section,
                "quote": quote or clean,
                "source": source,
                "sourceLabel": source or _citation_label({
                    "reportId": doc.get("reportId") or "",
                    "pageNumber": _coerce_page(page),
                }),
            }]
        if not ev:
            # Bind to document identity even when no page/quote is supplied.
            ev = [{
                "documentId": doc.get("documentId") or "",
                "reportId": doc.get("reportId") or "",
                "title": doc.get("title") or "",
                "year": doc.get("year"),
                "field": "authorLimitations",
                "fieldName": "authorLimitations",
                "pageNumber": None,
                "section": section,
                "quote": quote or clean,
                "source": source,
                "sourceLabel": f"{doc.get('reportId') or '未关联报告'}（页码未报告）",
            }]
        results.append({
            "documentId": doc.get("documentId") or "",
            "reportId": doc.get("reportId") or "",
            "title": doc.get("title") or "",
            "paper": _paper_label(doc),
            "limitation": clean,
            "text": clean,
            "evidence": _dedupe_evidence(ev),
            "source": _format_evidence_source(_dedupe_evidence(ev)),
            "sourceType": "author_statement",
            "layer": "A_author_limitations",
        })

    for item in raw_entries:
        if isinstance(item, dict):
            if "canonical" in item and "evidence" in item and "status" in item:
                # A normalized field record.
                if item.get("status") in (STATUS_NOT_REPORTED, STATUS_NOT_APPLICABLE):
                    continue
                value = item.get("value")
                if isinstance(value, list):
                    for part in value:
                        add(_to_display(part), item.get("evidence") or [])
                else:
                    add(_to_display(value), item.get("evidence") or [],
                        page=item.get("pageNumber"), quote=item.get("quote") or "",
                        section=item.get("section") or "", source=item.get("source") or "")
            else:
                text = _pick_value(item, (
                    "text", "limitation", "statement", "content", "description",
                    "value", "quote", "局限", "内容",
                ))
                quote = _pick_value(item, ("quote", "evidenceQuote", "原文引句"))
                page = _pick_value(item, ("pageNumber", "page", "page_number", "页码"))
                section = _pick_value(item, ("section", "章节"))
                source = _pick_value(item, ("source", "location", "出处"))
                evidence_raw = _pick_value(item, ("evidence", "evidences", "citations"))
                evidence = _normalize_evidence_list(
                    evidence_raw, doc, field_name="authorLimitations",
                    canonical="authorLimitations", fallback_quote=_to_display(quote),
                    fallback_page=page, fallback_section=_to_display(section),
                    fallback_source=_to_display(source),
                )
                add(_to_display(text), evidence, page=page, quote=_to_display(quote),
                    section=_to_display(section), source=_to_display(source))
        elif isinstance(item, list):
            for part in item:
                add(_to_display(part), [])
        else:
            add(_to_display(item), [])

    # Also collect fields explicitly named author_limitations.
    for field in doc.get("fields") or []:
        if field.get("canonical") != "authorLimitations":
            continue
        if field.get("status") in (STATUS_NOT_REPORTED, STATUS_NOT_APPLICABLE):
            continue
        value = field.get("value")
        values = value if isinstance(value, list) else [value]
        for part in values:
            add(_to_display(part), field.get("evidence") or [],
                page=field.get("pageNumber"), quote=field.get("quote") or "",
                section=field.get("section") or "", source=field.get("source") or "")
    return results


# ---------------------------------------------------------------------------
# Distributions
# ---------------------------------------------------------------------------

def _split_values(text: str) -> list[str]:
    if not text:
        return []
    parts = re.split(r"[；;]+", text)
    return [part.strip() for part in parts if part.strip()]


def _distribution_from_values(values: list[str], *, title: str, missing: int = 0) -> dict:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    ordered = dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
    return {
        "title": title,
        "counts": ordered,
        "total": len(values),
        "missing": missing,
        "unit": "篇",
    }


def _default_completeness_fields() -> list[tuple[str, str]]:
    keys = (
        "researchQuestion", "sensorType", "pressureMode", "algorithm", "coreMethod",
        "inputFeatures", "onlineUpdate", "validation", "sensorRange", "temperatureRange",
        "metric", "rawResult", "conditions", "deploymentPlatform", "mcu",
        "parameterCount", "flash", "ram", "inferenceSpeed", "power",
        "actuallyDeployed", "evidenceRole", "realBenchExperiment",
        "independentTestSet", "crossDeviceValidation", "crossTimeValidation",
        "longTermDrift", "referenceSamplingOverhead",
    )
    return [(key, FIELD_LABELS[key]) for key in keys]


def _resolve_completeness_fields(field_names, docs: list[dict] | None = None) -> list[tuple[str, str]]:
    if field_names:
        if isinstance(field_names, str):
            field_names = [field_names]
        result: list[tuple[str, str]] = []
        seen: set[str] = set()
        for name in field_names:
            if not isinstance(name, str) or not name.strip():
                continue
            raw = name.strip()
            canonical = canonical_field_key(raw)
            key = canonical or raw
            if key in seen:
                continue
            seen.add(key)
            label = FIELD_LABELS.get(canonical, raw) if canonical else raw
            result.append((key, label))
        if result:
            return result
    # Default: only include fields that actually occur in the supplied papers,
    # keeping the stable canonical ordering first and custom field names after.
    present: dict[str, str] = {}
    for doc in docs or []:
        for field in iter_field_records(doc):
            key = field.get("canonical") or field.get("rawName") or ""
            if not key:
                continue
            label = field.get("label") or FIELD_LABELS.get(key) or field.get("rawName") or key
            present.setdefault(key, label)
    if not present:
        return _default_completeness_fields()
    result = []
    seen: set[str] = set()
    for key, label in _default_completeness_fields():
        if key in present:
            result.append((key, label))
            seen.add(key)
    for key, label in present.items():
        if key not in seen:
            result.append((key, label))
            seen.add(key)
    return result


def _build_distributions(docs: list[dict], matrices: dict, field_names=None) -> dict:
    methods_rows = (matrices.get("methods") or {}).get("rows") or []
    year_counts: dict[str, int] = {}
    year_missing = 0
    for row in methods_rows:
        year = row.get("year")
        if _is_empty_value(year) or year in (MISSING, NOT_APPLICABLE):
            year_missing += 1
            continue
        key = _to_display(year)
        year_counts[key] = year_counts.get(key, 0) + 1
    year_counts = dict(sorted(year_counts.items(), key=lambda item: item[0]))
    year_dist = {
        "title": "年份分布",
        "counts": year_counts,
        "total": sum(year_counts.values()),
        "missing": year_missing,
        "unit": "篇",
    }

    method_values: list[str] = []
    method_missing = 0
    for row in methods_rows:
        raw = row.get("algorithm")
        if raw in (None, "", MISSING, NOT_APPLICABLE):
            raw = row.get("coreMethod")
        if raw in (None, "", MISSING, NOT_APPLICABLE):
            method_missing += 1
            continue
        values = _split_values(_to_display(raw))
        if not values:
            method_missing += 1
        for value in values:
            method_values.append(value)
    method_dist = _distribution_from_values(
        method_values, title="研究方法分布", missing=method_missing)

    sensor_values: list[str] = []
    sensor_missing = 0
    for row in methods_rows:
        raw = row.get("sensorType")
        if raw in (None, "", MISSING, NOT_APPLICABLE):
            sensor_missing += 1
            continue
        values = _split_values(_to_display(raw))
        if not values:
            sensor_missing += 1
        sensor_values.extend(values)
    sensor_dist = _distribution_from_values(
        sensor_values, title="传感器类型分布", missing=sensor_missing)

    validation_values: list[str] = []
    validation_missing = 0
    for row in methods_rows:
        raw = row.get("validation")
        if raw in (None, "", MISSING, NOT_APPLICABLE):
            validation_missing += 1
            continue
        values = _split_values(_to_display(raw))
        if not values:
            validation_missing += 1
        validation_values.extend(values)
    validation_dist = _distribution_from_values(
        validation_values, title="实验验证方式分布", missing=validation_missing)

    # Field completeness heatmap: documents (rows) x fields (columns).
    completeness_fields = _resolve_completeness_fields(field_names, docs)
    doc_cells: list[dict] = []
    heatmap: list[list[int]] = []
    statuses_matrix: list[dict] = []
    field_reported_counts = {key: 0 for key, _ in completeness_fields}
    for doc in docs:
        indexes = _all_indexes_for_doc(doc)
        cells_map: dict[str, int] = {}
        statuses: dict[str, str] = {}
        row_values: list[int] = []
        reported_count = 0
        for key, _label in completeness_fields:
            target = key
            cell = _aggregate_cell(indexes, target)
            status = cell.get("status") or STATUS_NOT_REPORTED
            present = 1 if status == STATUS_REPORTED and cell.get("value") not in (
                None, "", MISSING, NOT_APPLICABLE, UNCERTAIN) else 0
            cells_map[key] = present
            statuses[key] = status
            row_values.append(present)
            if present:
                reported_count += 1
                field_reported_counts[key] += 1
        total = len(completeness_fields)
        rate = (reported_count / total) if total else 0.0
        doc_cells.append({
            "documentId": doc.get("documentId") or "",
            "reportId": doc.get("reportId") or "",
            "title": doc.get("title") or "",
            "year": doc.get("year"),
            "cells": cells_map,
            "statuses": statuses,
            "reported": reported_count,
            "total": total,
            "rate": rate,
            "completeness": rate,
        })
        heatmap.append(row_values)
        statuses_matrix.append(statuses)
    field_rates = {
        key: (field_reported_counts[key] / len(docs) if docs else 0.0)
        for key, _label in completeness_fields
    }
    completeness = {
        "title": "字段完整率 heatmap",
        "fields": [{"key": key, "label": label} for key, label in completeness_fields],
        "fieldKeys": [key for key, _ in completeness_fields],
        "fieldLabels": [label for _, label in completeness_fields],
        "documents": doc_cells,
        "heatmap": heatmap,
        "statuses": statuses_matrix,
        "rates": field_rates,
        "docCount": len(docs),
        "fieldCount": len(completeness_fields),
    }

    distributions = {
        "year": year_dist,
        "years": year_dist,
        "researchMethod": method_dist,
        "method": method_dist,
        "methods": method_dist,
        "sensorType": sensor_dist,
        "sensorTypes": sensor_dist,
        "validation": validation_dist,
        "validationMethods": validation_dist,
        "fieldCompleteness": completeness,
        "fieldCompletenessHeatmap": completeness,
    }
    return distributions


# ---------------------------------------------------------------------------
# Domain answers
# ---------------------------------------------------------------------------

def _doc_answer_entry(question_key: str, label: str, question: str, answer: str,
                      status: str, evidence: list[dict], documents: list[dict],
                      **extra) -> dict:
    unique_evidence = _dedupe_evidence(evidence)
    entry = {
        "key": question_key,
        "label": label,
        "question": question,
        "answer": answer,
        "status": status,
        "found": bool(documents or unique_evidence),
        "evidence": unique_evidence,
        "documents": documents,
    }
    entry.update(extra)
    return entry


def _evidence_from_cell(doc: dict, cell: dict, field_key: str) -> list[dict]:
    evidence = list(cell.get("evidence") or [])
    if evidence:
        return evidence
    value = cell.get("value")
    if value in (None, "", MISSING, NOT_APPLICABLE, UNCERTAIN):
        return []
    return [{
        "documentId": doc.get("documentId") or "",
        "reportId": doc.get("reportId") or "",
        "title": doc.get("title") or "",
        "year": doc.get("year"),
        "field": field_key,
        "fieldName": FIELD_LABELS.get(field_key, field_key),
        "pageNumber": None,
        "section": "",
        "quote": _to_display(value),
        "source": "",
        "sourceLabel": f"{doc.get('reportId') or '未关联报告'}（页码未报告）",
    }]


def _doc_text_corpus(doc: dict) -> str:
    parts: list[str] = []
    for field in iter_field_records(doc):
        if field.get("status") in (STATUS_NOT_REPORTED, STATUS_NOT_APPLICABLE):
            continue
        parts.append(_to_display(field.get("value")))
        parts.append(_to_display(field.get("rawValue")))
        parts.append(_to_display(field.get("quote")))
        for ev in field.get("evidence") or []:
            parts.append(_to_display(ev.get("quote")))
    return " \n ".join(part for part in parts if part)


def _build_domain_answers(docs: list[dict]) -> dict:
    answers: dict[str, dict] = {}
    doc_contexts = []
    for doc in docs:
        indexes = _all_indexes_for_doc(doc)
        ev_cells = _evidence_cells_for_doc(doc, indexes)
        doc_contexts.append({
            "doc": doc,
            "indexes": indexes,
            "label": _paper_label(doc),
            "online": _aggregate_cell(indexes, "onlineUpdate"),
            "deployed": _aggregate_cell(indexes, "actuallyDeployed"),
            "real_bench": ev_cells["realBenchExperiment"],
            "sensor_type": _aggregate_cell(indexes, "sensorType"),
            "algorithm": _aggregate_cell(indexes, "algorithm"),
            "core_method": _aggregate_cell(indexes, "coreMethod"),
            "validation": _aggregate_cell(indexes, "validation"),
            "conditions": _aggregate_cell(indexes, "conditions"),
            "cross_device": ev_cells["crossDeviceValidation"],
            "cross_time": ev_cells["crossTimeValidation"],
            "long_term": ev_cells["longTermDrift"],
            "reference_sampling": ev_cells["referenceSamplingOverhead"],
            "mcu": _aggregate_cell(indexes, "mcu"),
            "platform": _aggregate_cell(indexes, "deploymentPlatform"),
            "params": _aggregate_cell(indexes, "parameterCount"),
            "flash": _aggregate_cell(indexes, "flash"),
            "ram": _aggregate_cell(indexes, "ram"),
            "speed": _aggregate_cell(indexes, "inferenceSpeed"),
            "power": _aggregate_cell(indexes, "power"),
            "independent": ev_cells["independentTestSet"],
            "role": ev_cells["evidenceRole"],
            "corpus": _doc_text_corpus(doc),
        })

    # 1. Existing compensation methods
    method_evidence: list[dict] = []
    method_docs: list[dict] = []
    method_lines: list[str] = []
    for ctx in doc_contexts:
        algorithm = ctx["algorithm"]
        core = ctx["core_method"]
        has_algorithm = algorithm["status"] == STATUS_REPORTED and algorithm["value"] not in (MISSING, NOT_APPLICABLE)
        has_core = core["status"] == STATUS_REPORTED and core["value"] not in (MISSING, NOT_APPLICABLE)
        if not has_algorithm and not has_core:
            continue
        parts = []
        if has_algorithm:
            parts.append(f"算法：{algorithm['value']}")
            method_evidence.extend(_evidence_from_cell(ctx["doc"], algorithm, "algorithm"))
        if has_core:
            parts.append(f"核心方法：{core['value']}")
            method_evidence.extend(_evidence_from_cell(ctx["doc"], core, "coreMethod"))
        method_docs.append({
            "documentId": ctx["doc"].get("documentId") or "",
            "reportId": ctx["doc"].get("reportId") or "",
            "title": ctx["doc"].get("title") or "",
            "algorithm": algorithm["value"] if has_algorithm else MISSING,
            "coreMethod": core["value"] if has_core else MISSING,
        })
        method_lines.append(f"{ctx['label']}（{'；'.join(parts)}）")
    if method_docs:
        answers["existingCompensationMethods"] = _doc_answer_entry(
            "existingCompensationMethods", "现有补偿方法",
            "所选论文采用了哪些传感器补偿/标定方法？",
            "基于所选论文的结构化提取记录，共 " + str(len(method_docs)) + " 篇报告了补偿方法或算法：" +
            "；".join(method_lines) + "。以上仅整理原文报告的方法名称，不代表全部现有方法。",
            "supported", method_evidence, method_docs,
        )
    else:
        answers["existingCompensationMethods"] = _doc_answer_entry(
            "existingCompensationMethods", "现有补偿方法",
            "所选论文采用了哪些传感器补偿/标定方法？",
            "当前所选论文的提取记录中未报告可识别的补偿方法或算法名称。",
            "not_reported_in_selection", [], [],
        )

    # 2. Truly deployed online update
    online_deploy_evidence: list[dict] = []
    online_deploy_docs: list[dict] = []
    online_only_docs: list[dict] = []
    online_related: list[dict] = []
    for ctx in doc_contexts:
        online_state = _tristate(ctx["online"]["value"]) if ctx["online"]["status"] == STATUS_REPORTED else None
        deployed_state = _tristate(ctx["deployed"]["value"]) if ctx["deployed"]["status"] == STATUS_REPORTED else None
        if online_state is True and deployed_state is True:
            ev = _evidence_from_cell(ctx["doc"], ctx["online"], "onlineUpdate") + \
                 _evidence_from_cell(ctx["doc"], ctx["deployed"], "actuallyDeployed")
            online_deploy_evidence.extend(ev)
            online_deploy_docs.append({
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "onlineUpdate": ctx["online"]["value"],
                "actuallyDeployed": ctx["deployed"]["value"],
            })
        elif online_state is True:
            doc_item = {
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "onlineUpdate": ctx["online"]["value"],
                "actuallyDeployed": ctx["deployed"]["value"] if ctx["deployed"]["status"] == STATUS_REPORTED else MISSING,
            }
            online_only_docs.append(doc_item)
            online_related.extend(_evidence_from_cell(ctx["doc"], ctx["online"], "onlineUpdate"))
    if online_deploy_docs:
        answer_text = (
            "所选论文中同时明确报告“实际部署”和“部署后在线更新/在线校准”的有 " +
            str(len(online_deploy_docs)) + " 篇：" +
            "；".join(f"{d['title'] or d['reportId']}（在线更新：{d['onlineUpdate']}；实际部署：{d['actuallyDeployed']}）"
                     for d in online_deploy_docs) + "。"
        )
        if online_only_docs:
            answer_text += (
                "另有 " + str(len(online_only_docs)) +
                " 篇报告了在线更新能力但未明确确认实际部署，不能等同于“真正部署后在线更新”。"
            )
        answers["onlineUpdateAfterDeployment"] = _doc_answer_entry(
            "onlineUpdateAfterDeployment", "真正部署后在线更新",
            "哪些论文真正在部署后实现在线更新/在线校准？",
            answer_text, "supported", online_deploy_evidence, online_deploy_docs,
            relatedDocuments=online_only_docs, relatedEvidence=_dedupe_evidence(online_related),
        )
    else:
        related_note = (
            f"另有 {len(online_only_docs)} 篇报告在线更新/在线校准能力，但未同时确认实际部署。" if online_only_docs else ""
        )
        answers["onlineUpdateAfterDeployment"] = _doc_answer_entry(
            "onlineUpdateAfterDeployment", "真正部署后在线更新",
            "哪些论文真正在部署后实现在线更新/在线校准？",
            "当前所选论文中未发现同时明确报告“实际部署”与“部署后在线更新”的记录。" + related_note,
            "not_reported_in_selection", [], [],
            relatedDocuments=online_only_docs, relatedEvidence=_dedupe_evidence(online_related),
        )

    # 3. Offline-only optimization
    offline_evidence: list[dict] = []
    offline_docs: list[dict] = []
    offline_lines: list[str] = []
    offline_patterns = re.compile(
        r"离线|静态标定|静态校准|offline|static\s+calibration|仅仿真|仿真数据|有限元仿真|simulation", re.I)
    online_patterns = re.compile(r"在线|online|部署后|after\s+deployment|post-deployment", re.I)
    for ctx in doc_contexts:
        online_state = _tristate(ctx["online"]["value"]) if ctx["online"]["status"] == STATUS_REPORTED else None
        if online_state is True:
            continue
        if online_state is False:
            ev = _evidence_from_cell(ctx["doc"], ctx["online"], "onlineUpdate")
            offline_evidence.extend(ev)
            offline_docs.append({
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "basis": "在线更新能力字段明确为否/不支持",
                "onlineUpdate": ctx["online"]["value"],
            })
            offline_lines.append(f"{ctx['label']}（{ctx['online']['value']}）")
            continue
        # Only infer offline-only when there is affirmative offline evidence and
        # no positive online statement in the same record.
        corpus = ctx["corpus"]
        if offline_patterns.search(corpus) and not online_patterns.search(corpus):
            matched_quote = ""
            matched_page = None
            for field in iter_field_records(ctx["doc"]):
                text = " ".join([
                    _to_display(field.get("value")), _to_display(field.get("quote")),
                    " ".join(_to_display(ev.get("quote")) for ev in field.get("evidence") or []),
                ])
                if offline_patterns.search(text) and field.get("status") == STATUS_REPORTED:
                    matched_quote = text.strip()
                    matched_page = field.get("pageNumber")
                    break
            doc_item = {
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "basis": "原文文本证据提示离线/仿真流程（未报告在线更新）",
                "onlineUpdate": MISSING,
                "inferredFromText": True,
            }
            offline_docs.append(doc_item)
            offline_lines.append(f"{ctx['label']}（原文提示离线/静态/仿真流程）")
            offline_evidence.append({
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "year": ctx["doc"].get("year"),
                "field": "onlineUpdate",
                "fieldName": "在线更新能力",
                "pageNumber": matched_page,
                "section": "",
                "quote": matched_quote,
                "source": "",
                "sourceLabel": f"{ctx['doc'].get('reportId') or '未关联报告'}（文本证据）",
            })
    if offline_docs:
        answers["offlineOptimizationOnly"] = _doc_answer_entry(
            "offlineOptimizationOnly", "仅离线优化",
            "哪些论文仅做离线优化/静态标定而未支持部署后在线更新？",
            "基于所选论文证据，可识别为仅离线优化/静态标定的记录有 " + str(len(offline_docs)) + " 篇：" +
            "；".join(offline_lines) + "。其中基于原文文本推断的条目已标注，需人工复核。",
            "supported", offline_evidence, offline_docs,
        )
    else:
        answers["offlineOptimizationOnly"] = _doc_answer_entry(
            "offlineOptimizationOnly", "仅离线优化",
            "哪些论文仅做离线优化/静态标定而未支持部署后在线更新？",
            "当前所选论文中未发现明确报告仅离线优化/静态标定且不支持在线更新的记录。",
            "not_reported_in_selection", [], [],
        )

    # 4. Real differential pressure sensors
    real_sensor_docs: list[dict] = []
    sim_sensor_docs: list[dict] = []
    sensor_evidence: list[dict] = []
    diff_pattern = re.compile(r"差压|压差|differential\s*pressure", re.I)
    sim_pattern = re.compile(r"仿真|simulation|数值模拟|有限元|finite\s*element", re.I)
    real_pattern = re.compile(r"真实|实测|台架|实验|bench|real\s+sensor|physical", re.I)
    for ctx in doc_contexts:
        sensor_text = " ".join([
            _to_display(ctx["sensor_type"].get("value")),
            _to_display(ctx["sensor_type"].get("quote")),
            ctx["doc"].get("title") or "",
        ])
        if not diff_pattern.search(sensor_text):
            continue
        real_state = _tristate(ctx["real_bench"]["value"]) if ctx["real_bench"]["status"] == STATUS_REPORTED else None
        corpus = " ".join([
            _to_display(ctx["core_method"].get("value")),
            _to_display(ctx["validation"].get("value")),
            _to_display(ctx["conditions"].get("value")),
            ctx["corpus"],
        ])
        is_sim_only = real_state is False or (
            real_state is None and sim_pattern.search(corpus)
            and not real_pattern.search(sensor_text + " " + _to_display(ctx["conditions"].get("value")))
        )
        if real_state is True or (real_state is None and real_pattern.search(sensor_text + " " + corpus)
                                  and not is_sim_only):
            is_sim_only = False
        item = {
            "documentId": ctx["doc"].get("documentId") or "",
            "reportId": ctx["doc"].get("reportId") or "",
            "title": ctx["doc"].get("title") or "",
            "sensorType": ctx["sensor_type"]["value"],
            "realBenchExperiment": ctx["real_bench"]["value"] if ctx["real_bench"]["status"] == STATUS_REPORTED else MISSING,
        }
        ev = _evidence_from_cell(ctx["doc"], ctx["sensor_type"], "sensorType")
        if real_state is True:
            ev += _evidence_from_cell(ctx["doc"], ctx["real_bench"], "realBenchExperiment")
        sensor_evidence.extend(ev)
        if is_sim_only:
            sim_sensor_docs.append(item)
        else:
            real_sensor_docs.append(item)
    if real_sensor_docs:
        text = (
            "所选论文中明确涉及差压/压差传感器且具备真实台架/实物实验证据的有 " +
            str(len(real_sensor_docs)) + " 篇：" +
            "；".join(f"{d['title'] or d['reportId']}（{d['sensorType']}；真实台架：{d['realBenchExperiment']}）"
                     for d in real_sensor_docs) + "。"
        )
        if sim_sensor_docs:
            text += "另有 " + str(len(sim_sensor_docs)) + " 篇涉及差压/压差但仅有仿真或非真实台架报告。"
        answers["realDifferentialPressureSensor"] = _doc_answer_entry(
            "realDifferentialPressureSensor", "真实差压传感器",
            "哪些论文使用真实差压传感器（而非仅仿真）开展研究？",
            text, "supported", sensor_evidence, real_sensor_docs,
            simulationOnlyDocuments=sim_sensor_docs,
        )
    elif sim_sensor_docs:
        answers["realDifferentialPressureSensor"] = _doc_answer_entry(
            "realDifferentialPressureSensor", "真实差压传感器",
            "哪些论文使用真实差压传感器（而非仅仿真）开展研究？",
            "当前所选论文中涉及差压/压差传感器的记录均为仿真或未明确真实台架实验，未有记录确认使用真实差压传感器。",
            "partial", sensor_evidence, [], simulationOnlyDocuments=sim_sensor_docs,
        )
    else:
        answers["realDifferentialPressureSensor"] = _doc_answer_entry(
            "realDifferentialPressureSensor", "真实差压传感器",
            "哪些论文使用真实差压传感器（而非仅仿真）开展研究？",
            "当前所选论文的提取记录中未发现明确标记为差压/压差传感器的记录。",
            "not_reported_in_selection", [], [],
        )

    # 5. Cross-device generalization
    cross_yes: list[dict] = []
    cross_no: list[dict] = []
    cross_unknown: list[dict] = []
    cross_evidence: list[dict] = []
    for ctx in doc_contexts:
        cell = ctx["cross_device"]
        state = _tristate(cell["value"]) if cell["status"] == STATUS_REPORTED else None
        item = {
            "documentId": ctx["doc"].get("documentId") or "",
            "reportId": ctx["doc"].get("reportId") or "",
            "title": ctx["doc"].get("title") or "",
            "crossDeviceValidation": cell["value"] if cell["status"] == STATUS_REPORTED else MISSING,
        }
        if state is True:
            cross_yes.append(item)
            cross_evidence.extend(_evidence_from_cell(ctx["doc"], cell, "crossDeviceValidation"))
        elif state is False:
            cross_no.append(item)
        else:
            cross_unknown.append(item)
    total = len(docs)
    if cross_yes:
        text = (
            f"所选 {total} 篇论文中，明确报告跨器件验证的有 {len(cross_yes)} 篇" +
            (f"（{', '.join(d['title'] or d['reportId'] for d in cross_yes)}）" if cross_yes else "") +
            f"；明确报告未做/不支持的有 {len(cross_no)} 篇；未报告或无法判定的有 {len(cross_unknown)} 篇。" +
            "该统计仅针对当前所选论文。"
        )
        answers["crossDeviceGeneralization"] = _doc_answer_entry(
            "crossDeviceGeneralization", "跨器件泛化",
            "所选论文中是否有跨器件泛化验证？",
            text, "supported", cross_evidence, cross_yes,
            counts={"yes": len(cross_yes), "no": len(cross_no), "unknown": len(cross_unknown), "total": total},
            noDocuments=cross_no, unknownDocuments=cross_unknown,
        )
    else:
        answers["crossDeviceGeneralization"] = _doc_answer_entry(
            "crossDeviceGeneralization", "跨器件泛化",
            "所选论文中是否有跨器件泛化验证？",
            f"所选 {total} 篇论文中未发现明确报告跨器件验证的记录（明确未做 {len(cross_no)} 篇，未报告/无法判定 {len(cross_unknown)} 篇）。该统计仅针对当前所选论文，不代表整个研究领域不存在。",
            "not_reported_in_selection" if total else "not_reported_in_selection",
            [], [],
            counts={"yes": 0, "no": len(cross_no), "unknown": len(cross_unknown), "total": total},
            noDocuments=cross_no, unknownDocuments=cross_unknown,
        )

    # 6. MCU applicability
    mcu_docs: list[dict] = []
    mcu_evidence: list[dict] = []
    mcu_lines: list[str] = []
    eng_keys = (
        ("mcu", "MCU"), ("platform", "部署平台"), ("params", "参数量"),
        ("flash", "Flash"), ("ram", "RAM"), ("speed", "推理速度"),
        ("power", "功耗"), ("deployed", "实际部署"),
    )
    for ctx in doc_contexts:
        values: dict[str, Any] = {}
        ev_for_doc: list[dict] = []
        for attr, label in eng_keys:
            cell = ctx[attr]
            if cell["status"] == STATUS_REPORTED and cell["value"] not in (MISSING, NOT_APPLICABLE, UNCERTAIN):
                values[label] = cell["value"]
                ev_for_doc.extend(_evidence_from_cell(ctx["doc"], cell, attr))
        if values:
            mcu_docs.append({
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "metrics": values,
            })
            mcu_evidence.extend(ev_for_doc)
            mcu_lines.append(
                f"{ctx['label']}（" + "；".join(f"{k}：{v}" for k, v in values.items()) + "）"
            )
    if mcu_docs:
        answers["mcuApplicability"] = _doc_answer_entry(
            "mcuApplicability", "MCU 适用性",
            "哪些论文报告了 MCU/嵌入式部署资源与推理指标？",
            "所选论文中报告至少一项 MCU/嵌入式部署相关指标的有 " +
            str(len(mcu_docs)) + " 篇：" + "；".join(mcu_lines) +
            "。未报告的工程指标不等同于不支持，需结合原文人工复核。",
            "supported", mcu_evidence, mcu_docs,
        )
    else:
        answers["mcuApplicability"] = _doc_answer_entry(
            "mcuApplicability", "MCU 适用性",
            "哪些论文报告了 MCU/嵌入式部署资源与推理指标？",
            "当前所选论文的提取记录中未报告 MCU 型号、参数量、Flash、RAM、推理速度或功耗等工程指标，无法据此判断 MCU 适用性。",
            "not_reported_in_selection", [], [],
        )

    # 7. Reference sampling budget control
    ref_docs: list[dict] = []
    ref_evidence: list[dict] = []
    ref_pattern = re.compile(
        r"参考采样|参考源|参考压力|采样开销|采样预算|参考样本|标定样本|reference\s*sampling|"
        r"sampling\s*(budget|overhead|cost)|reference\s*(sensor|pressure)", re.I)
    for ctx in doc_contexts:
        cell = ctx["reference_sampling"]
        if cell["status"] == STATUS_REPORTED and cell["value"] not in (MISSING, NOT_APPLICABLE, UNCERTAIN):
            ref_docs.append({
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "referenceSamplingOverhead": cell["value"],
                "basis": "referenceSamplingOverhead 字段",
            })
            ref_evidence.extend(_evidence_from_cell(ctx["doc"], cell, "referenceSamplingOverhead"))
            continue
        # Fall back to an explicit quote/evidence match.
        matched_quote = ""
        matched_page = None
        matched_field = ""
        for field in iter_field_records(ctx["doc"]):
            if field.get("status") in (STATUS_NOT_REPORTED, STATUS_NOT_APPLICABLE):
                continue
            texts = [(_to_display(field.get("value")), field.get("pageNumber")),
                     (_to_display(field.get("quote")), field.get("pageNumber"))]
            for ev in field.get("evidence") or []:
                texts.append((_to_display(ev.get("quote")), ev.get("pageNumber")))
            for text, page in texts:
                if text and ref_pattern.search(text):
                    matched_quote = text
                    matched_page = page
                    matched_field = field.get("canonical") or field.get("rawName") or ""
                    break
            if matched_quote:
                break
        if matched_quote:
            doc_item = {
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "referenceSamplingOverhead": matched_quote,
                "basis": "原文文本证据（字段名：%s）" % matched_field,
                "inferredFromText": True,
            }
            ref_docs.append(doc_item)
            ref_evidence.append({
                "documentId": ctx["doc"].get("documentId") or "",
                "reportId": ctx["doc"].get("reportId") or "",
                "title": ctx["doc"].get("title") or "",
                "year": ctx["doc"].get("year"),
                "field": matched_field or "referenceSamplingOverhead",
                "fieldName": "参考采样开销",
                "pageNumber": matched_page,
                "section": "",
                "quote": matched_quote,
                "source": "",
                "sourceLabel": f"{ctx['doc'].get('reportId') or '未关联报告'}（文本证据）",
            })
    if ref_docs:
        answers["referenceSamplingBudgetControl"] = _doc_answer_entry(
            "referenceSamplingBudgetControl", "参考采样预算控制",
            "所选论文是否报告了参考采样开销或参考采样预算控制？",
            "所选论文中报告参考采样开销/参考采样预算相关证据的有 " +
            str(len(ref_docs)) + " 篇：" +
            "；".join(f"{d['title'] or d['reportId']}（{d['referenceSamplingOverhead']}）" for d in ref_docs) +
            "。基于原文文本匹配的条目已标注，需人工复核。",
            "supported", ref_evidence, ref_docs,
        )
    else:
        answers["referenceSamplingBudgetControl"] = _doc_answer_entry(
            "referenceSamplingBudgetControl", "参考采样预算控制",
            "所选论文是否报告了参考采样开销或参考采样预算控制？",
            "当前所选论文的提取记录与原文引句中未发现参考采样开销/参考采样预算控制的明确报告。该结论仅针对当前所选论文。",
            "not_reported_in_selection", [], [],
        )

    return answers


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run_comparison(documents: list[dict], *, field_names=None, title: str = "",
                   comparability_fn=None) -> dict:
    """Build the four evidence-grounded comparison matrices and summaries.

    Parameters
    ----------
    documents:
        Structured extraction documents (``documentId, reportId, title, year,
        experiments, fields``; see :func:`normalize_document` for accepted
        aliases).  Non-dict items are ignored.
    field_names:
        Optional list of field names/keys for the completeness heatmap.
    title:
        Report title stored in the result.
    comparability_fn:
        Optional callback overriding comparability assessment.  It may accept a
        single record dict, ``(record, baseline_record)``, or named keyword
        arguments such as ``metric``/``unit``/``record``.  Return a status
        string, a dict with ``status``/``reason``, a ``(status, reason)`` tuple,
        or a boolean.  Invalid returns keep the strict built-in assessment.
    """
    if documents is None:
        documents = []
    if not isinstance(documents, (list, tuple)):
        raise TypeError("documents 必须为 list[dict]")
    docs = [normalize_document(item) for item in documents if isinstance(item, dict)]

    methods = _build_methods_matrix(docs)
    performance = _build_performance_matrix(docs, comparability_fn=comparability_fn)
    deployment = _build_deployment_matrix(docs)
    evidence = _build_evidence_matrix(docs)
    matrices = {
        "methods": methods,
        "performance": performance,
        "deployment": deployment,
        "evidence": evidence,
    }
    distributions = _build_distributions(docs, matrices, field_names=field_names)
    domain_answers = _build_domain_answers(docs)

    ranking_allowed = bool(performance.get("rankingAllowed"))
    ranking_warning = performance.get("rankingWarning")

    doc_summaries = []
    for doc in docs:
        doc_summaries.append({
            "documentId": doc.get("documentId") or "",
            "reportId": doc.get("reportId") or "",
            "title": doc.get("title") or "",
            "year": doc.get("year"),
            "fieldCount": len(doc.get("fields") or []),
            "experimentCount": len(doc.get("experiments") or []),
        })

    notes = [
        "所有对比值均来自输入论文的结构化提取记录与原文证据，缺失值按五态缺失表达标注，未将未报告写成 0。",
        "性能矩阵在存在不可比/信息不足记录时禁止直接排名；请核对评价指标、单位（%FS/%Reading/Pa 等）、满量程与实验条件。",
        "所有自动提取与自动对比结果默认待人工复核；引用前请核对报告 ID、页码与原文引句。",
    ]
    if ranking_warning:
        notes.append(ranking_warning)

    result = {
        "title": title or "多论文对比分析",
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "documentCount": len(docs),
        "documents": doc_summaries,
        "matrices": matrices,
        "methods": methods,
        "performance": performance,
        "deployment": deployment,
        "evidence": evidence,
        "distributions": distributions,
        "domainAnswers": domain_answers,
        "rankingAllowed": ranking_allowed,
        "rankingWarning": ranking_warning,
        "comparabilityCounts": performance.get("comparabilityCounts") or {},
        "comparabilityEngine": performance.get("comparabilityEngine") or {},
        "notes": notes,
        # Convenient aliases for consumers that look at top-level matrix keys.
        "matrixNames": list(MATRIX_NAMES),
        "statusVocabulary": list(VALID_STATUSES),
        "comparabilityVocabulary": list(VALID_COMPARABILITY),
    }
    # Lazily attach the three-layer research gap analysis so downstream exports
    # always have real gap content.  analyze_research_gaps receives matrices so
    # it never calls back into run_comparison (no recursion).
    try:
        from . import research_gap as _research_gap

        result["researchGaps"] = _research_gap.analyze_research_gaps(
            list(documents or []), matrices,
        )
    except Exception:  # noqa: BLE001 - optional enhancement, never fail comparison
        result.setdefault("researchGaps", {})
    return result


__all__ = [
    "run_comparison",
    "normalize_document",
    "iter_field_records",
    "canonical_field_key",
    "MATRIX_NAMES",
    "MATRIX_COLUMNS",
    "MATRIX_TITLES",
    "FIELD_LABELS",
    "FIELD_ALIASES",
    "VALID_STATUSES",
    "VALID_COMPARABILITY",
    "METHOD_COLUMNS",
    "PERFORMANCE_COLUMNS",
    "DEPLOYMENT_COLUMNS",
    "EVIDENCE_COLUMNS",
    "MISSING",
]
