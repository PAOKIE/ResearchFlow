#!/usr/bin/env python3
"""P3 field-extraction evaluator.

Metrics:
- Field Precision / Recall / F1 (reported fields; value must match)
- Condition association accuracy (method / experiment / test-set / variant terms)
- Missing-field detection rate (5-state missing expression)
- Fabricated field count (unmapped fields or concrete values on missing/conflict fields)
- Strict provenance labels: predictionSource must be rule / mock / live / human

Usage:
    .venv-p2/bin/python evaluation/p3/evaluate_extraction.py --predictions <file.json>
    .venv-p2/bin/python evaluation/p3/evaluate_extraction.py            # awaiting status
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import p3_common as C  # noqa: E402


def _provenance(preds: dict) -> dict:
    source = preds["predictionSource"]
    fields = [f for d in preds["documents"].values() for f in d["fields"]]
    human_verified = 0
    auto_verified = 0
    for field in fields:
        status = field.get("verificationStatus")
        if status not in ("verified", "approved", "confirmed"):
            continue
        if C._is_human_reviewer(field.get("verifiedBy")):
            human_verified += 1
        else:
            auto_verified += 1
    return {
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


def evaluate(gt: dict, preds: dict) -> dict:
    source = preds["predictionSource"]
    total_docs = len(gt.get("documents") or [])
    has_any = bool(preds.get("documents") or preds.get("comparisons"))
    if not has_any:
        return {
            "evaluator": "evaluate_extraction",
            "status": "awaiting_predictions",
            "predictionSource": _provenance(preds),
            "metrics": {
                "fieldPrecision": C.rate(0, 0, note="无预测结果，等待 B/C/D 提取服务或 predictions JSON"),
                "fieldRecall": C.rate(0, 0, note="无预测结果"),
                "fieldF1": C.rate(0, 0, note="无预测结果"),
                "conditionAssociationAccuracy": C.rate(0, 0, note="无预测结果"),
                "missingFieldDetectionRate": C.rate(0, 0, note="无预测结果"),
                "missingTypeDetectionRate": C.rate(0, 0, note="无预测结果"),
                "uncertainConflictDetectionRate": C.rate(0, 0, note="无预测结果"),
                "fabricatedFieldCount": {"value": None, "note": "无预测结果"},
            },
            "counts": {"documents": total_docs, "predictedDocuments": 0},
            "documents": [],
            "warnings": ["no predictions supplied; metrics are null"],
        }

    tp = fp = fn = 0
    fabricated_details: list[dict] = []
    missing_strict = missing_den = 0
    missing_type_ok = missing_type_den = 0
    uncertain_ok = uncertain_den = 0
    cond_ok = cond_den = 0
    cond_misses: list[dict] = []
    doc_rows: list[dict] = []
    unpredicted_gt_docs: list[str] = []
    unknown_pred_docs: list[str] = []
    known_docs = {d["filename"] for d in gt.get("documents") or []}
    for doc_key in preds["documents"]:
        if doc_key not in known_docs:
            unknown_pred_docs.append(doc_key)

    for gt_doc in gt.get("documents") or []:
        doc_name = gt_doc["filename"]
        doc_pred = preds["documents"].get(doc_name)
        pred_fields = doc_pred["fields"] if doc_pred else []
        if doc_pred is None:
            unpredicted_gt_docs.append(doc_name)
        matched_by_gt: dict[str, list[tuple[dict, str]]] = {}
        field_rows: list[dict] = []
        pred_to_gt: list[tuple[dict | None, str]] = []

        for idx, pred in enumerate(pred_fields):
            gf, kind = C.match_prediction_field(pred, gt_doc)
            pred_to_gt.append((gf, kind))
            if gf is not None:
                matched_by_gt.setdefault(gf["fieldId"], []).append((pred, kind))

        for idx, pred in enumerate(pred_fields):
            gf, kind = pred_to_gt[idx]
            concrete = C.prediction_claims_concrete(pred)
            row = {
                "predictedFieldKey": pred.get("fieldKey"),
                "matchedFieldKey": gf.get("fieldKey") if gf else None,
                "matchKind": kind,
                "value": pred.get("valueText"),
                "numericValue": pred.get("numericValue"),
                "unit": pred.get("unit"),
                "page": pred.get("page"),
                "status": pred.get("extractionStatus"),
                "claimsConcrete": concrete,
                "gtStatus": gf.get("extractionStatus") if gf else None,
                "valueCorrect": None,
                "outcome": None,
            }
            if gf is None:
                if concrete:
                    fp += 1
                    fabricated_details.append({
                        "document": doc_name, "fieldKey": pred.get("fieldKey"),
                        "reason": "unmapped_field", "value": pred.get("valueText"),
                    })
                    row["outcome"] = "false_positive_unmapped"
                else:
                    row["outcome"] = "ignored_non_source_statement"
                field_rows.append(row)
                continue
            if gf["extractionStatus"] == "reported":
                if not concrete:
                    row["outcome"] = "missed_not_concrete"
                    field_rows.append(row)
                    continue
                ok, reason = C.field_value_matches(pred, gf)
                row["valueCorrect"] = ok
                row["valueMatchReason"] = reason
                if ok:
                    tp += 1
                    row["outcome"] = "true_positive"
                else:
                    fp += 1
                    row["outcome"] = "false_positive_wrong_value"
                # Condition association is measured independently of value correctness.
                if gf.get("requiredConditionTerms"):
                    cond_den += 1
                    cond_ok_flag, missing_terms = C.condition_terms_satisfied(pred, gf)
                    if cond_ok_flag:
                        cond_ok += 1
                    else:
                        cond_misses.append({
                            "document": doc_name, "fieldKey": gf.get("fieldKey"),
                            "requiredTerms": gf.get("requiredConditionTerms"),
                            "missingTerms": missing_terms,
                            "predictedCondition": pred.get("experimentCondition"),
                            "predictedExperimentId": pred.get("experimentId"),
                            "predictedMethod": pred.get("method"),
                        })
                field_rows.append(row)
            else:
                if concrete:
                    fp += 1
                    fabricated_details.append({
                        "document": doc_name, "fieldKey": pred.get("fieldKey"),
                        "gtFieldKey": gf.get("fieldKey"),
                        "gtStatus": gf["extractionStatus"],
                        "reason": f"concrete_value_for_{gf['extractionStatus']}",
                        "value": pred.get("valueText"),
                    })
                    row["outcome"] = f"false_positive_on_{gf['extractionStatus']}"
                else:
                    row["outcome"] = f"non_concrete_statement_on_{gf['extractionStatus']}"
                field_rows.append(row)

        # --- FN: reported GT fields without a correct concrete prediction ---
        correct_gt_ids = set()
        for idx, pred in enumerate(pred_fields):
            gf, _ = pred_to_gt[idx]
            if gf is not None and gf["extractionStatus"] == "reported" and C.prediction_claims_concrete(pred):
                ok, _ = C.field_value_matches(pred, gf)
                if ok:
                    correct_gt_ids.add(gf["fieldId"])
        for gf in gt_doc["fields"]:
            if gf["extractionStatus"] == "reported" and gf["fieldId"] not in correct_gt_ids:
                fn += 1

        # --- missing / uncertain / conflict detection ---
        missing_row_details = []
        for gf in gt_doc["fields"]:
            status = gf["extractionStatus"]
            if status == "reported":
                continue
            matches = matched_by_gt.get(gf["fieldId"]) or []
            concrete = any(C.prediction_claims_concrete(p) for p, _ in matches)
            strict_ok = False
            type_ok = False
            if status in ("not_reported", "not_applicable"):
                strict_ok = any(p["extractionStatus"] == status for p, _ in matches)
                type_ok = (
                    any(p["extractionStatus"] in ("not_reported", "not_applicable") for p, _ in matches)
                    and not concrete
                )
            elif status == "uncertain":
                strict_ok = any(p["extractionStatus"] == "uncertain" for p, _ in matches)
                if not matches and doc_pred is not None and doc_pred.get("needsOcr") and not concrete:
                    strict_ok = True
                type_ok = strict_ok
            elif status == "conflicting":
                strict_ok = any(
                    p["extractionStatus"] == "conflicting" or bool(p.get("conflict"))
                    for p, _ in matches
                )
                if not matches and doc_pred is not None and doc_pred.get("conflicts"):
                    strict_ok = True
                type_ok = strict_ok
            missing_den += 1
            if strict_ok:
                missing_strict += 1
            if status in ("not_reported", "not_applicable"):
                missing_type_den += 1
                if type_ok:
                    missing_type_ok += 1
            elif status in ("uncertain", "conflicting"):
                uncertain_den += 1
                if strict_ok:
                    uncertain_ok += 1
            missing_row_details.append({
                "fieldKey": gf.get("fieldKey"),
                "expectedStatus": status,
                "recognizedStrict": bool(strict_ok),
                "recognizedMissingType": bool(type_ok),
                "fabricatedConcrete": bool(concrete),
                "predictionStatus": [p["extractionStatus"] for p, _ in matches],
            })

        doc_rows.append({
            "document": doc_name,
            "predicted": doc_pred is not None,
            "fieldCount": len(gt_doc["fields"]),
            "expectedReported": sum(1 for f in gt_doc["fields"] if f["extractionStatus"] == "reported"),
            "predictedFields": len(pred_fields),
            "truePositive": sum(1 for r in field_rows if r["outcome"] == "true_positive"),
            "falsePositive": sum(1 for r in field_rows if str(r["outcome"]).startswith("false_positive")),
            "missingStates": missing_row_details,
            "fields": field_rows,
        })

    precision = tp / (tp + fp) if (tp + fp) else None
    recall = tp / (tp + fn) if (tp + fn) else None
    f1 = (2 * tp / (2 * tp + fp + fn)) if (2 * tp + fp + fn) else None
    metrics = {
        "fieldPrecision": {
            "value": round(precision, 6) if precision is not None else None,
            "numerator": tp, "denominator": tp + fp,
            "note": "分母 = 实际抽取并声称有值的预测字段数（含错误值/未映射/对缺失字段的虚构值）",
        },
        "fieldRecall": {
            "value": round(recall, 6) if recall is not None else None,
            "numerator": tp, "denominator": tp + fn,
            "note": "分母 = 标准答案中 extractionStatus=reported 的字段总数",
        },
        "fieldF1": {
            "value": round(f1, 6) if f1 is not None else None,
            "numerator": 2 * tp, "denominator": 2 * tp + fp + fn,
        },
        "conditionAssociationAccuracy": C.rate(
            cond_ok, cond_den,
            note="在已匹配且带条件要求的字段中，预测条件/实验ID/方法覆盖全部 requiredConditionTerms 的比例",
        ),
        "missingFieldDetectionRate": C.rate(
            missing_strict, missing_den,
            note="全部非 reported 状态（not_reported/not_applicable/uncertain/conflicting）被正确识别为对应状态的严格比例",
        ),
        "missingTypeDetectionRate": C.rate(
            missing_type_ok, missing_type_den,
            note="not_reported/not_applicable 缺失字段被识别为缺失型状态且未编造具体数值的比例",
        ),
        "uncertainConflictDetectionRate": C.rate(
            uncertain_ok, uncertain_den,
            note="uncertain/conflicting 字段被正确标记（含 needsOcr/conflict 标志）的比例",
        ),
        "fabricatedFieldCount": {
            "value": len(fabricated_details),
            "details": fabricated_details[:50],
            "note": "未映射到标准答案的预测字段 + 对 not_reported/not_applicable/uncertain/conflicting 字段编造具体值",
        },
    }
    warnings = []
    if not source["valid"]:
        warnings.append(f"predictionSource invalid/unlabeled: {source['type']} ({source['note']})")
    if source["type"] == "mock":
        warnings.append("predictionSource=mock：仅用于评测框架自检，禁止作为真实系统性能")
    if unpredicted_gt_docs:
        warnings.append(f"{len(unpredicted_gt_docs)} ground-truth documents have no predictions")
    if unknown_pred_docs:
        warnings.append(f"predictions contain unknown documents: {unknown_pred_docs}")
    return {
        "evaluator": "evaluate_extraction",
        "status": "ok",
        "predictionSource": _provenance(preds),
        "metrics": metrics,
        "counts": {
            "documents": total_docs,
            "predictedDocuments": len(preds["documents"]),
            "truePositive": tp, "falsePositive": fp, "falseNegative": fn,
            "fabricatedFields": len(fabricated_details),
            "conditionChecks": cond_den,
            "missingChecks": missing_den,
            "predictedFieldsTotal": sum(len(d["fields"]) for d in preds["documents"].values()),
        },
        "conditionMisses": cond_misses[:50],
        "documents": doc_rows,
        "warnings": warnings,
    }

def run(predictions_path: Path | None, *, gt_path: Path | None = None) -> dict:
    gt = C.load_ground_truth(gt_path)
    if predictions_path is None:
        payload = {}
    else:
        payload = C.read_json(predictions_path)
    preds = C.normalize_predictions(payload, gt)
    report = evaluate(gt, preds)
    if predictions_path is not None:
        report["predictionsFile"] = str(predictions_path)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="P3 field extraction evaluator")
    parser.add_argument("--predictions", type=Path, default=None)
    parser.add_argument("--ground-truth", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    pred_path, reason = C.discover_predictions_file(args.predictions)
    if args.predictions and pred_path is None:
        print(json.dumps({"status": "error", "error": reason}, ensure_ascii=False, indent=2))
        return 1
    report = run(pred_path, gt_path=args.ground_truth)
    report["predictionsDiscovery"] = reason
    if args.out:
        C.write_json(args.out, report)
    if not args.quiet:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
