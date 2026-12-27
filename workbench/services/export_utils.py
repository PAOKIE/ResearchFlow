"""Real, openable export helpers for P3 extraction and comparison results.

All three formats are generated locally with zero network calls:

* ``.xlsx`` via ``openpyxl`` (3.1.5) with styled headers, frozen first row,
  auto column widths, number formats and multiple sheets.
* ``.csv`` with a UTF-8 BOM (``utf-8-sig`` compatible) so Excel opens Chinese
  text without mojibake.
* ``.md`` as clean GitHub Flavored Markdown tables.

Every spreadsheet/CSV cell is protected against formula injection: text values
starting with ``=``, ``+``, ``-`` or ``@`` that are not valid numbers are
prefixed with a single quote ``'``.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import json
import math
import re
from typing import Any, Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import comparison

try:  # optional: only used to derive a missing research-gap sheet on demand
    from . import research_gap as _research_gap
except Exception:  # pragma: no cover - defensive optional import
    _research_gap = None


MISSING = comparison.MISSING
NOT_APPLICABLE = comparison.NOT_APPLICABLE
UNCERTAIN = comparison.UNCERTAIN

FORMULA_PREFIXES = ("=", "+", "-", "@")
_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_ILLEGAL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
_HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_SUBHEADER_FILL = PatternFill("solid", fgColor="D9E2F3")
_ALT_FILL = PatternFill("solid", fgColor="F2F6FB")
_BORDER_SIDE = Side(style="thin", color="B4C6E7")
_THIN_BORDER = Border(left=_BORDER_SIDE, right=_BORDER_SIDE, top=_BORDER_SIDE, bottom=_BORDER_SIDE)
_WRAP_TOP = Alignment(vertical="top", wrap_text=True)
_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
_RIGHT_TOP = Alignment(horizontal="right", vertical="top")

_STATUS_FILLS = {
    "reported": PatternFill("solid", fgColor="E2EFDA"),
    "not_reported": PatternFill("solid", fgColor="F2F2F2"),
    "uncertain": PatternFill("solid", fgColor="FFF2CC"),
    "conflicting": PatternFill("solid", fgColor="FCE4D6"),
    "not_applicable": PatternFill("solid", fgColor="DDEBF7"),
    "pending": PatternFill("solid", fgColor="FFF2CC"),
    "verified": PatternFill("solid", fgColor="E2EFDA"),
    "modified": PatternFill("solid", fgColor="DDEBF7"),
    "rejected": PatternFill("solid", fgColor="FCE4D6"),
    "accepted": PatternFill("solid", fgColor="E2EFDA"),
    "edited": PatternFill("solid", fgColor="DDEBF7"),
    "disputed": PatternFill("solid", fgColor="FCE4D6"),
}

# ---------------------------------------------------------------------------
# Column definitions
# ---------------------------------------------------------------------------

SUMMARY_COLUMNS: list[tuple[str, str]] = [
    ("documentId", "文档 ID"),
    ("reportId", "报告 ID"),
    ("title", "论文标题"),
    ("year", "年份"),
    ("fieldCount", "字段总数"),
    ("reported", "已报告"),
    ("notReported", "未报告"),
    ("uncertain", "不确定"),
    ("conflicting", "冲突"),
    ("notApplicable", "不适用"),
    ("completeness", "完整率"),
    ("pendingReview", "待复核"),
    ("verifiedReview", "已复核"),
    ("modifiedReview", "已修改"),
    ("rejectedReview", "已排除"),
    ("evidenceCount", "原文证据数"),
    ("experimentCount", "实验数"),
]

DETAIL_COLUMNS: list[tuple[str, str]] = [
    ("documentId", "文档 ID"),
    ("reportId", "报告 ID"),
    ("title", "论文标题"),
    ("year", "年份"),
    ("experimentId", "实验 ID"),
    ("experimentName", "实验名称"),
    ("fieldKey", "字段键"),
    ("fieldName", "字段名"),
    ("rawValue", "原始值"),
    ("unit", "单位"),
    ("normalizedValue", "规范化值"),
    ("normalizedUnit", "规范单位"),
    ("status", "可信状态"),
    ("verificationStatus", "复核状态"),
    ("pageNumber", "页码"),
    ("quote", "原文引句"),
    ("source", "原文出处"),
    ("notes", "备注"),
]

EVIDENCE_COLUMNS: list[tuple[str, str]] = [
    ("documentId", "文档 ID"),
    ("reportId", "报告 ID"),
    ("title", "论文标题"),
    ("experimentId", "实验 ID"),
    ("experimentName", "实验名称"),
    ("fieldKey", "字段键"),
    ("fieldName", "字段名"),
    ("pageNumber", "页码"),
    ("section", "章节"),
    ("quote", "原文引句"),
    ("source", "原文出处"),
    ("status", "可信状态"),
    ("verificationStatus", "复核状态"),
]

GAP_COLUMNS: list[tuple[str, str]] = [
    ("layer", "层级"),
    ("id", "编号"),
    ("content", "内容"),
    ("evidence", "证据出处"),
    ("status", "状态/说明"),
    ("review", "人工复核"),
]

NOTE_COLUMNS: list[tuple[str, str]] = [
    ("item", "项目"),
    ("value", "内容"),
]

COMPARISON_SHEET_NAMES = {
    "methods": "研究方法",
    "performance": "实验性能",
    "deployment": "工程部署",
    "evidence": "研究证据",
}
GAPS_SHEET_NAME = "研究局限与空白"
NOTES_SHEET_NAME = "说明"
COMPARISON_SHEET_ORDER = ("methods", "performance", "deployment", "evidence")

MATRIX_NAME_ALIASES = {
    "methods": "methods", "method": "methods", "研究方法": "methods",
    "研究方法比较矩阵": "methods",
    "performance": "performance", "perf": "performance", "实验性能": "performance",
    "实验性能比较矩阵": "performance",
    "deployment": "deployment", "工程部署": "deployment",
    "工程部署比较矩阵": "deployment",
    "evidence": "evidence", "研究证据": "evidence", "研究证据比较矩阵": "evidence",
}


def _canonical_matrix_name(name: Any) -> str:
    if not isinstance(name, str):
        return str(name or "")
    stripped = name.strip()
    return MATRIX_NAME_ALIASES.get(stripped, MATRIX_NAME_ALIASES.get(stripped.lower(), stripped))


# ---------------------------------------------------------------------------
# Formula injection protection & value formatting
# ---------------------------------------------------------------------------

def _looks_like_number_text(text: str) -> bool:
    if not isinstance(text, str):
        return False
    candidate = text.strip()
    if not candidate:
        return False
    return bool(_NUMERIC_RE.fullmatch(candidate))


def sanitize_formula_value(value: Any) -> Any:
    """Prefix dangerous spreadsheet text with a single quote.

    Text starting with ``=``, ``+``, ``-`` or ``@`` is escaped unless it is a
    valid number (e.g. ``-12.4`` or ``+1.5e-3``), in which case it is safe.
    """
    if not isinstance(value, str):
        return value
    stripped = value.lstrip()
    if not stripped:
        return value
    first = stripped[0]
    if first in FORMULA_PREFIXES and not _looks_like_number_text(stripped):
        return "'" + value
    # Also guard CSV/Excel control-character formula vectors.
    if value[:1] in ("\t", "\r") and not _looks_like_number_text(stripped):
        return "'" + value
    return value


def _clean_text(value: Any) -> str:
    text = "" if value is None else str(value)
    return _ILLEGAL_CHARACTERS.sub("", text)


def _stringify_for_export(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple, set)):
        parts = [_stringify_for_export(item) for item in value]
        return "；".join(part for part in parts if part)
    if isinstance(value, dict):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        if value.is_integer():
            return str(int(value))
        return f"{value:.12g}"
    return _clean_text(value)


def _csv_cell(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float):
            if not math.isfinite(value):
                return ""
            if value.is_integer():
                return str(int(value))
            return f"{value:.12g}"
        return str(value)
    text = _stringify_for_export(value)
    return sanitize_formula_value(text)


def _excel_value(value: Any, *, numeric: bool = False) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        return value
    if isinstance(value, (list, tuple, set, dict)):
        value = _stringify_for_export(value)
    text = _clean_text(value)
    if numeric and _looks_like_number_text(text):
        stripped = text.strip()
        # Preserve identifiers with leading zeros (e.g. "0001").
        if len(stripped) > 1 and stripped[0] == "0" and stripped[1].isdigit():
            return sanitize_formula_value(text)
        try:
            if "." in stripped or "e" in stripped.lower():
                number = float(stripped)
                return int(number) if number.is_integer() and "e" not in stripped.lower() and "." not in stripped else number
            return int(stripped)
        except (ValueError, OverflowError):
            return sanitize_formula_value(text)
    return sanitize_formula_value(text)


def _numeric_columns(columns: list[tuple[str, str]]) -> set[str]:
    keys = {
        "year", "pageNumber", "fieldCount", "reported", "notReported",
        "uncertain", "conflicting", "notApplicable", "pendingReview",
        "verifiedReview", "modifiedReview", "rejectedReview", "evidenceCount",
        "experimentCount", "rawValue", "normalizedValue",
    }
    return {key for key, _label in columns if key in keys}


def _number_format_for(key: str) -> str | None:
    if key == "completeness":
        return "0.00%"
    if key in {"year", "pageNumber", "fieldCount", "reported", "notReported",
               "uncertain", "conflicting", "notApplicable", "pendingReview",
               "verifiedReview", "modifiedReview", "rejectedReview",
               "evidenceCount", "experimentCount"}:
        return "0"
    if key in {"rawValue", "normalizedValue"}:
        return "0.##########"
    return None


# ---------------------------------------------------------------------------
# Extraction data flattening
# ---------------------------------------------------------------------------

def _pick(mapping: Any, names: Iterable[str]) -> Any:
    if not isinstance(mapping, dict):
        return None
    lowered = {str(k).strip().lower(): v for k, v in mapping.items()}
    normalized = {comparison._norm_token(k): v for k, v in mapping.items()}
    for name in names:
        if name in mapping:
            value = mapping[name]
            if value is not None and value != "":
                return value
        low = name.lower()
        if low in lowered:
            value = lowered[low]
            if value is not None and value != "":
                return value
        norm = comparison._norm_token(name)
        if norm in normalized:
            value = normalized[norm]
            if value is not None and value != "":
                return value
    return None


def _is_document_record(record: dict) -> bool:
    if not isinstance(record, dict):
        return False
    if isinstance(record.get("fields"), (list, dict)):
        return True
    if isinstance(record.get("experiments"), (list, dict)):
        return True
    if isinstance(record.get("fieldRecords"), (list, dict)) or isinstance(record.get("extractedFields"), (list, dict)):
        return True
    nested = record.get("document")
    if isinstance(nested, dict) and (
        isinstance(nested.get("fields"), (list, dict)) or isinstance(nested.get("experiments"), (list, dict))
    ):
        return True
    return False


def _meta_from_any(record: dict) -> dict:
    nested = record.get("document") if isinstance(record.get("document"), dict) else {}
    source = {**nested, **record} if nested else record
    document_id = comparison._to_display(_pick(source, (
        "documentId", "document_id", "docId", "doc_id", "id",
    )) or "")
    report_id = comparison._to_display(_pick(source, (
        "reportId", "report_id", "report", "报告ID",
    )) or "")
    title = comparison._to_display(_pick(source, (
        "title", "paperTitle", "paper_title", "name", "论文标题", "题目",
    )) or "")
    year = _pick(source, ("year", "publicationYear", "publication_year", "pubYear", "年份"))
    return {
        "documentId": document_id,
        "reportId": report_id,
        "title": title,
        "year": year if year is not None else MISSING,
    }


def _display_status_value(value: Any, status: str) -> Any:
    if status == "not_reported":
        return MISSING
    if status == "not_applicable":
        return NOT_APPLICABLE
    if comparison._is_empty_value(value):
        if status == "uncertain":
            return UNCERTAIN
        if status == "conflicting":
            return "原文值冲突"
        return MISSING
    return value


def _source_from_field(field: dict) -> str:
    explicit = field.get("source")
    if explicit:
        return explicit
    evidence = field.get("evidence") or []
    if evidence:
        return comparison._format_evidence_source(evidence)
    report_id = field.get("reportId") or ""
    page = field.get("pageNumber")
    if report_id and page:
        return f"{report_id} p.{page}"
    if report_id:
        return str(report_id)
    return MISSING


def _row_from_normalized_field(field: dict, doc: dict, exp_meta: dict | None = None) -> dict:
    exp_meta = exp_meta or {}
    canonical = field.get("canonical") or field.get("rawName") or field.get("name") or ""
    raw_name = field.get("rawName") or field.get("name") or canonical
    field_label = (
        field.get("label")
        or comparison.FIELD_LABELS.get(canonical, raw_name)
        or raw_name
    )
    status = field.get("status") or "not_reported"
    verification = field.get("verificationStatus") or "pending"
    raw_value = field.get("rawValue")
    if comparison._is_empty_value(raw_value):
        raw_value = field.get("value")
    raw_display = _display_status_value(raw_value, status)
    normalized_value = field.get("normalizedValue")
    if comparison._is_empty_value(normalized_value) and not comparison._is_empty_value(field.get("numericValue")):
        normalized_value = field.get("numericValue")
    if comparison._is_empty_value(normalized_value) and status == "reported":
        normalized_value = MISSING
    elif status in ("not_reported", "not_applicable") and comparison._is_empty_value(normalized_value):
        normalized_value = MISSING if status == "not_reported" else NOT_APPLICABLE
    elif comparison._is_empty_value(normalized_value):
        normalized_value = UNCERTAIN if status == "uncertain" else MISSING
    evidence = field.get("evidence") or []
    quote = field.get("quote") or ""
    if not quote and evidence:
        quote = evidence[0].get("quote") or ""
    page = field.get("pageNumber")
    if page is None and evidence:
        page = evidence[0].get("pageNumber")
    source = _source_from_field({
        **field,
        "documentId": doc.get("documentId") or "",
        "reportId": doc.get("reportId") or "",
    })
    return {
        "documentId": doc.get("documentId") or "",
        "reportId": doc.get("reportId") or "",
        "title": doc.get("title") or "",
        "year": doc.get("year") if doc.get("year") not in (None, "") else MISSING,
        "experimentId": exp_meta.get("experimentId") or field.get("experimentId") or MISSING,
        "experimentName": exp_meta.get("name") or field.get("experimentName") or MISSING,
        "fieldKey": canonical or MISSING,
        "fieldName": field_label or MISSING,
        "rawValue": raw_display,
        "unit": field.get("unit") or MISSING,
        "normalizedValue": normalized_value,
        "normalizedUnit": field.get("normalizedUnit") or MISSING,
        "status": status,
        "verificationStatus": verification,
        "pageNumber": page if page is not None else MISSING,
        "quote": quote or MISSING,
        "source": source or MISSING,
        "notes": field.get("notes") or MISSING,
        "_evidence": evidence,
        "_rawField": field,
    }


def _rows_from_flat_record(record: dict, fallback_index: int) -> tuple[dict, list[dict]]:
    doc = _meta_from_any(record)
    field_name = _pick(record, (
        "fieldName", "field_name", "fieldKey", "field_key", "field", "name",
        "label", "字段名", "字段",
    ))
    input_label = _pick(record, ("label", "fieldLabel", "field_label", "字段名"))
    canonical = comparison.canonical_field_key(field_name) if field_name else None
    raw_name = comparison._to_display(field_name) if field_name else ""
    field_label = comparison.FIELD_LABELS.get(canonical, raw_name) if canonical else raw_name
    raw_value = _pick(record, (
        "rawValue", "raw_value", "raw", "originalValue", "original_value",
        "value", "reportedValue", "reported_value", "original", "原始值", "原值",
    ))
    if raw_value is None:
        raw_value = record.get("value")
    unit = _pick(record, ("unit", "units", "unitText", "unit_text", "单位")) or ""
    normalized_value = _pick(record, (
        "normalizedValue", "normalized_value", "convertedValue", "converted_value",
        "normalized", "unifiedValue", "规范化值", "统一值",
    ))
    normalized_unit = _pick(record, (
        "normalizedUnit", "normalized_unit", "convertedUnit", "converted_unit",
        "规范单位", "统一单位",
    )) or ""
    quote = _pick(record, (
        "quote", "evidenceQuote", "evidence_quote", "verbatim", "excerpt",
        "quoteText", "原文引句",
    ))
    page = _pick(record, (
        "pageNumber", "page_number", "page", "pageNo", "page_no", "sourcePage",
        "页码",
    ))
    section = _pick(record, ("section", "chapter", "章节")) or ""
    explicit_source = _pick(record, (
        "source", "sourceLabel", "source_label", "location", "citation", "出处", "来源",
    )) or ""
    status_raw = _pick(record, (
        "status", "evidenceStatus", "evidence_status", "valueStatus", "presence",
        "可信状态", "状态",
    ))
    verification_raw = _pick(record, (
        "verificationStatus", "verification_status", "reviewStatus", "review_status",
        "verified", "reviewState", "复核状态",
    ))
    notes = _pick(record, ("notes", "note", "comment", "remark", "备注", "说明")) or ""
    raw_evidence = _pick(record, (
        "evidence", "evidences", "evidenceList", "evidence_list", "citations",
        "quotes", "evidenceItems",
    ))
    normalized = comparison._normalize_field_entry(
        field_name or "unknown_field",
        {
            "value": raw_value,
            "rawValue": raw_value,
            "unit": unit,
            "normalizedValue": normalized_value,
            "normalizedUnit": normalized_unit,
            "numericValue": _pick(record, ("numericValue", "numeric_value")),
            "label": input_label,
            "status": status_raw,
            "verificationStatus": verification_raw,
            "quote": quote,
            "pageNumber": page,
            "section": section,
            "source": explicit_source,
            "notes": notes,
            "evidence": raw_evidence,
        },
        doc,
        {},
    )
    if canonical and normalized.get("canonical") != canonical:
        normalized["canonical"] = canonical
    row = _row_from_normalized_field(normalized, doc, {})
    # Preserve direct flat fields even when evidence was supplied separately.
    if page is not None and row["pageNumber"] == MISSING:
        row["pageNumber"] = page
    return doc, [row]


def _field_rows_from_document(record: dict) -> tuple[dict, list[dict]]:
    doc = comparison.normalize_document(record)
    rows: list[dict] = []
    for field in doc.get("fields") or []:
        rows.append(_row_from_normalized_field(field, doc, {}))
    for exp in doc.get("experiments") or []:
        exp_meta = {
            "experimentId": exp.get("experimentId") or "",
            "name": exp.get("name") or "",
        }
        for field in exp.get("fields") or []:
            rows.append(_row_from_normalized_field(field, doc, exp_meta))
        for overlay in exp.get("resultOverlays") or []:
            for field in overlay:
                rows.append(_row_from_normalized_field(field, doc, exp_meta))
    return doc, rows


def _build_extraction_data(records: list[dict]) -> dict:
    """Return summary/detail/evidence row lists from flexible records."""
    summary_by_key: dict[str, dict] = {}
    summary_order: list[str] = []
    detail_rows: list[dict] = []
    evidence_rows: list[dict] = []

    def ensure_summary(key: str, doc: dict) -> dict:
        if key not in summary_by_key:
            summary_by_key[key] = {
                "documentId": doc.get("documentId") or "",
                "reportId": doc.get("reportId") or "",
                "title": doc.get("title") or "",
                "year": doc.get("year") if doc.get("year") not in (None, "") else MISSING,
                "fieldCount": 0,
                "reported": 0,
                "notReported": 0,
                "uncertain": 0,
                "conflicting": 0,
                "notApplicable": 0,
                "completeness": 0.0,
                "pendingReview": 0,
                "verifiedReview": 0,
                "modifiedReview": 0,
                "rejectedReview": 0,
                "evidenceCount": 0,
                "experimentCount": 0,
                "_experiments": set(),
            }
            summary_order.append(key)
        return summary_by_key[key]

    for index, record in enumerate(records or []):
        if not isinstance(record, dict):
            continue
        if _is_document_record(record):
            doc, rows = _field_rows_from_document(record)
            doc_meta = {
                "documentId": doc.get("documentId") or "",
                "reportId": doc.get("reportId") or "",
                "title": doc.get("title") or "",
                "year": doc.get("year"),
            }
            exp_count = len(doc.get("experiments") or [])
        else:
            doc_meta, rows = _rows_from_flat_record(record, index)
            exp_count = 1 if rows and rows[0].get("experimentId") not in (None, "", MISSING) else 0
        key = (
            doc_meta.get("documentId") or doc_meta.get("reportId")
            or doc_meta.get("title") or f"record-{index}"
        )
        summary = ensure_summary(key, doc_meta)
        summary["experimentCount"] = max(summary["experimentCount"], exp_count)
        for row in rows:
            detail_rows.append(row)
            summary["fieldCount"] += 1
            status = row.get("status") or "not_reported"
            status_key = {
                "reported": "reported",
                "not_reported": "notReported",
                "uncertain": "uncertain",
                "conflicting": "conflicting",
                "not_applicable": "notApplicable",
            }.get(status)
            if status_key:
                summary[status_key] += 1
            verify = row.get("verificationStatus") or "pending"
            verify_key = {
                "pending": "pendingReview",
                "verified": "verifiedReview",
                "accepted": "verifiedReview",
                "modified": "modifiedReview",
                "edited": "modifiedReview",
                "rejected": "rejectedReview",
                "disputed": "rejectedReview",
            }.get(verify)
            if verify_key:
                summary[verify_key] += 1
            if row.get("experimentId") not in (None, "", MISSING):
                summary["_experiments"].add(row["experimentId"])
            # Evidence rows: every citation attached to the field.
            evidence_items = row.get("_evidence") or []
            if not evidence_items:
                field = row.get("_rawField") or {}
                quote = field.get("quote") or ""
                page = field.get("pageNumber")
                source = field.get("source") or ""
                if quote or page or source:
                    evidence_items = [{
                        "documentId": doc_meta.get("documentId") or "",
                        "reportId": doc_meta.get("reportId") or "",
                        "title": doc_meta.get("title") or "",
                        "experimentId": row.get("experimentId") if row.get("experimentId") != MISSING else "",
                        "experimentName": row.get("experimentName") if row.get("experimentName") != MISSING else "",
                        "field": row.get("fieldKey") or "",
                        "fieldName": row.get("fieldName") or "",
                        "pageNumber": page if page != MISSING else None,
                        "section": field.get("section") or "",
                        "quote": quote,
                        "source": source,
                    }]
            for evidence in evidence_items:
                if not isinstance(evidence, dict):
                    continue
                quote = evidence.get("quote") or MISSING
                page = evidence.get("pageNumber")
                if page is None:
                    page = MISSING
                source = evidence.get("source") or evidence.get("sourceLabel") or MISSING
                evidence_rows.append({
                    "documentId": doc_meta.get("documentId") or evidence.get("documentId") or MISSING,
                    "reportId": doc_meta.get("reportId") or evidence.get("reportId") or MISSING,
                    "title": doc_meta.get("title") or evidence.get("title") or MISSING,
                    "experimentId": row.get("experimentId") or evidence.get("experimentId") or MISSING,
                    "experimentName": row.get("experimentName") or evidence.get("experimentName") or MISSING,
                    "fieldKey": row.get("fieldKey") or MISSING,
                    "fieldName": row.get("fieldName") or MISSING,
                    "pageNumber": page,
                    "section": evidence.get("section") or MISSING,
                    "quote": quote or MISSING,
                    "source": source or MISSING,
                    "status": row.get("status") or "not_reported",
                    "verificationStatus": row.get("verificationStatus") or "pending",
                })
                summary["evidenceCount"] += 1
        # Fill summary from experiments if not already counted.
        if summary["experimentCount"] == 0 and summary["_experiments"]:
            summary["experimentCount"] = len(summary["_experiments"])

    summary_rows: list[dict] = []
    for key in summary_order:
        row = summary_by_key[key]
        total = row["fieldCount"]
        row["completeness"] = (row["reported"] / total) if total else 0.0
        row["experimentCount"] = max(row["experimentCount"], len(row.get("_experiments") or []))
        row.pop("_experiments", None)
        summary_rows.append(row)
    return {
        "summary": summary_rows,
        "details": detail_rows,
        "evidence": evidence_rows,
    }


# ---------------------------------------------------------------------------
# Generic XLSX writer helpers
# ---------------------------------------------------------------------------

def _display_width(value: Any) -> int:
    text = _stringify_for_export(value)
    width = 0
    for char in text:
        width += 2 if ord(char) > 127 else 1
    return width


def _apply_auto_widths(ws, columns: list[tuple[str, str]], rows: list[dict],
                       max_width_map: dict[str, int] | None = None) -> None:
    max_width_map = max_width_map or {}
    for index, (key, label) in enumerate(columns, start=1):
        max_width = _display_width(label)
        for row in rows:
            value = row.get(key) if isinstance(row, dict) else None
            if value is None:
                continue
            # For multiline values use the longest line.
            text = _stringify_for_export(value)
            for line in text.splitlines() or [""]:
                max_width = max(max_width, _display_width(line))
        cap = max_width_map.get(key, 48)
        width = min(max(max_width + 2, 10), cap)
        ws.column_dimensions[get_column_letter(index)].width = width


def _write_sheet(ws, columns: list[tuple[str, str]], rows: list[dict], *,
                 number_formats: dict[str, str] | None = None,
                 numeric_keys: set[str] | None = None,
                 max_width_map: dict[str, int] | None = None,
                 status_columns: set[str] | None = None,
                 freeze_row: int = 2) -> None:
    number_formats = number_formats or {}
    numeric_keys = numeric_keys if numeric_keys is not None else _numeric_columns(columns)
    status_columns = status_columns or set()
    # Header row.
    for col_index, (key, label) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=col_index, value=label)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = _CENTER
        cell.border = _THIN_BORDER
    ws.row_dimensions[1].height = 26
    ws.freeze_panes = f"A{freeze_row}"
    # Data rows.
    for row_index, row in enumerate(rows, start=2):
        for col_index, (key, label) in enumerate(columns, start=1):
            raw_value = row.get(key) if isinstance(row, dict) else (
                row[col_index - 1] if isinstance(row, (list, tuple)) and col_index - 1 < len(row) else None
            )
            is_numeric = key in numeric_keys
            value = _excel_value(raw_value, numeric=is_numeric)
            cell = ws.cell(row=row_index, column=col_index, value=value)
            cell.border = _THIN_BORDER
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cell.alignment = _RIGHT_TOP
            else:
                cell.alignment = _WRAP_TOP
            fmt = number_formats.get(key) or _number_format_for(key)
            if fmt and isinstance(value, (int, float)) and not isinstance(value, bool):
                cell.number_format = fmt
            elif key == "completeness" and isinstance(value, float):
                cell.number_format = "0.00%"
            if row_index % 2 == 0:
                cell.fill = _ALT_FILL
            if key in status_columns and isinstance(value, str):
                fill = _STATUS_FILLS.get(value)
                if fill:
                    cell.fill = fill
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"
    _apply_auto_widths(ws, columns, rows, max_width_map=max_width_map)


def _new_workbook(title: str = "ResearchFlow", meta: dict | None = None) -> Workbook:
    wb = Workbook()
    meta = meta if isinstance(meta, dict) else {}
    wb.properties.creator = "ResearchFlow P3"
    wb.properties.title = _clean_text(meta.get("title") or title or "ResearchFlow")
    wb.properties.subject = _clean_text(meta.get("subject") or "科研证据提取与多论文对比导出")
    description_parts: list[str] = []
    for key in ("projectName", "projectId", "title", "exportedAt", "exportedBy", "note", "description"):
        if meta.get(key) not in (None, ""):
            description_parts.append(f"{key}: {_clean_text(meta.get(key))}")
    if description_parts:
        wb.properties.description = _clean_text(" | ".join(description_parts))
    wb.properties.keywords = "ResearchFlow;evidence;extraction;comparison"
    try:
        wb.properties.created = datetime.now(timezone.utc).replace(tzinfo=None)
    except Exception:
        pass
    return wb


def _workbook_bytes(wb: Workbook) -> bytes:
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _setup_sheet(ws, title: str | None = None) -> None:
    if title:
        ws.title = title
    ws.sheet_view.showGridLines = True


# ---------------------------------------------------------------------------
# XLSX exports
# ---------------------------------------------------------------------------

def export_extraction_xlsx(records: list[dict], meta: dict | None = None) -> bytes:
    """Export extraction records to a styled multi-sheet ``.xlsx`` workbook.

    Sheets: ``数据汇总``, ``提取明细``, ``原文证据``.  Missing values are written
    as ``未报告`` and formula-injection vectors are prefixed with ``'``.
    """
    data = _build_extraction_data(records or [])
    meta = meta if isinstance(meta, dict) else {}
    wb = _new_workbook("ResearchFlow 数据提取", meta)
    ws_summary = wb.active
    _setup_sheet(ws_summary, "数据汇总")
    _write_sheet(
        ws_summary, SUMMARY_COLUMNS, data["summary"],
        max_width_map={"title": 40, "documentId": 36, "reportId": 18},
    )
    ws_detail = wb.create_sheet("提取明细")
    _write_sheet(
        ws_detail, DETAIL_COLUMNS, data["details"],
        max_width_map={
            "title": 36, "documentId": 36, "quote": 56, "source": 48,
            "notes": 30, "fieldName": 20, "experimentName": 22,
        },
        status_columns={"status", "verificationStatus"},
    )
    ws_evidence = wb.create_sheet("原文证据")
    _write_sheet(
        ws_evidence, EVIDENCE_COLUMNS, data["evidence"],
        max_width_map={
            "title": 36, "documentId": 36, "quote": 60, "source": 48,
            "fieldName": 20, "experimentName": 22,
        },
        status_columns={"status", "verificationStatus"},
    )
    # Keep a human-readable meta note in the workbook properties as well.
    if meta.get("title"):
        wb.properties.title = _clean_text(meta["title"])
    return _workbook_bytes(wb)


def _resolve_matrix(result: dict, name: str) -> dict:
    if not isinstance(result, dict):
        return {}
    canonical = _canonical_matrix_name(name)
    candidate_names = []
    for value in (name, canonical):
        if value and value not in candidate_names:
            candidate_names.append(value)
    # Also tolerate Chinese sheet-style keys stored directly in the result.
    for alias, mapped in MATRIX_NAME_ALIASES.items():
        if mapped == canonical and alias not in candidate_names:
            candidate_names.append(alias)
    matrices = result.get("matrices")
    if isinstance(matrices, dict):
        for candidate in candidate_names:
            if isinstance(matrices.get(candidate), dict):
                return matrices[candidate]
    for candidate in candidate_names:
        if isinstance(result.get(candidate), dict):
            return result[candidate]
        if isinstance(result.get(candidate), list):
            return {"name": canonical, "rows": result.get(candidate)}
    if isinstance(result.get("comparison"), dict):
        return _resolve_matrix(result["comparison"], canonical)
    return {}


def _default_columns_for(name: str) -> list[tuple[str, str]]:
    return list(comparison.MATRIX_COLUMNS.get(name) or [])


def _matrix_columns(name: str, matrix: dict) -> list[tuple[str, str]]:
    defaults = _default_columns_for(name)
    default_by_label = {label: key for key, label in defaults}
    default_by_key = {key: label for key, label in defaults}
    defs = matrix.get("columnDefs") if isinstance(matrix, dict) else None
    if isinstance(defs, list) and defs:
        result: list[tuple[str, str]] = []
        for item in defs:
            if isinstance(item, dict):
                key = str(item.get("key") or item.get("name") or item.get("field") or "")
                label = str(item.get("label") or item.get("title") or default_by_key.get(key) or key)
                if key:
                    result.append((key, label))
            elif isinstance(item, str):
                key = default_by_label.get(item, item)
                result.append((key, item))
        if result:
            return result
    columns = matrix.get("columns") if isinstance(matrix, dict) else None
    keys = matrix.get("columnKeys") if isinstance(matrix, dict) else None
    if isinstance(columns, list) and columns:
        result = []
        if keys and isinstance(keys, list) and len(keys) == len(columns):
            for key, label in zip(keys, columns):
                result.append((str(key), str(label)))
            return result
        for index, item in enumerate(columns):
            if isinstance(item, dict):
                key = str(item.get("key") or item.get("name") or "")
                label = str(item.get("label") or item.get("title") or default_by_key.get(key) or key)
                if key:
                    result.append((key, label))
            else:
                label = str(item)
                key = default_by_label.get(label, label)
                result.append((key, label))
        if result:
            return result
    rows = matrix.get("rows") if isinstance(matrix, dict) else matrix
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        # Derive columns from row keys when the matrix does not declare them.
        labels = [label for _key, label in defaults]
        derived: list[tuple[str, str]] = []
        for key, label in defaults:
            if any(key in row or label in row for row in rows if isinstance(row, dict)):
                derived.append((key, label))
        if derived:
            return derived
    return defaults


def _matrix_cell_value(row: dict, key: str, label: str) -> Any:
    if not isinstance(row, dict):
        return MISSING
    value = None
    found = False
    if key in row:
        value = row[key]
        found = True
    elif label in row:
        value = row[label]
        found = True
    if not found:
        return MISSING
    if isinstance(value, dict):
        for inner in ("value", "display", "text", "statement"):
            if inner in value:
                return value[inner]
        return value
    if isinstance(value, (list, tuple)):
        return "；".join(comparison._to_display(item) for item in value)
    if value is None:
        return MISSING
    return value


def _matrix_rows(matrix: dict) -> list[dict]:
    if isinstance(matrix, dict):
        rows = matrix.get("rows")
        if isinstance(rows, list):
            return rows
    if isinstance(matrix, list):
        return matrix
    return []


def _ranking_info(result: dict) -> tuple[bool | None, str | None]:
    allowed = result.get("rankingAllowed") if isinstance(result, dict) else None
    warning = result.get("rankingWarning") if isinstance(result, dict) else None
    performance = _resolve_matrix(result, "performance") if isinstance(result, dict) else {}
    if allowed is None and isinstance(performance, dict):
        allowed = performance.get("rankingAllowed")
    if warning is None and isinstance(performance, dict):
        warning = performance.get("rankingWarning")
    return allowed, warning


def _resolve_gaps(result: dict) -> dict:
    if not isinstance(result, dict):
        return {}
    for key in ("researchGaps", "research_gaps", "gaps", "gapAnalysis", "gap_analysis"):
        value = result.get(key)
        if isinstance(value, dict):
            return value
    if any(key in result for key in ("authorLimitations", "evidenceObservations", "aiHypotheses")):
        return result
    docs = result.get("sourceDocuments") or result.get("source_documents")
    if not isinstance(docs, list):
        candidate = result.get("documents")
        if isinstance(candidate, list) and any(
            isinstance(item, dict) and ("fields" in item or "experiments" in item)
            for item in candidate
        ):
            docs = candidate
    if isinstance(docs, list) and docs and _research_gap is not None:
        try:
            matrices = result.get("matrices") if isinstance(result.get("matrices"), dict) else None
            return _research_gap.analyze_research_gaps(docs, matrices)
        except Exception:
            return {}
    return {}


def _evidence_text(items: Any) -> str:
    if isinstance(items, list):
        formatted: list[str] = []
        for item in items:
            if isinstance(item, dict):
                if item.get("sourceLabel") or item.get("quote") or item.get("pageNumber") is not None:
                    formatted.append(comparison._format_citation(item))
                else:
                    formatted.append(_stringify_for_export(item))
            elif item:
                formatted.append(_stringify_for_export(item))
        return "；".join(formatted) if formatted else "未提供原文出处"
    if isinstance(items, str):
        return items
    return "未提供原文出处"


def _gap_rows(gap: dict) -> list[dict]:
    rows: list[dict] = []
    disclaimer = gap.get("disclaimer") or gap.get("scopeNote") or (
        "证据观察仅基于当前所选论文，不代表整个研究领域不存在；所有自动结果均需人工复核。"
    )
    rows.append({
        "layer": "范围声明",
        "id": "",
        "content": disclaimer,
        "evidence": "当前所选论文范围",
        "status": "仅当前知识库所选论文",
        "review": "是",
    })
    author_limitations = gap.get("authorLimitations") or []
    for item in author_limitations:
        if not isinstance(item, dict):
            continue
        rows.append({
            "layer": item.get("layerLabel") or "A. 论文作者明确提出的局限",
            "id": item.get("id") or "",
            "content": item.get("text") or item.get("limitation") or item.get("statement") or "",
            "evidence": _evidence_text(item.get("evidence")) if item.get("evidence") else (item.get("source") or "未提供原文出处"),
            "status": "author_statement（作者明确提出）",
            "review": "是",
        })
    observations = gap.get("evidenceObservations") or []
    for item in observations:
        if not isinstance(item, dict):
            continue
        statement = item.get("statement") or item.get("text") or ""
        scope = item.get("scopeNote") or ""
        status_text = "statistical_observation（统计观察，仅针对当前所选论文）"
        if item.get("category") == "missing_engineering_metrics":
            status_text = "statistical_observation（统计观察：缺失工程指标）"
        elif item.get("category") == "divergence":
            status_text = "statistical_observation（统计观察：论文间分歧）"
        rows.append({
            "layer": item.get("layerLabel") or "B. 多论文证据观察（统计观察）",
            "id": item.get("id") or "",
            "content": statement,
            "evidence": _evidence_text(item.get("evidence")) if item.get("evidence") else "统计观察（绑定当前所选论文）",
            "status": status_text + (f"；{scope}" if scope and scope not in statement else ""),
            "review": "是",
        })
    hypotheses = gap.get("aiHypotheses") or []
    for item in hypotheses:
        if not isinstance(item, dict):
            continue
        rationale = item.get("rationale") or ""
        suggestions = item.get("suggestedValidation") or []
        status_parts = [str(item.get("status") or "hypothesis_to_verify")]
        if item.get("source"):
            status_parts.append(f"source={item.get('source')}")
        if rationale:
            status_parts.append(f"依据：{rationale}")
        if suggestions:
            status_parts.append("验证建议：" + "；".join(comparison._to_display(x) for x in suggestions))
        rows.append({
            "layer": item.get("layerLabel") or "C. 待验证研究假设",
            "id": item.get("id") or "",
            "content": item.get("hypothesis") or item.get("text") or item.get("statement") or "",
            "evidence": _evidence_text(item.get("evidence")) if item.get("evidence") else "待验证假设（证据引用见观察项）",
            "status": "；".join(status_parts),
            "review": "是",
        })
    if not author_limitations and not observations and not hypotheses:
        rows.append({
            "layer": "研究局限与空白",
            "id": "",
            "content": "尚无可用的研究局限与空白分析结果；请先运行研究空白分析或补充论文与证据。",
            "evidence": "无",
            "status": "未生成",
            "review": "是",
        })
    return rows


def _note_rows(result: dict, gap: dict) -> list[dict]:
    ranking_allowed, ranking_warning = _ranking_info(result)
    if ranking_allowed is True:
        ranking_text = "允许（未发现不可比记录；仍须人工复核）"
        warning_text = "未发现不可比记录。"
    elif ranking_allowed is False:
        ranking_text = "禁止直接排名"
        warning_text = ranking_warning or "存在不可比或信息不足的性能记录，禁止直接排名。"
    else:
        ranking_text = "未提供"
        warning_text = ranking_warning or "未提供性能可比性信息，默认视为不可直接排名。"
    performance = _resolve_matrix(result, "performance")
    counts = (result.get("comparabilityCounts") if isinstance(result, dict) else None) or (
        performance.get("comparabilityCounts") if isinstance(performance, dict) else None
    ) or {}
    if counts:
        counts_text = "；".join(f"{key}：{value}" for key, value in counts.items())
    else:
        counts_text = "未提供"
    documents = result.get("documents") if isinstance(result, dict) else None
    doc_count = result.get("documentCount") if isinstance(result, dict) else None
    if doc_count is None and isinstance(documents, list):
        doc_count = len(documents)
    forbidden = gap.get("forbiddenTermCheck") if isinstance(gap, dict) else None
    forbidden_text = (
        "通过（未检测到禁用夸大措辞）"
        if isinstance(forbidden, dict) and forbidden.get("passed")
        else "未提供校验结果"
    )
    live_info = gap.get("liveEnhancement") if isinstance(gap, dict) else None
    live_text = "未使用外部 live 增强"
    if isinstance(live_info, dict):
        if live_info.get("used"):
            live_text = f"已使用已确认的 live completer 增强（source=live_completer）"
        elif live_info.get("requested"):
            live_text = f"未调用 live completer：{live_info.get('reason') or '未确认'}"
    return [
        {"item": "导出内容", "value": "多论文对比矩阵（研究方法、实验性能、工程部署、研究证据）+ 研究局限与空白 + 说明"},
        {"item": "报告标题", "value": result.get("title") if isinstance(result, dict) else ""},
        {"item": "生成时间", "value": result.get("generatedAt") if isinstance(result, dict) else ""},
        {"item": "论文数量", "value": doc_count if doc_count is not None else "未报告"},
        {"item": "排名许可", "value": ranking_text},
        {"item": "不可比警告", "value": warning_text},
        {"item": "可比性状态统计", "value": counts_text},
        {"item": "人工复核提示", "value": "所有自动提取、自动对比与待验证假设均默认待人工复核；引用前请核对报告 ID、页码、原文引句与实验条件；不可比指标严禁直接排名或合并。"},
        {"item": "研究空白范围声明", "value": "证据观察仅针对当前知识库所选论文，不代表整个研究领域不存在；作者局限来自原文，待验证假设不等同于结论。"},
        {"item": "禁用词校验", "value": forbidden_text},
        {"item": "Live 增强状态", "value": live_text},
        {"item": "数据来源声明", "value": "本文件仅由所选论文的结构化提取记录与原文证据生成，未硬编码或虚构任何统计数据。"},
        {"item": "Sheet 说明", "value": "研究方法 / 实验性能 / 工程部署 / 研究证据 对应四个对比矩阵；研究局限与空白包含 A/B/C 三层；本页为说明页。"},
    ]


def export_comparison_xlsx(comparison_result: dict) -> bytes:
    """Export comparison matrices + research gaps to a 6-sheet ``.xlsx``."""
    result = comparison_result if isinstance(comparison_result, dict) else {}
    gap = _resolve_gaps(result)
    wb = _new_workbook(result.get("title") or "ResearchFlow 多论文对比")
    first = True
    for name in COMPARISON_SHEET_ORDER:
        matrix = _resolve_matrix(result, name)
        columns = _matrix_columns(name, matrix)
        rows = _matrix_rows(matrix)
        if first:
            ws = wb.active
            _setup_sheet(ws, COMPARISON_SHEET_NAMES[name])
            first = False
        else:
            ws = wb.create_sheet(COMPARISON_SHEET_NAMES[name])
        sheet_rows = []
        for row in rows:
            sheet_rows.append({
                key: _matrix_cell_value(row, key, label)
                for key, label in columns
            })
        numeric_keys = {"year"} & {key for key, _ in columns}
        max_widths = {
            "source": 60, "comparability": 46, "paper": 36, "title": 36,
            "conditions": 36, "rawResult": 26, "normalizedResult": 24,
            "originalResult": 26,
        }
        _write_sheet(
            ws, columns, sheet_rows,
            numeric_keys=numeric_keys,
            max_width_map=max_widths,
        )
        if name == "performance":
            ranking_allowed, _warning = _ranking_info(result)
            if ranking_allowed is False:
                ws.sheet_properties.tabColor = "C00000"
            else:
                ws.sheet_properties.tabColor = "2E75B6"
        else:
            ws.sheet_properties.tabColor = "2E75B6"

    ws_gaps = wb.create_sheet(GAPS_SHEET_NAME)
    gap_rows = _gap_rows(gap)
    _write_sheet(
        ws_gaps, GAP_COLUMNS, gap_rows,
        max_width_map={"content": 64, "evidence": 56, "status": 44, "layer": 30},
    )
    ws_gaps.sheet_properties.tabColor = "7030A0"

    ws_notes = wb.create_sheet(NOTES_SHEET_NAME)
    note_rows = _note_rows(result, gap)
    _write_sheet(
        ws_notes, NOTE_COLUMNS, note_rows,
        numeric_keys=set(),
        max_width_map={"item": 24, "value": 78},
    )
    ws_notes.sheet_properties.tabColor = "808080"
    return _workbook_bytes(wb)


# ---------------------------------------------------------------------------
# CSV exports (UTF-8 BOM, formula injection safe)
# ---------------------------------------------------------------------------

def _csv_text(columns: list[tuple[str, str]], rows: list[dict]) -> str:
    buffer = io.StringIO(newline="")
    buffer.write("\ufeff")  # UTF-8 BOM (utf-8-sig compatible for Excel)
    writer = csv.writer(buffer, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow([label for _key, label in columns])
    for row in rows:
        writer.writerow([
            _csv_cell(row.get(key)) if isinstance(row, dict) else ""
            for key, _label in columns
        ])
    return buffer.getvalue()


def export_extraction_csv(records: list[dict]) -> str:
    """Export extraction details as CSV text with UTF-8 BOM and CSV injection protection."""
    data = _build_extraction_data(records or [])
    return _csv_text(DETAIL_COLUMNS, data["details"])


def export_comparison_csv(comparison_result: dict, matrix_name: str = "performance") -> str:
    """Export one comparison matrix as CSV text (UTF-8 BOM, injection safe)."""
    result = comparison_result if isinstance(comparison_result, dict) else {}
    canonical = _canonical_matrix_name(matrix_name)
    names = set(comparison.MATRIX_NAMES) | set(COMPARISON_SHEET_ORDER)
    # Also allow matrices present in the result under custom names.
    if isinstance(result.get("matrices"), dict):
        names.update(result["matrices"].keys())
    if canonical not in set(comparison.MATRIX_NAMES) and matrix_name not in names:
        raise ValueError(
            "未知的对比矩阵名称：" + str(matrix_name) +
            "；可选：methods、performance、deployment、evidence"
        )
    matrix = _resolve_matrix(result, canonical)
    columns = _matrix_columns(canonical, matrix)
    rows = _matrix_rows(matrix)
    csv_rows = []
    for row in rows:
        csv_rows.append({
            key: _matrix_cell_value(row, key, label)
            for key, label in columns
        })
    return _csv_text(columns, csv_rows)


# ---------------------------------------------------------------------------
# Markdown exports (GitHub Flavored Markdown)
# ---------------------------------------------------------------------------

def _md_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple, set)):
        text = "；".join(_md_cell(item) for item in value)
    elif isinstance(value, dict):
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            text = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            text = str(value)
        elif value.is_integer():
            text = str(int(value))
        else:
            text = f"{value:.12g}"
    else:
        text = _clean_text(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\", "\\\\").replace("|", "\\|")
    text = text.replace("\n", "<br>")
    return text


def _md_table(columns: list[tuple[str, str]], rows: list[dict], *,
              empty_text: str = "暂无数据。") -> str:
    if not rows:
        return empty_text
    lines = [
        "| " + " | ".join(_md_cell(label) for _key, label in columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for row in rows:
        cells = []
        for key, _label in columns:
            value = row.get(key) if isinstance(row, dict) else ""
            cells.append(_md_cell(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _md_meta_lines(meta: dict | None) -> list[str]:
    if not isinstance(meta, dict) or not meta:
        return []
    lines = []
    for key, value in meta.items():
        if value is None or value == "":
            continue
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        lines.append(f"- **{_md_cell(key)}**：{_md_cell(value)}")
    return lines


def export_extraction_markdown(records: list[dict], meta: dict | None = None) -> str:
    """Export extraction summary/detail/evidence as readable GFM."""
    data = _build_extraction_data(records or [])
    meta = meta if isinstance(meta, dict) else {}
    title = meta.get("title") or "数据提取汇总"
    lines: list[str] = [f"# {_md_cell(title)}", ""]
    meta_lines = _md_meta_lines(meta)
    if meta_lines:
        lines.append("## 导出信息")
        lines.append("")
        lines.extend(meta_lines)
        lines.append("")
    lines.append("> 说明：缺失项以「未报告」表示，未报告不等同于 0；自动提取结果默认待人工复核，引用前请核对原文页码与引句。")
    lines.append("")

    lines.append("## 数据汇总")
    lines.append("")
    summary_rows = []
    for row in data["summary"]:
        copy = dict(row)
        copy["completeness"] = f"{float(copy.get('completeness') or 0) * 100:.1f}%"
        summary_rows.append(copy)
    lines.append(_md_table(SUMMARY_COLUMNS, summary_rows, empty_text="暂无数据汇总。"))
    lines.append("")

    lines.append("## 提取明细")
    lines.append("")
    lines.append(_md_table(DETAIL_COLUMNS, data["details"], empty_text="暂无提取明细。"))
    lines.append("")

    lines.append("## 原文证据")
    lines.append("")
    lines.append(_md_table(EVIDENCE_COLUMNS, data["evidence"], empty_text="暂无原文证据记录。"))
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _md_distribution_table(dist: dict) -> str:
    counts = dist.get("counts") if isinstance(dist, dict) else None
    if not counts:
        missing = dist.get("missing", 0) if isinstance(dist, dict) else 0
        return f"暂无分布数据（未报告/缺失 {missing} 篇）。"
    lines = ["| 取值 | 篇数 |", "| --- | --- |"]
    for key, value in counts.items():
        lines.append(f"| {_md_cell(key)} | {_md_cell(value)} |")
    missing = dist.get("missing", 0) if isinstance(dist, dict) else 0
    lines.append("")
    lines.append(f"总计 {sum(counts.values())} 篇；未报告/无法归类 {missing} 篇。")
    return "\n".join(lines)


def export_comparison_markdown(comparison_result: dict) -> str:
    """Export the comparison matrices, distributions, domain answers and research gaps as GFM."""
    result = comparison_result if isinstance(comparison_result, dict) else {}
    gap = _resolve_gaps(result)
    title = result.get("title") or "多论文对比分析"
    lines: list[str] = [f"# {_md_cell(title)}", ""]
    ranking_allowed, ranking_warning = _ranking_info(result)
    lines.append("## 概览")
    lines.append("")
    lines.append(f"- **生成时间**：{_md_cell(result.get('generatedAt') or '未报告')}")
    lines.append(f"- **论文数量**：{_md_cell(result.get('documentCount', '未报告'))}")
    if ranking_allowed is True:
        lines.append("- **性能排名许可**：允许（未发现不可比记录；仍需人工复核）")
    elif ranking_allowed is False:
        lines.append("- **性能排名许可**：**禁止直接排名**")
    else:
        lines.append("- **性能排名许可**：未提供")
    if ranking_warning:
        lines.append(f"- **不可比警告**：{_md_cell(ranking_warning)}")
    lines.append("")
    if ranking_allowed is False:
        warning = ranking_warning or "存在不可比或信息不足的性能记录，禁止直接排名。"
        lines.append(f"> ⚠️ **不可比警告（禁止直接排名）**：{_md_cell(warning)}")
        lines.append("")

    # Matrix sections.
    for name in COMPARISON_SHEET_ORDER:
        matrix = _resolve_matrix(result, name)
        columns = _matrix_columns(name, matrix)
        rows = _matrix_rows(matrix)
        matrix_title = matrix.get("title") if isinstance(matrix, dict) else None
        lines.append(f"## {_md_cell(matrix_title or comparison.MATRIX_TITLES.get(name, name))}")
        lines.append("")
        if name == "performance":
            if isinstance(matrix, dict) and "rankingAllowed" in matrix:
                lines.append(
                    f"- 排名许可：`{_md_cell(matrix.get('rankingAllowed'))}`；"
                    f"不可比警告：{_md_cell(matrix.get('rankingWarning') or '无')}"
                )
            counts = matrix.get("comparabilityCounts") if isinstance(matrix, dict) else None
            if counts:
                lines.append("- 可比性统计：" + "；".join(f"`{k}`={v}" for k, v in counts.items()))
            lines.append("")
        table_rows = [
            {key: _matrix_cell_value(row, key, label) for key, label in columns}
            for row in rows
        ]
        lines.append(_md_table(columns, table_rows, empty_text="暂无数据。"))
        lines.append("")

    # Distributions.
    distributions = result.get("distributions") if isinstance(result, dict) else None
    if isinstance(distributions, dict):
        lines.append("## 分布统计")
        lines.append("")
        year_dist = distributions.get("year") or distributions.get("years") or {}
        method_dist = distributions.get("researchMethod") or distributions.get("method") or {}
        sensor_dist = distributions.get("sensorType") or {}
        validation_dist = distributions.get("validation") or {}
        for heading, dist in (
            ("### 年份分布", year_dist),
            ("### 研究方法分布", method_dist),
            ("### 传感器类型分布", sensor_dist),
            ("### 实验验证方式分布", validation_dist),
        ):
            lines.append(heading)
            lines.append("")
            lines.append(_md_distribution_table(dist))
            lines.append("")
        completeness = distributions.get("fieldCompleteness") or {}
        if isinstance(completeness, dict) and completeness.get("documents"):
            lines.append("### 字段完整率 heatmap")
            lines.append("")
            lines.append("| 论文 | 报告 ID | 已报告/字段 | 完整率 |")
            lines.append("| --- | --- | --- | --- |")
            for doc in completeness.get("documents") or []:
                lines.append(
                    "| " + " | ".join([
                        _md_cell(doc.get("title") or doc.get("documentId") or ""),
                        _md_cell(doc.get("reportId") or ""),
                        _md_cell(f"{doc.get('reported', 0)}/{doc.get('total', 0)}"),
                        _md_cell(f"{float(doc.get('rate') or 0) * 100:.1f}%"),
                    ]) + " |"
                )
            lines.append("")
            fields = completeness.get("fields") or []
            rates = completeness.get("rates") or {}
            if fields:
                lines.append("| 字段 | 完整率 | 已报告论文数 |")
                lines.append("| --- | --- | --- |")
                doc_count = completeness.get("docCount") or 0
                for field in fields:
                    key = field.get("key") if isinstance(field, dict) else str(field)
                    label = field.get("label") if isinstance(field, dict) else str(field)
                    rate = float(rates.get(key) or 0)
                    count = int(round(rate * doc_count)) if doc_count else 0
                    lines.append(
                        f"| {_md_cell(label)} | {rate * 100:.1f}% | {count}/{_md_cell(doc_count)} |"
                    )
                lines.append("")

    # Domain answers.
    answers = result.get("domainAnswers") if isinstance(result, dict) else None
    if isinstance(answers, dict) and answers:
        lines.append("## 领域核心问题回答索引")
        lines.append("")
        for key, entry in answers.items():
            if not isinstance(entry, dict):
                continue
            label = entry.get("label") or key
            lines.append(f"### {_md_cell(label)}")
            lines.append("")
            if entry.get("question"):
                lines.append(f"**问题**：{_md_cell(entry.get('question'))}")
                lines.append("")
            lines.append(f"**回答**：{_md_cell(entry.get('answer') or '未报告')}")
            lines.append("")
            lines.append(
                f"**状态**：`{_md_cell(entry.get('status') or 'not_reported_in_selection')}`；"
                f"**证据条数**：{len(entry.get('evidence') or [])}"
            )
            lines.append("")
            evidence = entry.get("evidence") or []
            if evidence:
                lines.append("**证据出处**：")
                for item in evidence[:12]:
                    if isinstance(item, dict):
                        lines.append(f"- {_md_cell(comparison._format_citation(item))}")
                if len(evidence) > 12:
                    lines.append(f"- 其余 {len(evidence) - 12} 条证据见导出明细。")
                lines.append("")

    # Research gaps.
    lines.append("## 研究局限与潜在研究空白")
    lines.append("")
    lines.append(f"> 范围声明：{_md_cell(gap.get('disclaimer') if isinstance(gap, dict) and gap.get('disclaimer') else '证据观察仅基于当前所选论文，不代表整个研究领域不存在。')}")
    lines.append("")
    if isinstance(gap, dict) and (gap.get("authorLimitations") or gap.get("evidenceObservations") or gap.get("aiHypotheses")):
        lines.append("### A. 论文作者明确提出的局限（authorLimitations）")
        lines.append("")
        limitations = gap.get("authorLimitations") or []
        if limitations:
            for item in limitations:
                if not isinstance(item, dict):
                    continue
                text = item.get("text") or item.get("limitation") or item.get("statement") or ""
                source = item.get("source") or (
                    comparison._format_evidence_source(item.get("evidence"))
                    if item.get("evidence") else "未提供原文出处"
                )
                lines.append(f"- **[{_md_cell(item.get('id') or '')}]** {_md_cell(text)}（出处：{_md_cell(source)}）")
        else:
            lines.append("- 当前所选论文未提取到作者明确提出的局限。")
        lines.append("")

        lines.append("### B. 基于当前所选论文的证据观察（evidenceObservations，仅限当前选择）")
        lines.append("")
        observations = gap.get("evidenceObservations") or []
        if observations:
            for item in observations:
                if not isinstance(item, dict):
                    continue
                statement = item.get("statement") or item.get("text") or ""
                scope = item.get("scopeNote") or ""
                kind = item.get("kind") or "statistical_observation"
                lines.append(f"- **[{_md_cell(item.get('id') or '')}]** `{_md_cell(item.get('category') or '')}` · `{_md_cell(kind)}`：{_md_cell(statement)}")
                if scope and scope not in statement:
                    lines.append(f"  - 范围说明：{_md_cell(scope)}")
        else:
            lines.append("- 暂无统计观察。")
        lines.append("")

        lines.append("### C. 待验证研究假设（aiHypotheses，status=hypothesis_to_verify）")
        lines.append("")
        hypotheses = gap.get("aiHypotheses") or []
        if hypotheses:
            for item in hypotheses:
                if not isinstance(item, dict):
                    continue
                lines.append(
                    f"- **[{_md_cell(item.get('id') or '')}]** `{_md_cell(item.get('status') or 'hypothesis_to_verify')}` "
                    f"（来源：`{_md_cell(item.get('source') or 'rule_based')}`）：{_md_cell(item.get('hypothesis') or item.get('text') or '')}"
                )
                if item.get("rationale"):
                    lines.append(f"  - 依据：{_md_cell(item.get('rationale'))}")
                if item.get("derivedFrom"):
                    lines.append(f"  - 关联观察：{_md_cell('；'.join(comparison._to_display(x) for x in item.get('derivedFrom') or []))}")
                if item.get("suggestedValidation"):
                    lines.append(f"  - 验证建议：{_md_cell('；'.join(comparison._to_display(x) for x in item.get('suggestedValidation') or []))}")
        else:
            lines.append("- 暂无待验证假设。")
        lines.append("")
        check = gap.get("forbiddenTermCheck")
        if isinstance(check, dict):
            lines.append(f"- 禁用词校验：{'通过' if check.get('passed') else '未通过'}（清洗 {check.get('cleanedCount', 0)} 处）")
            lines.append("")
    else:
        lines.append("- 尚未生成研究局限与空白分析结果；请先运行研究空白分析或补充论文/证据。")
        lines.append("")

    # Notes.
    notes = result.get("notes") if isinstance(result, dict) else None
    if isinstance(notes, list) and notes:
        lines.append("## 说明与人工复核提示")
        lines.append("")
        for note in notes:
            lines.append(f"- {_md_cell(note)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "export_extraction_xlsx",
    "export_comparison_xlsx",
    "export_extraction_csv",
    "export_comparison_csv",
    "export_extraction_markdown",
    "export_comparison_markdown",
    "sanitize_formula_value",
    "SUMMARY_COLUMNS",
    "DETAIL_COLUMNS",
    "EVIDENCE_COLUMNS",
    "GAP_COLUMNS",
    "NOTE_COLUMNS",
    "COMPARISON_SHEET_NAMES",
    "GAPS_SHEET_NAME",
    "NOTES_SHEET_NAME",
]
