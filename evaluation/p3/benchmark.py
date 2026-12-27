#!/usr/bin/env python3
"""ResearchFlow P3 one-click benchmark orchestrator.

Runs all four P3 evaluators (extraction / numeric / comparison / evidence) on a
prediction bundle and writes ``evaluation/p3/reports/p3_benchmark_latest.json``.

Prediction discovery order:
1. ``--predictions <file.json>``
2. optional B/C/D service adapter (``--service-adapter module:function`` or
   ``P3_SERVICE_ADAPTER`` env; default probes ``p3_export_predictions`` in a few
   module names, local-only, failures are reported gracefully)
3. ``evaluation/p3/predictions/latest.json`` (or newest non-mock JSON there)

When no predictions exist the report status is ``awaiting_predictions`` with
null real metrics, plus a clearly-labelled ``selfTestMock`` block that proves
the evaluation pipeline works. Mock data is NEVER mixed with real metrics.

Usage:
    .venv-p2/bin/python evaluation/p3/benchmark.py
    .venv-p2/bin/python evaluation/p3/benchmark.py --predictions evaluation/p3/predictions/latest.json
    .venv-p2/bin/python evaluation/p3/benchmark.py --self-test-mock
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import p3_common as C  # noqa: E402
import evaluate_extraction  # noqa: E402
import evaluate_numeric  # noqa: E402
import evaluate_comparison  # noqa: E402
import evaluate_evidence  # noqa: E402


# ---------------------------------------------------------------------------
# Integrity checks on fixtures + ground truth
# ---------------------------------------------------------------------------

def check_integrity(gt: dict, fixtures_dir: Path, manifest_path: Path) -> dict:
    errors: list[str] = []
    quotes_checked = 0
    documents_checked = 0
    total_pages = 0
    manifest_info = {"present": manifest_path.is_file(), "fixtureCount": None}
    if manifest_path.is_file():
        try:
            manifest = C.read_json(manifest_path)
            manifest_info["fixtureCount"] = manifest.get("fixtureCount") or len(manifest.get("fixtures") or [])
            if manifest_info["fixtureCount"] != len(gt.get("documents") or []):
                errors.append(
                    f"manifest fixtureCount {manifest_info['fixtureCount']} != ground truth docs {len(gt.get('documents') or [])}"
                )
        except Exception as exc:
            errors.append(f"fixture manifest unreadable: {exc}")
    else:
        errors.append(f"fixture manifest missing: {manifest_path}")

    cache = C.PDFTextCache(fixtures_dir)
    try:
        for doc in gt.get("documents") or []:
            filename = doc.get("filename")
            path = fixtures_dir / str(filename)
            if not path.is_file():
                errors.append(f"missing fixture PDF: {filename}")
                continue
            documents_checked += 1
            try:
                pages = cache.page_count(filename)
            except Exception as exc:
                errors.append(f"fixture unreadable {filename}: {type(exc).__name__}: {exc}")
                continue
            total_pages += pages
            if pages != int(doc.get("pageCount") or 0):
                errors.append(
                    f"page count mismatch {filename}: PDF={pages} GT={doc.get('pageCount')}"
                )
            for field in doc.get("fields") or []:
                quote = field.get("evidenceQuote")
                if not quote:
                    continue
                quotes_checked += 1
                page = field.get("evidencePage", field.get("page"))
                if not isinstance(page, int) or page < 1 or page > pages:
                    errors.append(f"{filename} field {field.get('fieldKey')}: invalid evidence page {page}")
                    continue
                if not C.locate_quote_on_page(cache.page_text(filename, page), quote):
                    errors.append(f"{filename} p{page} field {field.get('fieldKey')}: evidence quote not found")
            for conflict in doc.get("conflicts") or []:
                for val in conflict.get("values") or []:
                    quote = val.get("evidenceQuote")
                    page = val.get("page")
                    if not quote:
                        continue
                    quotes_checked += 1
                    if not isinstance(page, int) or page < 1 or page > pages:
                        errors.append(f"{filename} conflict: invalid page {page}")
                    elif not C.locate_quote_on_page(cache.page_text(filename, page), quote):
                        errors.append(f"{filename} p{page} conflict quote not found")
    finally:
        cache.close()

    for pair in gt.get("pairwiseComparisons") or []:
        for side in ("A", "B"):
            fn = pair.get(f"doc{side}")
            page = pair.get(f"page{side}")
            quote = pair.get(f"quote{side}")
            if not quote or not fn:
                continue
            quotes_checked += 1
            cache = C.PDFTextCache(fixtures_dir)
            try:
                pages = cache.page_count(fn)
                if not isinstance(page, int) or page < 1 or page > pages:
                    errors.append(f"pair {pair.get('pairId')}: invalid page {page} for {fn}")
                elif not C.locate_quote_on_page(cache.page_text(fn, page), quote):
                    errors.append(f"pair {pair.get('pairId')} {fn}#{page}: quote not found")
            except Exception as exc:
                errors.append(f"pair {pair.get('pairId')}: {type(exc).__name__}: {exc}")
            finally:
                cache.close()

    gt_fields = sum(len(d.get("fields") or []) for d in gt.get("documents") or [])
    return {
        "ok": not errors,
        "documentsChecked": documents_checked,
        "totalPages": total_pages,
        "gtFields": gt_fields,
        "evidenceQuotesChecked": quotes_checked,
        "manifest": manifest_info,
        "errors": errors[:80],
        "labelSource": gt.get("labelSource"),
    }


# ---------------------------------------------------------------------------
# Self-test mock predictions (clearly labelled mock, derived from GT)
# ---------------------------------------------------------------------------

def build_self_test_mock_payload(gt: dict) -> dict:
    """Build deterministic GT-derived mock predictions with known perturbations.

    This exists ONLY to self-test the evaluation scripts and prove metric
    computation. It is labelled predictionSource=mock and must never be
    reported as real system performance.
    """
    docs: dict[str, dict] = {}
    for doc in gt.get("documents") or []:
        fn = doc["filename"]
        fields_out = []
        for gf in doc.get("fields") or []:
            item = {
                "fieldKey": gf.get("fieldKey"),
                "metricName": gf.get("metricName"),
                "label": gf.get("label"),
                "value": gf.get("value"),
                "numericValue": gf.get("numericValue"),
                "unit": gf.get("unit"),
                "method": gf.get("method"),
                "experimentId": gf.get("experimentId"),
                "experimentCondition": gf.get("experimentCondition"),
                "page": gf.get("page"),
                "evidencePage": gf.get("evidencePage"),
                "evidenceQuote": gf.get("evidenceQuote"),
                "extractionStatus": gf.get("extractionStatus"),
                "conflict": gf.get("conflict"),
                "conversions": copy.deepcopy(gf.get("conversions") or []),
                "range": copy.deepcopy(gf.get("range")) if gf.get("range") else None,
                "sourceType": "mock",
                "requiresManualReview": bool(gf.get("manualReviewRequired")),
            }
            if gf.get("extractionStatus") == "conflicting":
                item["conflictingValues"] = copy.deepcopy(gf.get("conflictingValues") or [])
            fields_out.append(item)

        def find_field(field_key):
            for f in fields_out:
                if f.get("fieldKey") == field_key:
                    return f
            return None

        # ---- deterministic perturbations covering every evaluator ----
        if fn == "p3_01_mlp_zh.pdf":
            fields_out[:] = [f for f in fields_out if f.get("fieldKey") != "mae"]  # FN 1
            tr = find_field("temperature_range")
            if tr:
                tr["value"] = "-40 °C"  # missing upper bound -> range miss
                tr["range"] = None
        elif fn == "p3_05_poly_baseline_en.pdf":
            mae = find_field("mae")
            if mae:
                mae["value"] = "0.99 kPa"
                mae["numericValue"] = 0.99
        elif fn == "p3_06_multi_algo_en.pdf":
            f = find_field("e1_mlp_rmse")
            if f:
                # cross-experiment condition misattribution (still Experiment ID E1)
                f["experimentCondition"] = (
                    "Experiment 2; bench; Test Set DS-2; -40 to 85 °C; "
                    "160 calibration / 40 test samples; ±0.06 kPa"
                )
        elif fn == "p3_09_resonant_mcu_zh.pdf":
            r2 = find_field("r2")
            if r2:
                r2["evidenceQuote"] = None
                r2["evidencePage"] = None
                r2["page"] = None  # missing source for a key field
        elif fn == "p3_10_unit_mismatch_en.pdf":
            latency = find_field("inference_latency")
            if latency:
                latency["conversions"] = [{"targetUnit": "ms", "value": 45.0, "note": "mock wrong conversion"}]
            power = find_field("power_consumption")
            if power:
                power["unit"] = "mW"  # wrong unit while raw value says 120 μW
        elif fn == "p3_12_missing_info_en.pdf":
            power = find_field("power_consumption")
            if power:
                # fabricated concrete value for a missing-info field
                power.update({
                    "value": "5.5 mW",
                    "numericValue": 5.5,
                    "unit": "mW",
                    "extractionStatus": "reported",
                    "page": 3,
                    "evidencePage": 3,
                    "evidenceQuote": "average power consumption was 5.5 mW",
                })
        elif fn == "p3_16_bench_dynamic_zh.pdf":
            me = find_field("dynamic_max_error")
            if me:
                me["metricName"] = "rmse"  # metric-name confusion
            ru = find_field("reference_uncertainty")
            if ru:
                ru["value"] = "0.05 Pa"  # sign lost (no ±)
        elif fn == "p3_13_conflicting_en.pdf":
            rmse = find_field("rmse")
            if rmse:
                rmse["verificationStatus"] = "verified"
                rmse["verifiedBy"] = "human:alice"
        elif fn == "p3_02_rbf_online_en.pdf":
            rmse = find_field("rmse")
            if rmse:
                rmse["verificationStatus"] = "verified"
                rmse["verifiedBy"] = "auto_rule"  # must NOT count as human review
        elif fn == "p3_04_lstm_drift_zh.pdf":
            rmse = find_field("rmse")
            if rmse:
                rmse["page"] = 2
                rmse["evidencePage"] = 2  # wrong cited page while quote lives on p3

        docs[fn] = {
            "filename": fn,
            "documentId": fn,
            "reportId": doc.get("reportId"),
            "documentType": doc.get("documentType"),
            "extractionStatus": "conflicting" if doc.get("flags", {}).get("containsConflict") else (
                "needs_ocr" if doc.get("flags", {}).get("needsOcr") else "completed"
            ),
            "needsOcr": bool(doc.get("flags", {}).get("needsOcr")),
            "promptInjectionDetected": bool(doc.get("flags", {}).get("containsPromptInjection")),
            "conflicts": copy.deepcopy(doc.get("conflicts") or []),
            "flags": copy.deepcopy(doc.get("flags") or {}),
            "sourceType": "mock",
            "fields": fields_out,
            "experiments": copy.deepcopy(doc.get("experiments") or []),
        }

    comparisons = []
    for pair in gt.get("pairwiseComparisons") or []:
        pair_id = pair["pairId"]
        if pair_id == "cmp_13":
            continue  # missing prediction
        classification = pair.get("expectedComparability")
        if pair_id == "cmp_02":
            classification = "comparable"  # wrong merge
        elif pair_id == "cmp_09":
            classification = "not_comparable"  # wrong class, leaves cmp_09 unreviewed
        comparisons.append({
            "pairId": pair_id,
            "docA": pair.get("docA"),
            "docB": pair.get("docB"),
            "metric": pair.get("metric"),
            "classification": classification,
            "merged": False,
            "reason": "mock self-test prediction",
            "sourceType": "mock",
        })

    return {
        "schemaVersion": "p3-predictions-v1",
        "predictionSource": "mock",
        "sourceLabel": "benchmark self-test mock derived from GT (NOT real system output)",
        "generatedBy": "evaluation/p3/benchmark.py self-test mock",
        "documents": docs,
        "comparisons": comparisons,
        "notes": [
            "MOCK ONLY: GT-derived predictions with deliberate perturbations to verify evaluator math.",
            "Never report these numbers as real extraction performance.",
        ],
    }


def _run_all_evaluators(gt: dict, payload: dict, *, fixtures_dir: Path) -> dict:
    preds = C.normalize_predictions(payload, gt)
    cache = C.PDFTextCache(fixtures_dir)
    try:
        evidence = evaluate_evidence.evaluate(gt, preds, pdf_cache=cache)
    finally:
        cache.close()
    return {
        "extraction": evaluate_extraction.evaluate(gt, preds),
        "numeric": evaluate_numeric.evaluate(gt, preds),
        "comparison": evaluate_comparison.evaluate(gt, preds),
        "evidence": evidence,
    }


def _headline(evaluator_reports: dict) -> dict:
    ex = evaluator_reports.get("extraction", {})
    nm = evaluator_reports.get("numeric", {})
    cp = evaluator_reports.get("comparison", {})
    ev = evaluator_reports.get("evidence", {})
    def m(report, key):
        value = ((report.get("metrics") or {}).get(key) or {})
        if isinstance(value, dict):
            return value.get("value")
        return value
    return {
        "fieldPrecision": m(ex, "fieldPrecision"),
        "fieldRecall": m(ex, "fieldRecall"),
        "fieldF1": m(ex, "fieldF1"),
        "conditionAssociationAccuracy": m(ex, "conditionAssociationAccuracy"),
        "missingFieldDetectionRate": m(ex, "missingFieldDetectionRate"),
        "fabricatedFieldCount": m(ex, "fabricatedFieldCount"),
        "rawNumericMatchRate": m(nm, "rawNumericMatchRate"),
        "unitRecognitionAccuracy": m(nm, "unitRecognitionAccuracy"),
        "unitConversionCorrectness": m(nm, "unitConversionCorrectness"),
        "signCompletenessRate": m(nm, "signCompletenessRate"),
        "rangeCompletenessRate": m(nm, "rangeCompletenessRate"),
        "metricNameCorrectnessRate": m(nm, "metricNameCorrectnessRate"),
        "comparabilityClassificationAccuracy": m(cp, "comparabilityClassificationAccuracy"),
        "wronglyMergedIncomparableCount": m(cp, "wronglyMergedIncomparableCount"),
        "crossExperimentConcatenationErrors": m(cp, "crossExperimentConcatenationErrors"),
        "manualReviewCoverageCount": m(cp, "manualReviewCoverageCount"),
        "humanReviewedCount": m(cp, "humanReviewedCount"),
        "citationLocatableRate": m(ev, "citationLocatableRate"),
        "correctPageMatchRate": m(ev, "correctPageMatchRate"),
        "fieldEvidenceConsistencyRate": m(ev, "fieldEvidenceConsistencyRate"),
        "keyFieldsWithoutSourceCount": m(ev, "keyFieldsWithoutSourceCount"),
        "fabricatedCitationCount": m(ev, "fabricatedCitationCount"),
    }


def _compact_selftest(report: dict) -> dict:
    return {
        "description": "GT-derived mock predictions with deliberate perturbations; NOT real system performance.",
        "predictionSource": report.get("predictionSource"),
        "status": report.get("status"),
        "metrics": {name: (r.get("metrics") or {}) for name, r in report.get("evaluatorReports", {}).items()},
        "headline": report.get("headline"),
        "counts": {
            name: (r.get("counts") or {}) for name, r in report.get("evaluatorReports", {}).items()
        },
        "warnings": report.get("warnings") or [],
    }


def run_benchmark(
    *,
    predictions_path: Path | None = None,
    gt_path: Path | None = None,
    fixtures_dir: Path | None = None,
    out_path: Path | None = None,
    service_adapter: str | None = None,
    include_self_test: bool = False,
) -> dict:
    fixtures_dir = Path(fixtures_dir) if fixtures_dir else C.FIXTURES_DIR
    gt = C.load_ground_truth(gt_path)
    generated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    errors: list[str] = []
    warnings: list[str] = []

    integrity = check_integrity(gt, fixtures_dir, fixtures_dir / "fixtures_manifest.json")
    if not integrity["ok"]:
        warnings.append(f"fixture/ground-truth integrity has {len(integrity['errors'])} error(s)")

    service_info = C.probe_external_service(service_adapter)
    service_summary = {
        "attempted": service_info.get("attempted"),
        "found": service_info.get("found"),
        "adapter": service_info.get("adapter"),
        "checkedModules": service_info.get("checkedModules"),
        "error": service_info.get("error"),
        "used": False,
    }

    payload = None
    origin = None
    predictions_file = None
    discovery_reason = ""
    if predictions_path is not None:
        if not Path(predictions_path).is_file():
            errors.append(f"explicit predictions file not found: {predictions_path}")
            discovery_reason = f"explicit path missing: {predictions_path}"
        else:
            payload = C.read_json(predictions_path)
            origin = "file"
            predictions_file = str(predictions_path)
            discovery_reason = f"explicit predictions file: {predictions_path}"
    if payload is None and service_info.get("found") and service_info.get("error") is None:
        raw_result = service_info.get("result")
        if isinstance(raw_result, dict) and (raw_result.get("documents") or raw_result.get("comparisons")):
            payload = raw_result
            origin = "service_adapter"
            service_summary["used"] = True
            discovery_reason = f"service adapter: {service_info.get('adapter')}"
        elif raw_result is not None:
            errors.append("service adapter returned an unrecognized payload shape")
    if payload is None and predictions_path is None and not errors:
        pred_path, reason = C.discover_predictions_file(None)
        discovery_reason = reason
        if pred_path is not None:
            payload = C.read_json(pred_path)
            origin = "file"
            predictions_file = str(pred_path)
    elif predictions_path is None and errors:
        discovery_reason = errors[0]

    report: dict = {
        "schemaVersion": "p3-benchmark-v1",
        "evaluator": "ResearchFlow P3 one-click benchmark",
        "generatedAt": generated_at,
        "labelSource": gt.get("labelSource"),
        "groundTruth": {
            "datasetId": gt.get("datasetId"),
            "summary": gt.get("summary"),
            "path": str(gt_path or C.GROUND_TRUTH_PATH),
            "verifiedOn": gt.get("verifiedOn"),
        },
        "fixturesDir": str(fixtures_dir),
        "integrity": integrity,
        "predictionDiscovery": {
            "origin": origin,
            "predictionsFile": predictions_file,
            "reason": discovery_reason,
            "serviceDiscovery": service_summary,
        },
        "paidApiCalls": 0,
        "localOnly": True,
        "warnings": warnings,
        "errors": errors,
    }

    evaluator_reports = None
    mock_block = None

    if payload is not None:
        try:
            evaluator_reports = _run_all_evaluators(gt, payload, fixtures_dir=fixtures_dir)
            preds = C.normalize_predictions(payload, gt)
            provenance = C.provenance_summary(preds)
            headline = _headline(evaluator_reports)
            all_warnings = list(warnings)
            for name, er in evaluator_reports.items():
                for w in er.get("warnings") or []:
                    if w not in all_warnings:
                        all_warnings.append(w)
            report.update({
                "status": "completed",
                "predictionSource": provenance,
                "predictionsFile": predictions_file,
                "metrics": {
                    name: (er.get("metrics") or {}) for name, er in evaluator_reports.items()
                },
                "headline": headline,
                "releaseEligible": bool(provenance.get("eligibleForReleaseClaim")),
                "evaluatorStatus": {name: er.get("status") for name, er in evaluator_reports.items()},
                "evaluatorReports": evaluator_reports,
                "warnings": all_warnings,
            })
            if provenance.get("type") == "mock":
                report["warnings"].append("predictionSource=mock: metrics are self-test only and not release-eligible")
            if not provenance.get("valid"):
                report["warnings"].append(
                    f"predictionSource invalid/unlabeled: {provenance.get('type')} ({provenance.get('note')})"
                )
        except Exception as exc:
            errors.append(f"evaluation failed: {type(exc).__name__}: {exc}")
            report.update({
                "status": "error",
                "predictionSource": None,
                "metrics": None,
                "headline": None,
                "releaseEligible": False,
            })
    else:
        empty_preds = C.normalize_predictions({}, gt)
        cache = C.PDFTextCache(fixtures_dir)
        try:
            evaluator_reports = {
                "extraction": evaluate_extraction.evaluate(gt, empty_preds),
                "numeric": evaluate_numeric.evaluate(gt, empty_preds),
                "comparison": evaluate_comparison.evaluate(gt, empty_preds),
                "evidence": evaluate_evidence.evaluate(gt, empty_preds, pdf_cache=cache),
            }
        finally:
            cache.close()
        report.update({
            "status": "awaiting_predictions",
            "predictionSource": C.provenance_summary(empty_preds),
            "predictionsFile": None,
            "metrics": {
                name: (er.get("metrics") or {}) for name, er in evaluator_reports.items()
            },
            "headline": _headline(evaluator_reports),
            "releaseEligible": False,
            "evaluatorStatus": {name: er.get("status") for name, er in evaluator_reports.items()},
            "evaluatorReports": evaluator_reports,
        })
        report["warnings"].append(
            "No real predictions available yet; awaiting B/C/D extraction service or "
            "evaluation/p3/predictions/latest.json. selfTestMock below is mock-only."
        )

    # Always run mock self-test when awaiting; or when explicitly requested.
    if include_self_test or payload is None:
        mock_payload = build_self_test_mock_payload(gt)
        mock_reports = _run_all_evaluators(gt, mock_payload, fixtures_dir=fixtures_dir)
        mock_provenance = C.provenance_summary(C.normalize_predictions(mock_payload, gt))
        mock_report = {
            "predictionSource": mock_provenance,
            "status": "completed",
            "evaluatorReports": mock_reports,
            "headline": _headline(mock_reports),
            "warnings": ["MOCK ONLY: GT-derived self-test fixture, not a real extraction system result"],
        }
        mock_block = _compact_selftest(mock_report)
        report["selfTestMock"] = mock_block

    # Ensure relative path strings are stable and JSON-serializable
    report["metricsFile"] = str(out_path or (C.REPORTS_DIR / "p3_benchmark_latest.json"))
    return report


def _write_markdown_summary(report: dict, md_path: Path) -> None:
    lines = [
        "# ResearchFlow P3 Benchmark (latest)",
        "",
        f"- generatedAt: `{report.get('generatedAt')}`",
        f"- status: `{report.get('status')}`",
        f"- labelSource: `{report.get('labelSource')}`",
        f"- predictionSource: `{(report.get('predictionSource') or {}).get('type')}`",
        f"- releaseEligible: `{report.get('releaseEligible')}`",
        f"- paidApiCalls: `{report.get('paidApiCalls')}`",
        "",
        "## Headline metrics (real predictions only; null when awaiting)",
        "",
    ]
    headline = report.get("headline") or {}
    if headline:
        lines += ["| metric | value |", "|---|---|"]
        for k, v in headline.items():
            lines.append(f"| {k} | {v} |")
    else:
        lines.append("No real predictions yet; see `selfTestMock` for pipeline verification only.")
    if report.get("selfTestMock"):
        lines += ["", "## Self-test mock (NOT real performance)", "",
                  f"- predictionSource: `{(report['selfTestMock'].get('predictionSource') or {}).get('type')}`"]
        sh = report["selfTestMock"].get("headline") or {}
        lines += ["| metric | value |", "|---|---|"]
        for k, v in sh.items():
            lines.append(f"| {k} | {v} |")
    if report.get("warnings"):
        lines += ["", "## Warnings", ""] + [f"- {w}" for w in report["warnings"]]
    if report.get("errors"):
        lines += ["", "## Errors", ""] + [f"- {e}" for e in report["errors"]]
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ResearchFlow P3 one-click benchmark")
    parser.add_argument("--predictions", type=Path, default=None, help="prediction bundle JSON")
    parser.add_argument("--ground-truth", type=Path, default=None)
    parser.add_argument("--fixtures-dir", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None,
                        help="default: evaluation/p3/reports/p3_benchmark_latest.json")
    parser.add_argument("--service-adapter", default=None,
                        help="optional module:function local prediction exporter")
    parser.add_argument("--self-test-mock", action="store_true",
                        help="include mock self-test even when real predictions exist")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--no-markdown", action="store_true")
    args = parser.parse_args(argv)

    out_path = args.out or (C.REPORTS_DIR / "p3_benchmark_latest.json")
    report = run_benchmark(
        predictions_path=args.predictions,
        gt_path=args.ground_truth,
        fixtures_dir=args.fixtures_dir,
        out_path=out_path,
        service_adapter=args.service_adapter,
        include_self_test=args.self_test_mock,
    )
    C.write_json(out_path, report)
    if not args.no_markdown:
        _write_markdown_summary(report, out_path.with_suffix(".md"))
    if not args.quiet:
        summary = {
            "status": report["status"],
            "predictionSource": (report.get("predictionSource") or {}).get("type"),
            "releaseEligible": report.get("releaseEligible"),
            "integrityOk": report["integrity"]["ok"],
            "headline": report.get("headline"),
            "selfTestMockHeadline": (report.get("selfTestMock") or {}).get("headline"),
            "reportFile": str(out_path),
            "warnings": report.get("warnings"),
            "errors": report.get("errors"),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if report.get("status") in ("completed", "awaiting_predictions") else 1


if __name__ == "__main__":
    raise SystemExit(main())
