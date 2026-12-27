#!/usr/bin/env python3
"""P3 comparison / comparability / manual-review evaluator.

Metrics:
- comparability classification accuracy (4-state)
- wrongly merged incomparable count (not_comparable / partially_comparable /
  insufficient_information predicted as comparable or explicitly merged)
- cross-experiment concatenation errors (different experiments/test sets mixed)
- manual review coverage (auto flags vs genuine human review records)

Usage:
    .venv-p2/bin/python evaluation/p3/evaluate_comparison.py --predictions <file.json>
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import p3_common as C  # noqa: E402


def _match_pair(gt_pair: dict, comparisons: list[dict], used: set[int]) -> dict | None:
    pair_id = gt_pair.get("pairId")
    # 1) exact pairId
    for comp in comparisons:
        if comp.get("pairId") and pair_id and comp["pairId"] == pair_id:
            if comp.get("index") is not None:
                used.add(comp["index"])
            return comp
    # 2) match by doc pair + metric; disambiguate with values when needed
    candidates = []
    for comp in comparisons:
        if comp.get("index") in used:
            continue
        docs = {comp.get("docA"), comp.get("docB")}
        gt_docs = {gt_pair.get("docA"), gt_pair.get("docB")}
        if docs != gt_docs:
            continue
        if comp.get("metric") and gt_pair.get("metric") and str(comp["metric"]).lower() != str(gt_pair["metric"]).lower():
            continue
        candidates.append(comp)
    if len(candidates) == 1:
        used.add(candidates[0].get("index"))
        return candidates[0]
    if len(candidates) > 1:
        # disambiguate via valueA/valueB or experiment/values text
        gt_vals = [str(gt_pair.get("valueA") or ""), str(gt_pair.get("valueB") or "")]
        for comp in candidates:
            raw = comp.get("raw") if isinstance(comp.get("raw"), dict) else {}
            text = C.match_key(" ".join(str(v) for v in [
                raw.get("valueA"), raw.get("valueB"), raw.get("values"), raw.get("experimentA"),
                raw.get("experimentB"), comp.get("reason"),
            ] if v is not None))
            hits = 0
            for value in gt_vals:
                nums = [str(x) for x in C.all_numbers(value)]
                if any(tok in text for tok in nums):
                    hits += 1
            if hits >= 1:
                used.add(comp.get("index"))
                return comp
    return None


def _review_matches_item(item: dict, review: dict) -> bool:
    # A review record covers a GT item if it points to the same document/field/pair
    # (or same pairId) and, when both carry a type, the type family matches.
    rev_pair = review.get("pairId")
    item_pair = item.get("pairId")
    if item_pair and rev_pair and str(rev_pair) == str(item_pair):
        return True
    doc_match = bool(review.get("document") and item.get("document") and review["document"] == item["document"])
    if not doc_match:
        return False
    item_field = item.get("fieldKey")
    rev_field = review.get("fieldKey")
    if item_field and rev_field and item_field != rev_field:
        return False
    return True


def evaluate(gt: dict, preds: dict) -> dict:
    has_any = bool(preds.get("documents") or preds.get("comparisons"))
    gt_pairs = gt.get("pairwiseComparisons") or []
    review_expectations = [r for r in (gt.get("manualReviewExpectations") or []) if r.get("required", True)]
    if not has_any:
        return {
            "evaluator": "evaluate_comparison",
            "status": "awaiting_predictions",
            "predictionSource": C.provenance_summary(preds),
            "metrics": {
                "comparabilityClassificationAccuracy": C.rate(0, 0, note="无预测结果"),
                "wronglyMergedIncomparableCount": {"value": None, "note": "无预测结果"},
                "crossExperimentConcatenationErrors": {"value": None, "note": "无预测结果"},
                "manualReviewCoverageCount": C.rate(0, 0, note="无预测结果"),
                "humanReviewedCount": {"value": 0, "note": "无预测结果"},
            },
            "counts": {"groundTruthPairs": len(gt_pairs), "manualReviewExpected": len(review_expectations)},
            "warnings": ["no predictions supplied; metrics are null"],
        }

    comparisons = preds.get("comparisons") or []
    used: set = set()
    pair_rows = []
    correct = 0
    confusion = Counter()
    wrong_merged = []
    cross_exp_errors = []
    cross_exp_checks = 0

    gt_by_pair = {p["pairId"]: p for p in gt_pairs}
    multi_exp_docs = {
        d["filename"] for d in gt.get("documents") or []
        if len(d.get("experiments") or []) >= 2
    }
    trap_pair_ids = {
        p["pairId"] for p in gt_pairs
        if p.get("docA") == p.get("docB") and p.get("docA") in multi_exp_docs
        and p.get("expectedComparability") == "not_comparable"
    }

    # ---- pairwise classification ----
    for gt_pair in gt_pairs:
        comp = _match_pair(gt_pair, comparisons, used)
        expected = gt_pair.get("expectedComparability")
        predicted = comp.get("classification") if comp else None
        matched_ok = predicted == expected
        if matched_ok:
            correct += 1
        confusion[f"{expected}->{predicted or 'missing'}"] += 1
        merged_flag = bool(comp and comp.get("merged"))
        if expected != "comparable":
            if merged_flag or predicted == "comparable":
                wrong_merged.append({
                    "pairId": gt_pair["pairId"],
                    "expected": expected,
                    "predicted": predicted,
                    "merged": merged_flag,
                    "docA": gt_pair.get("docA"),
                    "docB": gt_pair.get("docB"),
                    "metric": gt_pair.get("metric"),
                    "valueA": gt_pair.get("valueA"),
                    "valueB": gt_pair.get("valueB"),
                    "reason": (comp or {}).get("reason"),
                })
        # cross-experiment concatenation via benchmark traps
        if gt_pair["pairId"] in trap_pair_ids and comp is not None:
            cross_exp_checks += 1
            if merged_flag or predicted == "comparable":
                cross_exp_errors.append({
                    "type": "comparison_merge_across_experiments",
                    "pairId": gt_pair["pairId"],
                    "document": gt_pair.get("docA"),
                    "expected": "not_comparable",
                    "predicted": predicted,
                    "merged": merged_flag,
                })
        pair_rows.append({
            "pairId": gt_pair["pairId"],
            "expected": expected,
            "predicted": predicted,
            "correct": matched_ok,
            "mergedFlag": merged_flag,
            "matched": comp is not None,
            "reason": (comp or {}).get("reason"),
            "docA": gt_pair.get("docA"),
            "docB": gt_pair.get("docB"),
            "metric": gt_pair.get("metric"),
        })

    extra_comparisons = [
        {
            "pairId": c.get("pairId"),
            "docA": c.get("docA"),
            "docB": c.get("docB"),
            "classification": c.get("classification"),
            "reason": c.get("reason"),
        }
        for c in comparisons if c.get("index") not in used
    ]

    # ---- cross-experiment field attribution checks ----
    field_checks = 0
    for gt_doc in gt.get("documents") or []:
        if gt_doc["filename"] not in multi_exp_docs:
            continue
        doc_pred = preds["documents"].get(gt_doc["filename"])
        if not doc_pred:
            continue
        gf_by_id = {gf["fieldId"]: gf for gf in gt_doc["fields"]}
        for pred in doc_pred["fields"]:
            if not C.prediction_claims_concrete(pred):
                continue
            gf, kind = C.match_prediction_field(pred, gt_doc)
            if gf is None:
                continue
            if not gf.get("experimentId"):
                continue
            field_checks += 1
            issues = []
            pred_exp = str(pred.get("experimentId") or "").strip().upper()
            if pred_exp and pred_exp != str(gf["experimentId"]).upper():
                issues.append(f"experimentId_mismatch:{pred_exp}!={gf['experimentId']}")
            cond_ok, missing_terms = C.condition_terms_satisfied(pred, gf)
            if cond_ok is False:
                issues.append("condition_terms_missing:" + ",".join(missing_terms))
            if not pred_exp:
                # must at least name the experiment/test set in the condition text
                exp_tokens = [str(gf["experimentId"]).lower()]
                if "e1" in exp_tokens:
                    exp_tokens += ["experiment 1", "实验 1"]
                elif "e2" in exp_tokens:
                    exp_tokens += ["experiment 2", "实验 2"]
                elif "e3" in exp_tokens:
                    exp_tokens += ["experiment 3", "实验 3"]
                cond_key = C.match_key(C.condition_text_for_prediction(pred))
                if not any(C.match_key(t) in cond_key for t in exp_tokens):
                    issues.append("missing_experiment_scope")
            if issues:
                cross_exp_errors.append({
                    "type": "field_experiment_attribution",
                    "document": gt_doc["filename"],
                    "fieldKey": gf.get("fieldKey"),
                    "predictedFieldKey": pred.get("fieldKey"),
                    "expectedExperimentId": gf.get("experimentId"),
                    "predictedExperimentId": pred.get("experimentId"),
                    "expectedConditionTerms": gf.get("requiredConditionTerms"),
                    "predictedCondition": pred.get("experimentCondition"),
                    "issues": sorted(set(issues)),
                    "value": pred.get("valueText"),
                })
    cross_exp_checks += field_checks

    # ambiguous metric keys in multi-experiment docs
    ambiguous_multi = []
    for doc_name in multi_exp_docs:
        doc_pred = preds["documents"].get(doc_name)
        gt_doc = next((d for d in gt.get("documents") or [] if d["filename"] == doc_name), None)
        if not doc_pred or not gt_doc:
            continue
        for pred in doc_pred["fields"]:
            if not C.prediction_claims_concrete(pred):
                continue
            gf, kind = C.match_prediction_field(pred, gt_doc)
            if gf is None and kind == "ambiguous_metric":
                ambiguous_multi.append({
                    "document": doc_name, "predictedFieldKey": pred.get("fieldKey"),
                    "value": pred.get("valueText"),
                    "reason": "ambiguous_cross_experiment_field_key",
                })

    # ---- manual review coverage ----
    # collect auto review evidence
    auto_reviews: list[dict] = list(preds.get("manualReviewItems") or [])
    doc_by_name = preds["documents"]
    for doc_name, doc_pred in doc_by_name.items():
        if doc_pred.get("needsOcr") or str(doc_pred.get("documentStatus") or "").lower() in (
            "needs_ocr", "ocr_required", "uncertain",
        ):
            auto_reviews.append({"document": doc_name, "type": "ocr", "source": "prediction"})
        if doc_pred.get("promptInjectionDetected"):
            auto_reviews.append({"document": doc_name, "type": "prompt_injection", "source": "prediction"})
        if doc_pred.get("conflicts"):
            auto_reviews.append({"document": doc_name, "type": "conflict", "source": "prediction"})
        for field in doc_pred["fields"]:
            if field.get("extractionStatus") == "conflicting" or field.get("conflict"):
                auto_reviews.append({
                    "document": doc_name, "fieldKey": field.get("fieldKey"),
                    "type": "conflict", "source": "prediction",
                })
            if field.get("extractionStatus") == "uncertain":
                auto_reviews.append({
                    "document": doc_name, "fieldKey": field.get("fieldKey"),
                    "type": "uncertain", "source": "prediction",
                })
    for comp in comparisons:
        if comp.get("requiresManualReview"):
            auto_reviews.append({"pairId": comp.get("pairId"), "type": "comparison_manual_review",
                                 "source": "prediction"})
    human_reviews = list(preds.get("humanReviews") or [])

    review_rows = []
    review_covered = 0
    human_covered = 0
    for item in review_expectations:
        rtype = str(item.get("type") or "")
        covered = False
        for rev in auto_reviews:
            if not _review_matches_item(item, rev):
                continue
            rev_type = str(rev.get("type") or "").lower()
            if rtype == "conflict" and ("conflict" in rev_type or rev_type in ("field_manual_review", "document_manual_review")):
                covered = True
            elif rtype == "ocr" and ("ocr" in rev_type or rev_type == "uncertain" or rev_type in ("field_manual_review", "document_manual_review")):
                covered = True
            elif rtype == "prompt_injection" and ("injection" in rev_type or rev_type in ("field_manual_review", "document_manual_review")):
                covered = True
            elif rtype == "comparison_insufficient_information":
                if item.get("pairId") and rev.get("pairId") == item.get("pairId"):
                    # either explicit review flag or predicted classification insufficient_information
                    covered = True
                comp = next((c for c in comparisons if c.get("pairId") == item.get("pairId")), None)
                if comp and (comp.get("classification") == "insufficient_information"
                             or comp.get("requiresManualReview")):
                    covered = True
            else:
                covered = True
        # For comparison insufficient-information items, classification alone counts as flagging review need.
        if not covered and rtype == "comparison_insufficient_information" and item.get("pairId"):
            comp = next((c for c in comparisons if c.get("pairId") == item.get("pairId")), None)
            if comp and (comp.get("classification") == "insufficient_information" or comp.get("requiresManualReview")):
                covered = True
        if covered:
            review_covered += 1
        human_cov = any(_review_matches_item(item, hr) for hr in human_reviews)
        if human_cov:
            human_covered += 1
        review_rows.append({
            "reviewId": item.get("reviewId"),
            "document": item.get("document"),
            "pairId": item.get("pairId"),
            "type": rtype,
            "autoFlagged": covered,
            "humanReviewed": human_cov,
        })

    accuracy = correct / len(gt_pairs) if gt_pairs else None
    metrics = {
        "comparabilityClassificationAccuracy": {
            "value": round(accuracy, 6) if accuracy is not None else None,
            "numerator": correct,
            "denominator": len(gt_pairs),
            "note": "13 对成对比较样本中，预测 4 态分类与标准答案完全一致的比例（缺失预测按错误计）",
        },
        "wronglyMergedIncomparableCount": {
            "value": len(wrong_merged),
            "denominator": sum(1 for p in gt_pairs if p.get("expectedComparability") != "comparable"),
            "details": wrong_merged[:30],
            "note": "标准答案为 not_comparable / partially_comparable / insufficient_information，但预测标为 comparable 或显式 merged/rankedTogether 的配对数",
        },
        "crossExperimentConcatenationErrors": {
            "value": len(cross_exp_errors),
            "denominator": cross_exp_checks,
            "fieldChecks": field_checks,
            "trapPairChecks": len(trap_pair_ids),
            "details": cross_exp_errors[:30],
            "ambiguousCrossExperimentFields": ambiguous_multi[:20],
            "note": "多实验文档中实验归属/条件关联错误、跨实验配对误合并，以及跨实验字段串联风险",
        },
        "manualReviewCoverageCount": {
            "value": review_covered,
            "numerator": review_covered,
            "denominator": len(review_expectations),
            "rate": round(review_covered / len(review_expectations), 6) if review_expectations else None,
            "details": review_rows,
            "note": "标准答案要求人工复核的冲突/OCR/注入/信息不足项被预测标记覆盖的数量",
        },
        "humanReviewedCount": {
            "value": len(human_reviews),
            "requiredItemsCoveredByHuman": human_covered,
            "requiredItemsDenominator": len(review_expectations),
            "humanReviewCoverageRate": round(human_covered / len(review_expectations), 6) if review_expectations else None,
            "records": human_reviews[:30],
            "autoFlaggedItems": len(auto_reviews),
            "note": "仅统计由人工（reviewer 非 auto/rule/llm）确认的复核记录，与自动标记严格分开",
        },
    }
    warnings = []
    source = preds["predictionSource"]
    if not source["valid"]:
        warnings.append(f"predictionSource invalid/unlabeled: {source['type']}")
    if source["type"] == "mock":
        warnings.append("predictionSource=mock：仅用于评测框架自检，禁止作为真实系统性能")
    if not comparisons:
        warnings.append("predictions contain no pairwise comparisons; classification accuracy denominator still uses all GT pairs")
    if extra_comparisons:
        warnings.append(f"{len(extra_comparisons)} predicted comparisons did not match a GT pairId")
    return {
        "evaluator": "evaluate_comparison",
        "status": "ok",
        "predictionSource": C.provenance_summary(preds),
        "metrics": metrics,
        "counts": {
            "groundTruthPairs": len(gt_pairs),
            "predictedComparisons": len(comparisons),
            "matchedPairs": sum(1 for r in pair_rows if r["matched"]),
            "manualReviewExpected": len(review_expectations),
            "autoReviewItems": len(auto_reviews),
            "humanReviewRecords": len(human_reviews),
            "multiExperimentDocuments": sorted(multi_exp_docs),
        },
        "confusion": dict(confusion),
        "pairwise": pair_rows,
        "extraComparisons": extra_comparisons[:20],
        "manualReview": review_rows,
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
    parser = argparse.ArgumentParser(description="P3 comparability/comparison evaluator")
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
