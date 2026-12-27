#!/usr/bin/env python3
"""P3 numeric & unit evaluator.

Metrics:
- raw numeric match rate
- unit recognition accuracy
- unit conversion correctness
- sign completeness rate (+/- or negative sign preserved)
- range completeness rate (both endpoints preserved)
- metric/field name correctness rate (e.g. RMSE vs MAE not confused)

Usage:
    .venv-p2/bin/python evaluation/p3/evaluate_numeric.py --predictions <file.json>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import p3_common as C  # noqa: E402


# Canonical metric-name aliases (normalized via match_key).
_METRIC_ALIASES_RAW = {
    "rmse": ["rmse", "root mean square error", "root-mean-square error", "均方根误差"],
    "mae": ["mae", "mean absolute error", "平均绝对误差"],
    "r2": ["r2", "r²", "决定系数", "coefficient of determination", "rsquared"],
    "max_error": ["max error", "maximum error", "最大误差", "最大动态误差"],
    "mse": ["mse", "mean squared error"],
    "drift_reduction": ["drift reduction", "漂移降低", "零点漂移降低"],
    "rmse_reduction": ["rmse reduction", "rmse 降幅", "降低幅度"],
    "temperature_drift_coefficient": ["temperature drift coefficient", "温度漂移系数"],
    "temperature_drift_error": ["temperature drift error", "温度漂移误差"],
    "sensitivity": ["sensitivity", "灵敏度"],
    "hysteresis": ["hysteresis", "迟滞"],
    "power_consumption": ["power", "power consumption", "average power", "功耗", "平均功耗"],
    "inference_latency": ["latency", "inference latency", "推理延迟", "延迟"],
    "flash_usage": ["flash", "flash usage", "flash占用", "flash 占用"],
    "ram_usage": ["ram", "ram usage", "ram占用", "ram 占用"],
    "model_parameters": ["parameters", "parameter count", "params", "参数量", "模型参数量"],
    "reference_uncertainty": ["reference uncertainty", "reference pressure uncertainty", "参考压力不确定度", "参考不确定度"],
    "calibration_samples": ["calibration samples", "calibration sample count", "标定样本量", "训练样本数", "训练样本量"],
    "test_samples": ["test samples", "test sample count", "测试样本量", "测试集样本量"],
    "sampling_rate": ["sampling rate", "sample rate", "采样率"],
}


def _norm_name(value) -> str:
    return C.match_key(value)


_METRIC_LOOKUP: dict[str, str] = {}
for _canon, _aliases in _METRIC_ALIASES_RAW.items():
    _METRIC_LOOKUP[_norm_name(_canon)] = _canon
    for _a in _aliases:
        _METRIC_LOOKUP.setdefault(_norm_name(_a), _canon)

# Build an additional lookup from ground truth labels/metric names (exact names)
def _build_gt_metric_lookup(gt: dict) -> dict[str, str]:
    lookup = dict(_METRIC_LOOKUP)
    for doc in gt.get("documents") or []:
        for gf in doc.get("fields") or []:
            metric = str(gf.get("metricName") or "").strip()
            if not metric:
                continue
            canon = lookup.get(_norm_name(metric), _norm_name(metric))
            lookup[_norm_name(metric)] = canon
            # label only when it does not collide with a different canonical metric
            label = str(gf.get("label") or "").strip()
            if label and "(" not in label:
                lookup.setdefault(_norm_name(label), canon)
    return lookup


def _canonical_metric_from_name(name, lookup: dict[str, str]) -> str | None:
    if name is None:
        return None
    raw = str(name).strip()
    if not raw:
        return None
    norm = _norm_name(raw)
    if norm in lookup:
        return lookup[norm]
    # token-based detection for context-qualified keys like e1_mlp_rmse / sn_a01_rmse
    tokens = [t for t in re.split(r"[_\-/]+", str(raw).lower()) if t]
    for n in (2, 1):
        for i in range(len(tokens) - n + 1):
            cand = "_".join(tokens[i:i + n])
            key = _norm_name(cand)
            if key in lookup:
                # prefer performance metric aliases for suffix tokens
                return lookup[key]
    return None


def _predicted_metric_name(pred: dict, lookup: dict[str, str]) -> str | None:
    for candidate in (pred.get("metricName"), pred.get("fieldKey"), pred.get("label")):
        if candidate:
            canon = _canonical_metric_from_name(candidate, lookup)
            if canon:
                return canon
    # fallback: normalized raw name
    for candidate in (pred.get("metricName"), pred.get("fieldKey"), pred.get("label")):
        if candidate:
            return _norm_name(candidate)
    return None


def _gt_metric_name(gf: dict, lookup: dict[str, str]) -> str:
    for candidate in (gf.get("metricName"), gf.get("fieldKey"), gf.get("label")):
        if candidate:
            canon = _canonical_metric_from_name(candidate, lookup)
            if canon:
                return canon
    return _norm_name(gf.get("metricName") or gf.get("fieldKey"))


def _sign_satisfied(pred: dict, gf: dict) -> tuple[bool, str]:
    requirement = gf.get("signRequirement")
    text = " ".join(str(x) for x in (
        pred.get("valueText"), pred.get("unit"), pred.get("raw", {}).get("sign") if isinstance(pred.get("raw"), dict) else "",
    ) if x)
    mk = C.match_key(text)
    if requirement == "plus_minus":
        raw = pred.get("raw") if isinstance(pred.get("raw"), dict) else {}
        flag = raw.get("plusMinus") or raw.get("plus_minus") or raw.get("withPlusMinus")
        if flag is True:
            return True, "plus_minus_flag"
        if "±" in text or "+/-" in text or "+-" in text or "plusorminus" in mk or "plusminus" in mk:
            return True, "plus_minus_symbol"
        return False, "missing_plus_minus"
    if requirement == "negative":
        if pred.get("range"):
            rng = pred["range"]
            if isinstance(rng.get("min"), (int, float)) and rng["min"] < 0:
                return True, "negative_range_min"
        num = pred.get("numericValue")
        if isinstance(num, (int, float)) and num < 0:
            return True, "negative_numeric"
        if re.search(r"(^|[\s(（,，;；=:])-\d", text):
            return True, "negative_in_text"
        # range parsed from value text
        rng = C.parse_range(pred.get("valueText"))
        if rng and rng[0] < 0:
            return True, "negative_parsed_range"
        return False, "missing_negative_sign"
    return True, "not_required"


def _conversion_matches(pred_conv: dict, gt_conv: dict) -> bool:
    if not C.unit_matches(pred_conv.get("targetUnit"), gt_conv.get("targetUnit")):
        return False
    pv = pred_conv.get("value")
    if pv is None:
        pv = C.parse_number(pred_conv.get("rawValue"))
    return C.numbers_close(pv, gt_conv.get("value"))


def evaluate(gt: dict, preds: dict) -> dict:
    has_any = bool(preds.get("documents") or preds.get("comparisons"))
    if not has_any:
        return {
            "evaluator": "evaluate_numeric",
            "status": "awaiting_predictions",
            "predictionSource": C.provenance_summary(preds),
            "metrics": {
                "rawNumericMatchRate": C.rate(0, 0, note="无预测结果"),
                "unitRecognitionAccuracy": C.rate(0, 0, note="无预测结果"),
                "unitConversionCorrectness": C.rate(0, 0, note="无预测结果"),
                "signCompletenessRate": C.rate(0, 0, note="无预测结果"),
                "rangeCompletenessRate": C.rate(0, 0, note="无预测结果"),
                "metricNameCorrectnessRate": C.rate(0, 0, note="无预测结果"),
            },
            "counts": {"documents": len(gt.get("documents") or [])},
            "warnings": ["no predictions supplied; metrics are null"],
        }

    lookup = _build_gt_metric_lookup(gt)
    raw_ok = raw_den = 0
    unit_ok = unit_den = 0
    conv_ok = conv_den = 0
    sign_ok = sign_den = 0
    range_ok = range_den = 0
    metric_ok = metric_den = 0
    raw_misses: list[dict] = []
    unit_misses: list[dict] = []
    conv_misses: list[dict] = []
    sign_misses: list[dict] = []
    range_misses: list[dict] = []
    metric_misses: list[dict] = []
    doc_rows: list[dict] = []

    for gt_doc in gt.get("documents") or []:
        doc_name = gt_doc["filename"]
        doc_pred = preds["documents"].get(doc_name)
        pred_fields = doc_pred["fields"] if doc_pred else []
        matched_by_gt: dict[str, list[dict]] = {}
        for pred in pred_fields:
            gf, _kind = C.match_prediction_field(pred, gt_doc)
            if gf is not None and C.prediction_claims_concrete(pred):
                matched_by_gt.setdefault(gf["fieldId"], []).append(pred)

        doc_stats = {
            "document": doc_name,
            "numericChecks": 0, "numericMatched": 0,
            "unitChecks": 0, "unitMatched": 0,
            "conversionChecks": 0, "conversionMatched": 0,
            "signChecks": 0, "signMatched": 0,
            "rangeChecks": 0, "rangeMatched": 0,
            "metricNameChecks": 0, "metricNameMatched": 0,
        }

        for gf in gt_doc["fields"]:
            if gf["extractionStatus"] != "reported":
                continue
            matched = matched_by_gt.get(gf["fieldId"]) or []
            best_pred = None
            if matched:
                # prefer prediction whose value matches, else first concrete
                for p in matched:
                    ok, _ = C.field_value_matches(p, gf)
                    if ok:
                        best_pred = p
                        break
                if best_pred is None:
                    best_pred = matched[0]

            # ---- raw numeric match ----
            if gf.get("numericValue") is not None:
                raw_den += 1
                doc_stats["numericChecks"] += 1
                ok = bool(best_pred and C.numeric_matches_prediction(best_pred, gf))
                if ok:
                    raw_ok += 1
                    doc_stats["numericMatched"] += 1
                else:
                    raw_misses.append({
                        "document": doc_name, "fieldKey": gf.get("fieldKey"),
                        "expected": gf.get("value"), "expectedNumeric": gf.get("numericValue"),
                        "predicted": best_pred.get("valueText") if best_pred else None,
                        "predictedNumeric": best_pred.get("numericValue") if best_pred else None,
                        "reason": "missing_prediction" if best_pred is None else "numeric_mismatch",
                    })

            # ---- unit recognition ----
            if gf.get("unit") is not None and C.canonical_unit(gf.get("unit")):
                unit_den += 1
                doc_stats["unitChecks"] += 1
                pred_unit = best_pred.get("unit") if best_pred else None
                ok = bool(best_pred and C.unit_matches_field(pred_unit, gf))
                if ok:
                    unit_ok += 1
                    doc_stats["unitMatched"] += 1
                else:
                    unit_misses.append({
                        "document": doc_name, "fieldKey": gf.get("fieldKey"),
                        "expectedUnit": gf.get("unit"),
                        "expectedCanonical": C.canonical_unit(gf.get("unit")),
                        "predictedUnit": pred_unit,
                        "predictedCanonical": C.canonical_unit(pred_unit),
                        "reason": "missing_prediction" if best_pred is None else "unit_mismatch",
                    })

            # ---- unit conversions ----
            for gt_conv in gf.get("conversions") or []:
                conv_den += 1
                doc_stats["conversionChecks"] += 1
                pred_convs = best_pred.get("conversions") if best_pred else []
                matched_any = False
                if pred_convs:
                    for pc in pred_convs:
                        if _conversion_matches(pc, gt_conv):
                            matched_any = True
                            break
                if matched_any:
                    conv_ok += 1
                    doc_stats["conversionMatched"] += 1
                else:
                    conv_misses.append({
                        "document": doc_name, "fieldKey": gf.get("fieldKey"),
                        "expectedTargetUnit": gt_conv.get("targetUnit"),
                        "expectedValue": gt_conv.get("value"),
                        "predictedConversions": [
                            {"targetUnit": pc.get("targetUnit"), "value": pc.get("value")}
                            for pc in (pred_convs or [])
                        ],
                        "reason": "missing_prediction" if best_pred is None else (
                            "missing_conversion" if not pred_convs else "conversion_mismatch"
                        ),
                    })

            # ---- sign completeness ----
            if gf.get("signRequirement") in ("plus_minus", "negative"):
                sign_den += 1
                doc_stats["signChecks"] += 1
                if best_pred is not None:
                    ok, reason = _sign_satisfied(best_pred, gf)
                else:
                    ok, reason = False, "missing_prediction"
                if ok:
                    sign_ok += 1
                    doc_stats["signMatched"] += 1
                else:
                    sign_misses.append({
                        "document": doc_name, "fieldKey": gf.get("fieldKey"),
                        "expected": gf.get("value"),
                        "requirement": gf.get("signRequirement"),
                        "predicted": best_pred.get("valueText") if best_pred else None,
                        "reason": reason,
                    })

            # ---- range completeness ----
            if isinstance(gf.get("range"), dict):
                range_den += 1
                doc_stats["rangeChecks"] += 1
                if best_pred is not None:
                    ok, issues = C.range_matches_prediction(best_pred, gf)
                else:
                    ok, issues = False, ["missing_prediction"]
                if ok:
                    range_ok += 1
                    doc_stats["rangeMatched"] += 1
                else:
                    range_misses.append({
                        "document": doc_name, "fieldKey": gf.get("fieldKey"),
                        "expected": gf.get("value"),
                        "expectedRange": gf.get("range"),
                        "predicted": best_pred.get("valueText") if best_pred else None,
                        "predictedRange": best_pred.get("range") if best_pred else None,
                        "issues": issues,
                    })

        # ---- metric / field name correctness over concrete predictions ----
        for pred in pred_fields:
            if not C.prediction_claims_concrete(pred):
                continue
            pred_metric = _predicted_metric_name(pred, lookup)
            if not pred_metric:
                continue
            metric_den += 1
            doc_stats["metricNameChecks"] += 1
            gf, _kind = C.match_prediction_field(pred, gt_doc)
            expected_metric = _gt_metric_name(gf, lookup) if gf else None
            ok = bool(gf is not None and expected_metric and pred_metric == expected_metric)
            if ok:
                metric_ok += 1
                doc_stats["metricNameMatched"] += 1
            else:
                metric_misses.append({
                    "document": doc_name,
                    "predictedFieldKey": pred.get("fieldKey"),
                    "predictedMetricName": pred.get("metricName"),
                    "predictedCanonicalMetric": pred_metric,
                    "matchedGtFieldKey": gf.get("fieldKey") if gf else None,
                    "expectedCanonicalMetric": expected_metric,
                    "reason": "unmatched_field" if gf is None else "metric_name_mismatch",
                })
        doc_rows.append(doc_stats)

    metrics = {
        "rawNumericMatchRate": C.rate(
            raw_ok, raw_den,
            note="标准答案 reported 且 numericValue 非空的字段中，预测 numericValue/值文本在容差内匹配的比例",
        ),
        "unitRecognitionAccuracy": C.rate(
            unit_ok, unit_den,
            note="标准答案 reported 且带单位的字段中，预测单位规范化后正确的比例（缺失单位记为错误）",
        ),
        "unitConversionCorrectness": C.rate(
            conv_ok, conv_den,
            note="标准答案要求的每个单位换算目标（如 mbar→kPa、μs→ms、%FS→Pa）在预测中给出且数值正确的比例",
        ),
        "signCompletenessRate": C.rate(
            sign_ok, sign_den,
            note="标准答案要求 ± 或负号（负范围/负值）的字段中，预测保留对应符号的比例",
        ),
        "rangeCompletenessRate": C.rate(
            range_ok, range_den,
            note="标准答案范围字段中，预测同时保留上下界（容差内）的比例",
        ),
        "metricNameCorrectnessRate": C.rate(
            metric_ok, metric_den,
            note="预测字段的指标/字段名与所匹配标准答案的规范化指标名一致的比例（防止 RMSE/MAE/R² 混淆）",
        ),
    }
    warnings = []
    source = preds["predictionSource"]
    if not source["valid"]:
        warnings.append(f"predictionSource invalid/unlabeled: {source['type']}")
    if source["type"] == "mock":
        warnings.append("predictionSource=mock：仅用于评测框架自检，禁止作为真实系统性能")
    return {
        "evaluator": "evaluate_numeric",
        "status": "ok",
        "predictionSource": C.provenance_summary(preds),
        "metrics": metrics,
        "counts": {
            "numericFields": raw_den,
            "unitFields": unit_den,
            "conversionTargets": conv_den,
            "signFields": sign_den,
            "rangeFields": range_den,
            "metricNameFields": metric_den,
        },
        "rawNumericMisses": raw_misses[:50],
        "unitMisses": unit_misses[:50],
        "conversionMisses": conv_misses[:50],
        "signMisses": sign_misses[:50],
        "rangeMisses": range_misses[:50],
        "metricNameMisses": metric_misses[:50],
        "documents": doc_rows,
        "warnings": warnings,
    }


def run(predictions_path: Path | None, *, gt_path: Path | None = None) -> dict:
    gt = C.load_ground_truth(gt_path)
    payload = C.read_json(predictions_path) if predictions_path is not None else {}
    preds = C.normalize_predictions(payload, gt)
    report = evaluate(gt, preds)
    if predictions_path is not None:
        report["predictionsFile"] = str(predictions_path)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="P3 numeric/unit evaluator")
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
