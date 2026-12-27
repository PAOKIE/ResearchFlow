"""Research limitations and gap analysis with strict three-layer separation.

Layers
------
A. ``authorLimitations``
   Limitations explicitly stated by the authors of the selected papers.  Every
   item is bound to a document/evidence citation.
B. ``evidenceObservations``
   Statistical observations derived from the selected papers only (coverage,
   missing engineering metrics, divergence).  These are explicitly labelled as
   statistical observations scoped to the current knowledge-base selection and
   must never be read as "the whole field has no such work".
C. ``aiHypotheses``
   Hypotheses to be verified (``status == "hypothesis_to_verify"``).  They are
   rule-generated from layer B and can optionally be enhanced by an explicitly
   confirmed live completer.  Exaggerated claims are detected and removed.

This module performs no network calls by itself.  A caller-supplied
``completer`` is invoked only when ``confirmed_live is True``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import inspect
import json
import re
from typing import Any, Callable, Iterable

from . import comparison


SCOPE_STATEMENT = (
    "仅针对当前知识库所选论文的统计观察，不代表整个研究领域不存在该类研究、验证或空白。"
)
DISCLAIMER = (
    "证据观察仅基于当前所选论文，不代表整个研究领域不存在相关研究；"
    "AI 假设均标记为待验证（hypothesis_to_verify），不得视为已证实结论或夸大宣称。"
)

STATUS_HYPOTHESIS = "hypothesis_to_verify"

# Exaggerated / unverifiable claims that must not appear in AI hypotheses.
FORBIDDEN_PHRASES: tuple[str, ...] = (
    "全球首次",
    "国际首次",
    "国内首次",
    "世界首次",
    "行业首次",
    "史上首次",
    "绝对创新",
    "绝对首创",
    "绝对领先",
    "全球领先",
    "世界领先",
    "必然发表",
    "必定发表",
    "必发表",
    "保证发表",
    "一定会发表",
    "必然能发表",
    "100%发表",
    "百分之百发表",
    "颠覆性创新",
    "开创性突破",
    "填补空白",
    "填补国内外空白",
    "前所未有",
    "独一无二",
    "全球第一",
    "世界第一",
    "world's first",
    "worlds first",
    "world first",
    "first ever",
    "absolutely novel",
    "absolute innovation",
    "guaranteed publication",
    "will definitely be published",
    "will certainly be published",
    "revolutionary breakthrough",
    "groundbreaking breakthrough",
)

# Regex variants that catch inflected/decorated forms.
_FORBIDDEN_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("首次声称", re.compile(r"(?:全球|国际|国内|世界|行业|史上|人类)?\s*首次")),
    ("绝对化措辞", re.compile(r"绝对(?:创新|首创|领先|第一)")),
    ("必然发表措辞", re.compile(r"(?:必然|必定|一定|保证|肯定)(?:能够?|可以|会)?\s*(?:发表|被接收|命中)")),
    ("填补空白", re.compile(r"填补(?:国内外|国际|国内|行业)?空白")),
    ("world first", re.compile(r"world['’]?s?\s+first|first\s+ever", re.IGNORECASE)),
    (
        "guaranteed publication",
        re.compile(
            r"(?:guaranteed|will\s+definitely\s+be|will\s+certainly\s+be)\s+published",
            re.IGNORECASE,
        ),
    ),
)

_MISSING_MARKERS = {
    comparison.MISSING, comparison.NOT_APPLICABLE, comparison.UNCERTAIN,
    "未报告", "不适用", "不确定", "n/a", "N/A", "", None,
}

_ENGINEERING_FIELDS = (
    ("deploymentPlatform", "部署平台"),
    ("mcu", "MCU 型号"),
    ("parameterCount", "参数量"),
    ("flash", "Flash"),
    ("ram", "RAM"),
    ("inferenceSpeed", "推理速度"),
    ("power", "功耗"),
    ("actuallyDeployed", "是否实际部署"),
)

_COVERAGE_FIELDS = (
    ("crossDeviceValidation", "cross_device_validation_coverage", "跨器件验证"),
    ("onlineUpdate", "online_update_coverage", "在线更新能力"),
    ("actuallyDeployed", "actual_deployment_coverage", "实际部署"),
    ("realBenchExperiment", "real_bench_experiment_coverage", "真实台架实验"),
    ("independentTestSet", "independent_test_set_coverage", "独立测试集"),
    ("crossTimeValidation", "cross_time_validation_coverage", "跨时间验证"),
    ("longTermDrift", "long_term_drift_coverage", "长期漂移报告"),
    ("referenceSamplingOverhead", "reference_sampling_overhead_coverage", "参考采样开销"),
)

# Layer B observation categories.
CATEGORY_COVERAGE = "coverage"
CATEGORY_MISSING_ENGINEERING = "missing_engineering_metrics"
CATEGORY_DIVERGENCE = "divergence"


# ---------------------------------------------------------------------------
# Forbidden claim cleaning / validation
# ---------------------------------------------------------------------------

def validate_forbidden_terms(text: Any) -> list[str]:
    """Return forbidden exaggeration terms found in *text* (empty list = clean)."""
    if not isinstance(text, str) or not text:
        return []
    found: list[str] = []
    lowered = text.lower()
    for phrase in FORBIDDEN_PHRASES:
        if phrase.lower() in lowered and phrase not in found:
            found.append(phrase)
    for label, pattern in _FORBIDDEN_REGEXES:
        if pattern.search(text) and label not in found:
            found.append(label)
    return found


def _clean_punctuation(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*([，。；：！？、,.;:!?])\s*", r"\1", text)
    text = re.sub(r"([，。；：！？、,.;:!?]){2,}", r"\1", text)
    text = re.sub(r"^[，。；：！？、,.;:!?\s]+", "", text)
    text = re.sub(r"(?:[，；、,])?\s*(?:且|并且|而且|并|和|以及|同时)\s*$", "", text)
    text = re.sub(r"[，；、,\s]+$", "", text)
    return text.strip()


def sanitize_hypothesis_text(text: Any) -> str:
    """Remove exaggerated claims from hypothesis text.

    The sanitizer is deterministic, idempotent and never adds new claims.  It
    strips the offending phrase, cleans duplicated punctuation and falls back to
    a cautious neutral wording if the whole string consisted of exaggeration.
    """
    if not isinstance(text, str):
        text = comparison._to_display(text)
    original = text
    cleaned = text
    # Phrase-level replacement first (longest first).
    for phrase in sorted(FORBIDDEN_PHRASES, key=len, reverse=True):
        cleaned = re.sub(re.escape(phrase), "", cleaned, flags=re.IGNORECASE)
    for _label, pattern in _FORBIDDEN_REGEXES:
        cleaned = pattern.sub("", cleaned)
    cleaned = _clean_punctuation(cleaned)
    if cleaned != original:
        if not cleaned or len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", cleaned)) < 4:
            cleaned = "围绕当前所选论文的证据开展进一步验证（待核实）"
    # Final validation loop just in case a replacement produced a new match.
    guard = 0
    while validate_forbidden_terms(cleaned) and guard < 4:
        for phrase in FORBIDDEN_PHRASES:
            cleaned = re.sub(re.escape(phrase), "", cleaned, flags=re.IGNORECASE)
        for _label, pattern in _FORBIDDEN_REGEXES:
            cleaned = pattern.sub("", cleaned)
        cleaned = _clean_punctuation(cleaned)
        guard += 1
    return cleaned


def _sanitize_item_text(value: Any, counter: dict) -> str:
    original = comparison._to_display(value)
    cleaned = sanitize_hypothesis_text(original)
    if cleaned != original:
        counter["cleanedCount"] = counter.get("cleanedCount", 0) + 1
        for term in validate_forbidden_terms(original):
            if term not in counter.setdefault("foundTerms", []):
                counter["foundTerms"].append(term)
    return cleaned


# ---------------------------------------------------------------------------
# Document helpers
# ---------------------------------------------------------------------------

def _looks_normalized(document: Any) -> bool:
    if not isinstance(document, dict):
        return False
    if "fields" not in document or "experiments" not in document:
        return False
    if "raw" not in document:
        return False
    fields = document.get("fields") or []
    return isinstance(fields, list) and all(
        isinstance(item, dict) and "canonical" in item and "status" in item
        for item in fields[:3]
    )


def _normalize_documents(documents: Iterable[Any]) -> tuple[list[dict], list[Any]]:
    normalized: list[dict] = []
    originals: list[Any] = []
    for item in documents or []:
        if not isinstance(item, dict):
            continue
        originals.append(item)
        if _looks_normalized(item):
            normalized.append(item)
        else:
            normalized.append(comparison.normalize_document(item))
    return normalized, originals


def _doc_ref(doc: dict) -> dict:
    return {
        "documentId": doc.get("documentId") or "",
        "reportId": doc.get("reportId") or "",
        "title": doc.get("title") or "",
        "year": doc.get("year"),
    }


def _cell_evidence(doc: dict, cell: dict, field_key: str) -> list[dict]:
    evidence = list(cell.get("evidence") or [])
    if evidence:
        return evidence
    value = cell.get("value")
    if value in (None, "", comparison.MISSING, comparison.NOT_APPLICABLE, comparison.UNCERTAIN):
        return []
    return [{
        "documentId": doc.get("documentId") or "",
        "reportId": doc.get("reportId") or "",
        "title": doc.get("title") or "",
        "year": doc.get("year"),
        "field": field_key,
        "fieldName": comparison.FIELD_LABELS.get(field_key, field_key),
        "pageNumber": None,
        "section": "",
        "quote": comparison._to_display(value),
        "source": "",
        "sourceLabel": f"{doc.get('reportId') or '未关联报告'}（页码未报告）",
    }]


def _dedupe_evidence(items: Iterable[dict]) -> list[dict]:
    seen: set[tuple] = set()
    result: list[dict] = []
    for ev in items or []:
        if not isinstance(ev, dict):
            continue
        key = (
            ev.get("documentId"), ev.get("reportId"), ev.get("pageNumber"),
            ev.get("quote"), ev.get("field"),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(ev)
    return result


_EVIDENCE_DERIVED_FIELDS = {
    "crossDeviceValidation", "crossTimeValidation", "independentTestSet",
    "longTermDrift", "realBenchExperiment", "evidenceRole",
    "referenceSamplingOverhead",
}


def _doc_field_cell(doc: dict, canonical: str) -> dict:
    if canonical in _EVIDENCE_DERIVED_FIELDS:
        indexes = comparison._all_indexes_for_doc(doc)
        cells = comparison._evidence_cells_for_doc(doc, indexes)
        if canonical in cells:
            return cells[canonical]
    indexes = comparison._all_indexes_for_doc(doc)
    return comparison._aggregate_cell(indexes, canonical)


def _reported_cell(cell: dict) -> bool:
    return (
        cell.get("status") == comparison.STATUS_REPORTED
        and cell.get("value") not in _MISSING_MARKERS
    )


# ---------------------------------------------------------------------------
# Layer A: author limitations
# ---------------------------------------------------------------------------

def _build_author_limitations(docs: list[dict]) -> list[dict]:
    items: list[dict] = []
    index = 0
    seen: set[tuple] = set()
    for doc in docs:
        for limitation in comparison._collect_author_limitations(doc):
            text = limitation.get("limitation") or limitation.get("text") or ""
            key = (doc.get("documentId"), comparison._norm_token(text))
            if not text or key in seen:
                continue
            seen.add(key)
            index += 1
            evidence = _dedupe_evidence(limitation.get("evidence") or [])
            if not evidence:
                evidence = [{
                    "documentId": doc.get("documentId") or "",
                    "reportId": doc.get("reportId") or "",
                    "title": doc.get("title") or "",
                    "year": doc.get("year"),
                    "field": "authorLimitations",
                    "fieldName": "作者报告局限",
                    "pageNumber": None,
                    "section": "",
                    "quote": text,
                    "source": "",
                    "sourceLabel": f"{doc.get('reportId') or '未关联报告'}（页码未报告）",
                }]
            items.append({
                "id": f"lim-{index}",
                "text": text,
                "statement": text,
                "limitation": text,
                "documentId": doc.get("documentId") or "",
                "reportId": doc.get("reportId") or "",
                "title": doc.get("title") or "",
                "paper": limitation.get("paper") or comparison._paper_label(doc),
                "evidence": evidence,
                "source": comparison._format_evidence_source(evidence),
                "sourceType": "author_statement",
                "layer": "A",
                "layerKey": "authorLimitations",
                "layerLabel": "A. 论文作者明确提出的局限",
            })
    return items


# ---------------------------------------------------------------------------
# Layer B: evidence observations (statistical, selection-scoped)
# ---------------------------------------------------------------------------

def _scope_note(doc_count: int) -> str:
    return (
        f"仅针对当前知识库所选 {doc_count} 篇论文的统计观察，"
        "不代表整个研究领域不存在该类研究、验证或空白。"
    )


def _coverage_observation(docs: list[dict], canonical: str, metric_key: str,
                          label: str, doc_count: int) -> dict:
    yes_docs: list[dict] = []
    no_docs: list[dict] = []
    unknown_docs: list[dict] = []
    evidence: list[dict] = []
    for doc in docs:
        cell = _doc_field_cell(doc, canonical)
        state = None
        if cell.get("status") == comparison.STATUS_REPORTED and cell.get("value") not in _MISSING_MARKERS:
            if canonical == "referenceSamplingOverhead":
                # A descriptive reported value (e.g. sampling interval) counts
                # as reported coverage; there is no boolean yes/no semantics.
                state = comparison._tristate(cell.get("value"))
                if state is None:
                    state = True
            else:
                state = comparison._tristate(cell.get("value"))
        ref = _doc_ref(doc)
        if state is True:
            yes_docs.append(ref)
            evidence.extend(_cell_evidence(doc, cell, canonical))
        elif state is False:
            no_docs.append(ref)
            evidence.extend(_cell_evidence(doc, cell, canonical))
        else:
            unknown_docs.append(ref)
    total = len(docs)
    yes = len(yes_docs)
    no = len(no_docs)
    unknown = len(unknown_docs)
    reported = yes + no
    coverage = (yes / total) if total else 0.0
    reported_coverage = (yes / reported) if reported else None
    statement = (
        f"基于当前所选 {total} 篇论文的统计观察：明确报告“{label}”为“是”的有 {yes} 篇"
        f"（占所选论文 {coverage * 100:.1f}%），明确为“否”的有 {no} 篇，"
        f"未报告或无法判定的有 {unknown} 篇。{SCOPE_STATEMENT}"
    )
    obs_id = "obs-" + metric_key
    return {
        "id": obs_id,
        "layer": "B",
        "layerKey": "evidenceObservations",
        "kind": "statistical_observation",
        "isStatisticalObservation": True,
        "category": CATEGORY_COVERAGE,
        "metric": metric_key,
        "label": f"{label}覆盖率",
        "statement": statement,
        "value": coverage,
        "coverage": coverage,
        "reportedCoverage": reported_coverage,
        "counts": {"yes": yes, "no": no, "unknown": unknown, "total": total,
                   "reported": reported},
        "documents": {"yes": yes_docs, "no": no_docs, "unknown": unknown_docs},
        "evidence": _dedupe_evidence(evidence),
        "scopeNote": _scope_note(doc_count),
        "dataSource": "current_selection_only",
    }


def _missing_engineering_observation(docs: list[dict], doc_count: int) -> dict:
    total = len(docs)
    missing_by_field: dict[str, dict] = {}
    evidence: list[dict] = []
    missing_parts: list[str] = []
    reported_total = 0
    for canonical, label in _ENGINEERING_FIELDS:
        reported_docs: list[dict] = []
        missing_docs: list[dict] = []
        field_evidence: list[dict] = []
        for doc in docs:
            cell = _doc_field_cell(doc, canonical)
            if _reported_cell(cell):
                reported_docs.append(_doc_ref(doc))
                field_evidence.extend(_cell_evidence(doc, cell, canonical))
            else:
                missing_docs.append(_doc_ref(doc))
        missing = len(missing_docs)
        reported = len(reported_docs)
        reported_total += reported
        missing_by_field[canonical] = {
            "label": label,
            "reported": reported,
            "missing": missing,
            "reportedDocuments": reported_docs,
            "missingDocuments": missing_docs,
            "missingRate": (missing / total) if total else 0.0,
        }
        evidence.extend(field_evidence)
        if missing:
            missing_parts.append(f"{label}缺失 {missing}/{total} 篇")
    total_metrics = len(_ENGINEERING_FIELDS) * total
    total_missing = sum(item["missing"] for item in missing_by_field.values())
    if total == 0:
        statement = (
            "当前未选择任何论文，无法形成工程部署指标缺失情况的统计观察。"
            f"{SCOPE_STATEMENT}"
        )
    elif missing_parts:
        statement = (
            f"基于当前所选 {total} 篇论文的统计观察：工程部署指标报告不完整，"
            + "；".join(missing_parts)
            + f"。工程指标字段整体缺失 {total_missing}/{total_metrics} 项。{SCOPE_STATEMENT}"
        )
    else:
        statement = (
            f"基于当前所选 {total} 篇论文的统计观察：所选论文在已检查的工程部署指标上均有报告。"
            f"{SCOPE_STATEMENT}"
        )
    return {
        "id": "obs-missing-engineering-metrics",
        "layer": "B",
        "layerKey": "evidenceObservations",
        "kind": "statistical_observation",
        "isStatisticalObservation": True,
        "category": CATEGORY_MISSING_ENGINEERING,
        "metric": "missing_engineering_metrics",
        "label": "缺失工程指标",
        "statement": statement,
        "value": (total_missing / total_metrics) if total_metrics else 0.0,
        "missingCount": total_missing,
        "totalMetricSlots": total_metrics,
        "missingByField": missing_by_field,
        "missingMetrics": [
            key for key, value in missing_by_field.items() if value["missing"] > 0
        ],
        "documents": {
            "missingByField": {
                key: value["missingDocuments"] for key, value in missing_by_field.items()
            },
            "reportedByField": {
                key: value["reportedDocuments"] for key, value in missing_by_field.items()
            },
        },
        "evidence": _dedupe_evidence(evidence),
        "scopeNote": _scope_note(doc_count),
        "dataSource": "current_selection_only",
    }


def _divergence_observations(docs: list[dict], doc_count: int,
                             coverage_observations: dict[str, dict]) -> list[dict]:
    observations: list[dict] = []
    # 1. Field-level conflicting statuses.
    conflicting: list[dict] = []
    conflict_evidence: list[dict] = []
    for doc in docs:
        for field in comparison.iter_field_records(doc):
            if field.get("status") == comparison.STATUS_CONFLICTING:
                conflicting.append({
                    "documentId": doc.get("documentId") or "",
                    "reportId": doc.get("reportId") or "",
                    "title": doc.get("title") or "",
                    "field": field.get("canonical") or field.get("rawName") or "",
                    "value": comparison._to_display(field.get("value")),
                })
                conflict_evidence.extend(field.get("evidence") or [])
    if conflicting:
        names = "、".join(sorted({
            comparison.FIELD_LABELS.get(item["field"], item["field"])
            for item in conflicting
        }))
        statement = (
            f"基于当前所选论文的统计观察：存在 {len(conflicting)} 条字段级冲突记录"
            f"（涉及字段：{names}），冲突值分别为："
            + "；".join(
                f"{item['title'] or item['reportId']}·{comparison.FIELD_LABELS.get(item['field'], item['field'])}={item['value']}"
                for item in conflicting[:6]
            )
            + f"。需回到原文核对冲突来源。{SCOPE_STATEMENT}"
        )
        observations.append({
            "id": "obs-divergence-conflicting-fields",
            "layer": "B",
            "layerKey": "evidenceObservations",
            "kind": "statistical_observation",
            "isStatisticalObservation": True,
            "category": CATEGORY_DIVERGENCE,
            "metric": "conflicting_field_records",
            "label": "论文间分歧（字段冲突）",
            "statement": statement,
            "counts": {"conflictingRecords": len(conflicting), "documents": len({
                item["documentId"] or item["reportId"] for item in conflicting
            })},
            "conflicts": conflicting,
            "evidence": _dedupe_evidence(conflict_evidence),
            "scopeNote": _scope_note(doc_count),
            "dataSource": "current_selection_only",
        })

    # 2. Cross-paper divergence on boolean capabilities.
    divergence_found = False
    capability_keys = (
        ("onlineUpdate", "在线更新能力", "online_update"),
        ("crossDeviceValidation", "跨器件验证", "cross_device_validation"),
        ("actuallyDeployed", "是否实际部署", "actual_deployment"),
        ("realBenchExperiment", "真实台架实验", "real_bench_experiment"),
    )
    for canonical, label, metric_prefix in capability_keys:
        yes_docs: list[dict] = []
        no_docs: list[dict] = []
        evidence: list[dict] = []
        for doc in docs:
            cell = _doc_field_cell(doc, canonical)
            if cell.get("status") != comparison.STATUS_REPORTED or cell.get("value") in _MISSING_MARKERS:
                continue
            state = comparison._tristate(cell.get("value"))
            if state is True:
                yes_docs.append(_doc_ref(doc))
                evidence.extend(_cell_evidence(doc, cell, canonical))
            elif state is False:
                no_docs.append(_doc_ref(doc))
                evidence.extend(_cell_evidence(doc, cell, canonical))
        if yes_docs and no_docs:
            divergence_found = True
            statement = (
                f"基于当前所选论文的统计观察：论文之间在“{label}”上存在分歧——"
                f"明确报告“是”的有 {len(yes_docs)} 篇，明确报告“否”的有 {len(no_docs)} 篇。"
                f"该差异可能来自研究场景、实验条件或定义不同，需核对原文判断，不能直接推断整体领域结论。{SCOPE_STATEMENT}"
            )
            observations.append({
                "id": f"obs-divergence-{metric_prefix}",
                "layer": "B",
                "layerKey": "evidenceObservations",
                "kind": "statistical_observation",
                "isStatisticalObservation": True,
                "category": CATEGORY_DIVERGENCE,
                "metric": f"{metric_prefix}_divergence",
                "label": f"论文间分歧（{label}）",
                "statement": statement,
                "counts": {"yes": len(yes_docs), "no": len(no_docs),
                           "total": len(yes_docs) + len(no_docs)},
                "documents": {"yes": yes_docs, "no": no_docs},
                "evidence": _dedupe_evidence(evidence),
                "scopeNote": _scope_note(doc_count),
                "dataSource": "current_selection_only",
            })
    if not observations:
        # Explicitly report absence of observed conflict within this selection.
        doc_refs = [_doc_ref(doc) for doc in docs]
        statement = (
            f"基于当前所选 {len(docs)} 篇论文的统计观察：未发现明确的字段级冲突记录或同一能力上的"
            f"是/否报告分歧；这只是当前所选论文范围内的观察，不代表其他文献中不存在分歧。{SCOPE_STATEMENT}"
        )
        observations.append({
            "id": "obs-divergence-none-detected",
            "layer": "B",
            "layerKey": "evidenceObservations",
            "kind": "statistical_observation",
            "isStatisticalObservation": True,
            "category": CATEGORY_DIVERGENCE,
            "metric": "divergence_none_detected",
            "label": "论文间分歧（未发现明确冲突）",
            "statement": statement,
            "counts": {"divergenceCount": 0, "total": len(docs)},
            "documents": doc_refs,
            "evidence": [],
            "scopeNote": _scope_note(doc_count),
            "dataSource": "current_selection_only",
        })
    return observations


def _build_evidence_observations(docs: list[dict]) -> tuple[list[dict], dict[str, dict]]:
    doc_count = len(docs)
    observations: list[dict] = []
    coverage_map: dict[str, dict] = {}
    for canonical, metric_key, label in _COVERAGE_FIELDS:
        obs = _coverage_observation(docs, canonical, metric_key, label, doc_count)
        coverage_map[metric_key] = obs
        observations.append(obs)
    observations.append(_missing_engineering_observation(docs, doc_count))
    observations.extend(_divergence_observations(docs, doc_count, coverage_map))
    for obs in observations:
        obs.setdefault("type", "statistical_observation")
        obs.setdefault("evidenceType", "statistical_observation")
    return observations, coverage_map


# ---------------------------------------------------------------------------
# Layer C: hypotheses to verify
# ---------------------------------------------------------------------------

def _observation_evidence(obs_list: list[dict]) -> list[dict]:
    evidence: list[dict] = []
    for obs in obs_list:
        evidence.extend(obs.get("evidence") or [])
    return _dedupe_evidence(evidence)


def _make_hypothesis(index: int, text: str, *, rationale: str,
                     derived_obs: list[dict], source: str,
                     suggestions: list[str] | None,
                     cleaning: dict) -> dict:
    obs_ids = [obs["id"] for obs in derived_obs]
    evidence = _observation_evidence(derived_obs)
    if not evidence:
        # Bind to document references carried by observations when no quote exists.
        for obs in derived_obs:
            docs = obs.get("documents")
            refs: list[Any] = []
            if isinstance(docs, list):
                refs = docs
            elif isinstance(docs, dict):
                for value in docs.values():
                    if isinstance(value, list):
                        for ref in value:
                            if isinstance(ref, dict) and ref not in refs:
                                refs.append(ref)
            for ref in refs:
                if isinstance(ref, dict):
                    item = {
                        "documentId": ref.get("documentId") or "",
                        "reportId": ref.get("reportId") or "",
                        "title": ref.get("title") or "",
                        "field": obs.get("metric") or "",
                        "pageNumber": None,
                        "quote": "",
                        "source": "",
                        "sourceLabel": f"{ref.get('reportId') or '未关联报告'}（统计观察引用）",
                    }
                    if item not in evidence:
                        evidence.append(item)
    clean_text = _sanitize_item_text(text, cleaning)
    clean_rationale = _sanitize_item_text(rationale, cleaning)
    clean_suggestions = [
        _sanitize_item_text(item, cleaning) for item in (suggestions or [])
    ]
    hypothesis = {
        "id": f"hyp-{index}",
        "text": clean_text,
        "statement": clean_text,
        "hypothesis": clean_text,
        "status": STATUS_HYPOTHESIS,
        "kind": STATUS_HYPOTHESIS,
        "statusLabel": "待验证假设",
        "layer": "C",
        "layerKey": "aiHypotheses",
        "layerLabel": "C. 待验证研究假设",
        "rationale": clean_rationale,
        "derivedFrom": obs_ids,
        "basedOnObservations": obs_ids,
        "evidence": evidence,
        "evidenceRefs": [
            {"type": "observation", "id": obs_id} for obs_id in obs_ids
        ],
        "suggestedValidation": clean_suggestions,
        "source": source,
        "requiresHumanVerification": True,
        "confidence": "待验证（非结论）",
        "isHypothesis": True,
    }
    return hypothesis


def _rule_based_hypotheses(observations: list[dict], coverage_map: dict[str, dict],
                           cleaning: dict) -> list[dict]:
    by_metric = {obs.get("metric"): obs for obs in observations}
    by_id = {obs.get("id"): obs for obs in observations}
    generated: list[dict] = []

    def add(text: str, rationale: str, obs: list[dict], suggestions: list[str]) -> None:
        if not obs:
            return
        cleaned_key = sanitize_hypothesis_text(text)
        if any(item["text"] == cleaned_key for item in generated):
            return
        generated.append(_make_hypothesis(
            len(generated) + 1, text, rationale=rationale, derived_obs=obs,
            source="rule_based", suggestions=suggestions, cleaning=cleaning,
        ))

    cross_obs = coverage_map.get("cross_device_validation_coverage")
    if cross_obs:
        counts = cross_obs["counts"]
        if counts["yes"] < counts["total"]:
            add(
                "在更多器件样本与批次上系统验证补偿模型的跨器件泛化能力，报告留一器件或跨批次测试结果及失效边界。",
                f"当前所选 {counts['total']} 篇论文中仅 {counts['yes']} 篇明确报告跨器件验证，"
                f"{counts['unknown']} 篇未报告或无法判定。",
                [cross_obs],
                ["设计跨器件留出验证并报告器件数量与差异", "核对传感器批次、量程与个体一致性"],
            )

    online_obs = coverage_map.get("online_update_coverage")
    if online_obs:
        counts = online_obs["counts"]
        if counts["yes"] < counts["total"]:
            add(
                "验证部署后在线更新在参考采样与嵌入式资源受限条件下的长期稳定性，并设置离线基线对照与失败回退策略。",
                f"当前所选 {counts['total']} 篇论文中仅 {counts['yes']} 篇明确报告在线更新能力，"
                f"明确为否 {counts['no']} 篇，未报告或无法判定 {counts['unknown']} 篇。",
                [online_obs],
                ["对比离线标定与部署后在线校准的长期漂移", "记录在线更新失败或发散时的回退条件"],
            )

    missing_obs = by_metric.get("missing_engineering_metrics")
    if missing_obs:
        missing_fields = missing_obs.get("missingMetrics") or []
        if missing_fields:
            labels = [
                missing_obs["missingByField"][key]["label"]
                for key in missing_fields
                if key in (missing_obs.get("missingByField") or {})
            ]
            add(
                "在目标 MCU 上实测模型参数量、Flash、RAM、推理时延与功耗，并报告测量条件与编译配置，以评估工程可部署性。",
                f"当前所选论文中仍有工程指标未报告（{'、'.join(labels) or '部分工程指标'}），"
                f"共 {missing_obs['missingCount']}/{missing_obs['totalMetricSlots']} 个工程指标字段缺失。",
                [missing_obs],
                ["在目标 MCU 开发板上测量资源占用与功耗", "统一报告编译器、优化等级与输入维度"],
            )

    deploy_obs = coverage_map.get("actual_deployment_coverage")
    if deploy_obs:
        counts = deploy_obs["counts"]
        if counts["yes"] < counts["total"]:
            add(
                "将离线标定与补偿方法推进到真实部署环境，比较部署前后漂移特性与在线更新收益，并报告长期运行数据。",
                f"当前所选 {counts['total']} 篇论文中明确实际部署的有 {counts['yes']} 篇，"
                f"明确未部署 {counts['no']} 篇，未报告或无法判定 {counts['unknown']} 篇。",
                [deploy_obs],
                ["开展真实工况长期挂机测试", "报告部署平台、工作时长与环境条件"],
            )

    ref_obs = coverage_map.get("reference_sampling_overhead_coverage")
    if ref_obs:
        counts = ref_obs["counts"]
        if counts["yes"] < counts["total"]:
            add(
                "评估参考采样开销（参考源成本、采样点数与频率）对漂移跟踪精度和在线更新收益的影响，并提出预算控制方案。",
                f"当前所选 {counts['total']} 篇论文中仅 {counts['yes']} 篇明确报告参考采样开销，"
                f"{counts['unknown']} 篇未报告或无法判定。",
                [ref_obs],
                ["报告参考采样点数、频率与参考源精度", "比较不同采样预算下的漂移补偿误差"],
            )

    bench_obs = coverage_map.get("real_bench_experiment_coverage")
    if bench_obs:
        counts = bench_obs["counts"]
        if counts["yes"] < counts["total"]:
            add(
                "补充真实台架实验并与仿真结果对照，量化仿真到实物的性能差异及温漂/迟滞等非理想因素影响。",
                f"当前所选 {counts['total']} 篇论文中明确真实台架实验的有 {counts['yes']} 篇，"
                f"明确为非台架/仿真 {counts['no']} 篇，未报告或无法判定 {counts['unknown']} 篇。",
                [bench_obs],
                ["搭建真实台架并与仿真数据对照", "报告温箱、压力源与参考传感器不确定度"],
            )

    independent_obs = coverage_map.get("independent_test_set_coverage")
    if independent_obs:
        counts = independent_obs["counts"]
        if counts["yes"] < counts["total"]:
            add(
                "在独立测试集上复核模型性能并报告数据划分方式，检验所选论文报告指标的泛化性与可复现性。",
                f"当前所选 {counts['total']} 篇论文中仅 {counts['yes']} 篇明确报告独立测试集，"
                f"{counts['unknown']} 篇未报告或无法判定。",
                [independent_obs],
                ["明确训练/验证/测试集划分", "报告独立测试集的条件覆盖范围"],
            )

    divergence_obs = [
        obs for obs in observations if obs.get("category") == CATEGORY_DIVERGENCE
        and obs.get("metric") != "divergence_none_detected"
    ]
    if divergence_obs:
        labels = "、".join(obs.get("label") or obs.get("metric") for obs in divergence_obs)
        add(
            "针对所选论文在关键能力与字段报告上的差异，建立统一术语、对照实验与报告规范，核实分歧来源。",
            f"统计观察到的分歧包括：{labels}；需结合原文确认差异来自工况、定义还是实验设计。",
            divergence_obs,
            ["统一字段定义与实验条件记录模板", "针对分歧点开展对照复现实验"],
        )

    if not generated and observations:
        add(
            "围绕当前所选论文报告的指标与条件开展独立复现与外部有效性验证，并扩展未覆盖的工况范围。",
            f"基于当前所选 {len(observations)} 条证据观察生成的一般性验证方向（待验证假设）。",
            observations[:3],
            ["独立复现关键实验", "扩展温度、压力与器件样本范围"],
        )
    return generated


def _parse_live_output(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        for key in ("hypotheses", "researchHypotheses", "research_hypotheses", "items", "results"):
            if key in raw:
                return _parse_live_output(raw[key])
        text = comparison._pick_value(raw, ("hypothesis", "text", "statement", "content"))
        if text:
            return [raw]
        return []
    if isinstance(raw, (list, tuple)):
        items: list[Any] = []
        for item in raw:
            items.extend(_parse_live_output(item))
        return items
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
            text = re.sub(r"\s*```$", "", text).strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, (dict, list)):
                return _parse_live_output(parsed)
        except (ValueError, TypeError):
            pass
        items = []
        for line in text.splitlines():
            line = line.strip()
            line = re.sub(r"^[-*•\d]+[.)、:\s]+", "", line).strip()
            if line:
                items.append(line)
        return items
    return [raw]


def _call_completer(completer: Callable, context: dict) -> Any:
    """Call the injected completer with a string prompt or dict depending on signature."""
    prompt_text = _build_live_prompt(context)
    try:
        sig = inspect.signature(completer)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        params = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                          inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(params) == 1:
            name = params[0].name.lower()
            if name in ("context", "payload", "data", "request", "state", "input"):
                try:
                    return completer(context)
                except Exception:  # noqa: BLE001
                    return completer(prompt_text)
            return completer(prompt_text)
        if len(params) >= 2:
            return completer(prompt_text, context)
        # Keyword-only signatures: pass named values when possible.
        kwargs = {}
        possible = True
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD:
                continue
            if param.name in context:
                kwargs[param.name] = context[param.name]
            elif param.name in ("prompt", "user_content", "text"):
                kwargs[param.name] = prompt_text
            elif param.default is inspect.Parameter.empty:
                possible = False
                break
        if possible and kwargs:
            return completer(**kwargs)
    return completer(prompt_text)


def _build_live_prompt(context: dict) -> str:
    safe_context = {
        "task": "基于当前所选论文的证据观察生成待验证研究假设（hypothesis_to_verify）",
        "scope": SCOPE_STATEMENT,
        "constraints": [
            "只返回待验证假设，不得声称已证实结论",
            "禁止夸大措辞与绝对化表述",
            "不得虚构文献、页码或引文",
        ],
        "forbiddenTerms": list(FORBIDDEN_PHRASES[:8]),
        "documents": context.get("documents") or [],
        "authorLimitations": context.get("authorLimitations") or [],
        "evidenceObservations": context.get("evidenceObservations") or [],
    }
    return json.dumps(safe_context, ensure_ascii=False)


def _live_hypotheses(completer: Callable, docs: list[dict],
                     author_limitations: list[dict],
                     observations: list[dict], cleaning: dict) -> tuple[list[dict], dict]:
    context = {
        "documents": [_doc_ref(doc) for doc in docs],
        "authorLimitations": author_limitations,
        "evidenceObservations": observations,
        "scope": SCOPE_STATEMENT,
    }
    try:
        raw = _call_completer(completer, context)
    except Exception as error:  # noqa: BLE001 - never break analytical output
        return [], {
            "requested": True, "used": False, "confirmedLive": True,
            "reason": "completer_error",
            "error": type(error).__name__,
        }
    items = _parse_live_output(raw)
    generated: list[dict] = []
    observation_subset = observations[:4] or observations
    for item in items:
        text = ""
        rationale = ""
        suggestions: list[str] = []
        if isinstance(item, dict):
            text = comparison._to_display(comparison._pick_value(
                item, ("hypothesis", "text", "statement", "content", "description")
            ))
            rationale = comparison._to_display(comparison._pick_value(
                item, ("rationale", "reason", "basis", "explanation")
            ))
            raw_suggestions = comparison._pick_value(item, ("suggestedValidation", "validation", "checks"))
            if isinstance(raw_suggestions, list):
                suggestions = [comparison._to_display(x) for x in raw_suggestions if comparison._to_display(x)]
        else:
            text = comparison._to_display(item)
        if not text.strip():
            continue
        clean_text = sanitize_hypothesis_text(text)
        if not clean_text:
            continue
        if any(existing["text"] == clean_text for existing in generated):
            continue
        if not rationale.strip():
            rationale = "由显式确认的 live completer 基于当前所选论文观察生成，需人工核实证据支持。"
        hyp = _make_hypothesis(
            len(generated) + 1, text, rationale=rationale,
            derived_obs=observation_subset, source="live_completer",
            suggestions=suggestions or ["人工核对证据、实验条件与可复现性"],
            cleaning=cleaning,
        )
        # Ensure live output never escapes the status constraint.
        hyp["status"] = STATUS_HYPOTHESIS
        hyp["kind"] = STATUS_HYPOTHESIS
        hyp["confirmedLive"] = True
        generated.append(hyp)
    return generated, {
        "requested": True, "used": bool(generated), "confirmedLive": True,
        "reason": "ok" if generated else "no_hypotheses_returned",
        "returnedCount": len(items),
        "acceptedCount": len(generated),
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def analyze_research_gaps(documents: list[dict], matrices: dict | None = None, *,
                          completer=None, confirmed_live: bool = False) -> dict:
    """Separate author limitations, evidence observations and AI hypotheses.

    Parameters
    ----------
    documents:
        Structured extraction documents (same accepted format as
        :func:`comparison.run_comparison`).
    matrices:
        Optional comparison matrices returned by ``run_comparison``.  When
        omitted, matrices are computed from ``documents`` for consistency of
        evidence fields (never used to fabricate missing data).
    completer:
        Optional callable for live hypothesis enhancement.  It is invoked only
        when ``confirmed_live is True``; otherwise it is ignored and no external
        request is made.
    confirmed_live:
        Explicit confirmation flag required before calling ``completer``.
    """
    if documents is None:
        documents = []
    if not isinstance(documents, (list, tuple)):
        raise TypeError("documents 必须为 list[dict]")
    docs, originals = _normalize_documents(documents)

    if matrices is None:
        try:
            if originals and all(_looks_normalized(item) for item in originals):
                raw_for_run = []
                for item in originals:
                    raw_doc = item.get("raw") if isinstance(item.get("raw"), dict) else None
                    raw_for_run.append(raw_doc if raw_doc is not None else {})
                matrices = comparison.run_comparison(raw_for_run)["matrices"]
            else:
                matrices = comparison.run_comparison(originals)["matrices"]
        except Exception:  # noqa: BLE001 - matrices are optional for gap analysis
            matrices = {}

    author_limitations = _build_author_limitations(docs)
    observations, coverage_map = _build_evidence_observations(docs)
    cleaning = {"cleanedCount": 0, "foundTerms": []}
    hypotheses = _rule_based_hypotheses(observations, coverage_map, cleaning)

    live_info = {
        "requested": completer is not None,
        "used": False,
        "confirmedLive": bool(confirmed_live is True),
        "reason": "not_requested" if completer is None else (
            "confirmed_live_required" if confirmed_live is not True else "ready"
        ),
    }
    if completer is not None:
        if not callable(completer):
            live_info.update({"reason": "completer_not_callable"})
        elif confirmed_live is True:
            live_hypotheses, live_info = _live_hypotheses(
                completer, docs, author_limitations, observations, cleaning,
            )
            if live_hypotheses:
                # Re-number to keep ids unique and deterministic.
                for hypothesis in live_hypotheses:
                    hypothesis["id"] = f"hyp-{len(hypotheses) + 1}"
                    hypotheses.append(hypothesis)
        else:
            # Explicitly do not call the completer without confirmation.
            live_info = {
                "requested": True,
                "used": False,
                "confirmedLive": False,
                "reason": "confirmed_live_required",
                "note": "未提供 confirmed_live=True，已跳过 live completer，未发起任何外部请求。",
            }

    # Final safety pass over hypothesis generated text fields.
    for hypothesis in hypotheses:
        for key in ("text", "statement", "hypothesis", "rationale"):
            hypothesis[key] = sanitize_hypothesis_text(hypothesis.get(key) or "")
        hypothesis["suggestedValidation"] = [
            sanitize_hypothesis_text(item) for item in hypothesis.get("suggestedValidation") or []
        ]
        hypothesis["status"] = STATUS_HYPOTHESIS
        hypothesis["kind"] = STATUS_HYPOTHESIS
        hypothesis["requiresHumanVerification"] = True

    # Validate forbidden terms in all generated hypothesis prose (excluding
    # verbatim evidence quotes, which are source data).
    remaining_terms: list[str] = []
    for hypothesis in hypotheses:
        for key in ("text", "statement", "hypothesis", "rationale"):
            remaining_terms.extend(validate_forbidden_terms(hypothesis.get(key) or ""))
        for item in hypothesis.get("suggestedValidation") or []:
            remaining_terms.extend(validate_forbidden_terms(item))
    remaining_terms = list(dict.fromkeys(remaining_terms))
    forbidden_check = {
        "passed": not remaining_terms,
        "foundTerms": remaining_terms,
        "cleanedCount": cleaning.get("cleanedCount", 0),
        "bannedTerms": list(FORBIDDEN_PHRASES),
        "scanScope": "aiHypotheses generated text (verbatim source evidence quotes are excluded)",
    }

    layer_meta = {
        "A": {
            "key": "authorLimitations",
            "label": "A. 论文作者明确提出的局限",
            "count": len(author_limitations),
            "description": "仅收录论文作者明确报告/标注的局限，绑定原文证据引用。",
        },
        "B": {
            "key": "evidenceObservations",
            "label": "B. 基于当前所选多论文证据的统计观察",
            "count": len(observations),
            "description": "覆盖率、缺失工程指标与论文间分歧等统计观察；仅针对当前知识库所选论文。",
            "scopeNote": SCOPE_STATEMENT,
        },
        "C": {
            "key": "aiHypotheses",
            "label": "C. 待验证研究假设",
            "count": len(hypotheses),
            "description": "基于 B 生成的待验证假设，status 恒为 hypothesis_to_verify，禁止夸大措辞。",
        },
    }

    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "documentCount": len(docs),
        "authorLimitations": author_limitations,
        "evidenceObservations": observations,
        "aiHypotheses": hypotheses,
        "layers": layer_meta,
        "layersSeparated": True,
        "scope": {
            "knowledgeBaseOnly": True,
            "documentCount": len(docs),
            "documentIds": [
                doc.get("documentId") or doc.get("reportId") or "" for doc in docs
            ],
            "statement": SCOPE_STATEMENT,
        },
        "disclaimer": DISCLAIMER,
        "scopeNote": SCOPE_STATEMENT,
        "liveEnhancement": live_info,
        "forbiddenTermCheck": forbidden_check,
        "summary": {
            "authorLimitationCount": len(author_limitations),
            "evidenceObservationCount": len(observations),
            "hypothesisCount": len(hypotheses),
            "ruleBasedHypothesisCount": sum(
                1 for item in hypotheses if item.get("source") == "rule_based"
            ),
            "liveHypothesisCount": sum(
                1 for item in hypotheses if item.get("source") == "live_completer"
            ),
            "forbiddenTermCheckPassed": forbidden_check["passed"],
            "liveUsed": bool(live_info.get("used")),
        },
        # Friendly aliases used by some report/export consumers.
        "observations": observations,
        "hypotheses": hypotheses,
        "limitations": author_limitations,
        "layerOrder": ["authorLimitations", "evidenceObservations", "aiHypotheses"],
        "matrixCount": len(matrices or {}),
    }


__all__ = [
    "analyze_research_gaps",
    "sanitize_hypothesis_text",
    "validate_forbidden_terms",
    "FORBIDDEN_PHRASES",
    "STATUS_HYPOTHESIS",
    "SCOPE_STATEMENT",
    "DISCLAIMER",
]


# Common aliases for callers/tests that use slightly different naming.
clean_hypothesis_text = sanitize_hypothesis_text
check_forbidden_terms = validate_forbidden_terms
