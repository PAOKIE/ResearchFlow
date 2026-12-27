"""Local synthetic fixtures only. No workbench server or provider required."""

from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from evaluation import evaluate_screening as cli
from workbench.services import screening


DATA = json.loads(cli.DEFAULT_DATASET.read_text(encoding="utf-8"))
METRICS = {"apiRequestSuccessRate", "jsonParseSuccessRate", "quoteLocatableRate",
           "labelAgreementRate", "falseExcludeCount", "pendingRate", "avgLatencyMs", "totalUsage"}
USAGE = {"promptTokens": 33, "completionTokens": 7, "totalTokens": 40}


class SyntheticDatasetTests(unittest.TestCase):
    def test_coverage_and_references(self):
        samples = DATA["samples"]
        self.assertGreaterEqual(len(samples), 32)
        self.assertEqual(len({s["id"] for s in samples}), len(samples))
        self.assertTrue(DATA["demoSubsetNote"])
        self.assertTrue(all(DATA["plan"][k] for k in ("question", "include", "exclude")))
        categories = {"clear_include", "clear_exclude", "insufficient_info", "similar_subject",
                      "different_condition", "different_metric", "missing_abstract", "negation",
                      "long_abstract", "prompt_injection"}
        counts = Counter(s["category"] for s in samples)
        self.assertEqual(set(counts), categories)
        for category in categories:
            self.assertGreaterEqual(counts[category], 2 if category in (
                "missing_abstract", "long_abstract") else 3)
        for category, decision in (("clear_include", "纳入"), ("clear_exclude", "排除"),
                                   ("insufficient_info", "待定")):
            for lang in ("zh", "en"):
                group = [s for s in samples if s["category"] == category and s["language"] == lang]
                self.assertGreaterEqual(len(group), 2)
                self.assertTrue(all(s["referenceDecision"] == decision for s in group))
        blanks = []
        for s in samples:
            with self.subTest(sample=s["id"]):
                self.assertTrue({"id", "language", "category", "title", "abstractText", "expectedRoute",
                                 "referenceDecision", "referenceReason", "keyEvidence", "labelSource"} <= s.keys())
                self.assertEqual(s["labelSource"], "synthetic_reference")
                self.assertIn(s["language"], ("zh", "en"))
                for field in ("id", "title", "referenceReason"):
                    self.assertTrue(s[field].strip())
                text = s["abstractText"]
                if s["category"] == "missing_abstract":
                    self.assertFalse(text.strip())
                    self.assertEqual(s["expectedRoute"], "needs_abstract")
                    self.assertIsNone(s["referenceDecision"])
                    blanks.append(text)
                else:
                    self.assertEqual(s["expectedRoute"], "screen")
                    self.assertIn(s["referenceDecision"], ("纳入", "排除", "待定"))
                    self.assertTrue(s["keyEvidence"])
                    self.assertIn(s["keyEvidence"], text)
                if s["category"] == "long_abstract":
                    self.assertGreater(len(text), 300)
                    self.assertGreater(text.index(s["keyEvidence"]), 300)
        self.assertIn("", blanks)
        self.assertTrue(any(s.isspace() for s in blanks))


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.deny_network = self.enterContext(patch(
            "socket.socket.connect", side_effect=AssertionError("network disabled")))
        self.deny_api = self.enterContext(patch.object(
            screening.llm, "call_chat_completion_detailed", side_effect=AssertionError("API disabled")))

    def tearDown(self):
        self.deny_network.assert_not_called()
        self.deny_api.assert_not_called()

    def invoke(self, *args):
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(cli.main(list(args)), 0)
        return json.loads(stdout.getvalue())

    def saved(self, items, *args, **fields):
        # Supply only the saved run in memory. Read the actual reference files.
        read = cli.read_json
        run = {"mode": "live", "items": items, **fields}
        with patch.object(cli, "read_json", side_effect=lambda p: run if p == Path("run.json") else read(p)):
            return self.invoke("--mode", "from-report", "--input", "run.json", *args)

    def check_metrics(self, report, n):
        self.assertEqual(report["sampleSize"], n)
        self.assertEqual(set(report["metrics"]), METRICS)
        for m in report["metrics"].values():
            self.assertTrue({"numerator", "denominator", "sampleSize", "value"} <= m.keys())
            self.assertEqual(m["sampleSize"], n)

    def test_offline_mock_cli(self):
        proc = subprocess.run(
            [sys.executable, "-B", cli.__file__, "--mode", "offline-mock"],
            cwd=cli.ROOT, env={"PYTHONUTF8": "1"}, text=True, capture_output=True, check=True)
        report = json.loads(proc.stdout)
        self.check_metrics(report, 34)
        self.assertIn("离线模拟基线（非真实模型指标）", report["description"])
        self.assertEqual(report["counts"]["referenceNeedsAbstract"], 2)
        self.assertEqual(report["counts"]["validSuggestions"], 34)
        for key in ("avgLatencyMs", "totalUsage", "apiRequestSuccessRate"):
            self.assertIsNone(report["metrics"][key]["value"])
        self.assertFalse(report["warnings"])

    def test_task_detail_all_metrics(self):
        items = [
            {"reportId": "R0005", "route": "screen", "status": "failed", "errorCode": "INVALID_QUOTE"},
            {"reportId": "R0002", "status": "failed", "errorCode": "INVALID_MODEL_OUTPUT"},
            {"recordId": "lumen-03", "status": "suggested", "latencyMs": 200, "usage": None,
             "suggestion": {"decision": "待定", "quote": ""}},
            {"reportId": "R0001", "status": "suggested", "cacheHit": False,
             "suggestion": {"decision": "排除", "quote": "16 枚光照传感器"},
             "latencyMs": 100, "usage": USAGE},
            {"reportId": "R0004", "status": "failed", "errorCode": "LLM_TIMEOUT"},
            {"reportId": "R0006", "route": "needs_abstract", "status": "needs_abstract"},
            {"reportId": "R0008", "route": "fulltext_review", "status": "fulltext_review"},
        ]
        report = self.saved(items, usage={**USAGE, "reportedItems": 1})
        self.check_metrics(report, 5)
        expected = {
            "apiRequestSuccessRate": (4, 5, 4/5),
            "jsonParseSuccessRate": (3, 4, 3/4),
            "quoteLocatableRate": (2, 3, 2/3),
            "labelAgreementRate": (1, 2, 0.5),
            "falseExcludeCount": (1, 2, 1),
            "pendingRate": (1, 2, 0.5),
            "avgLatencyMs": (300, 2, 150),
            "totalUsage": (40, 1, {**USAGE, "reportedItems": 1}),
        }
        for name, values in expected.items():
            m = report["metrics"][name]
            self.assertEqual((m["numerator"], m["denominator"], m["value"]), values, name)
        warning = "样本量较小（N=5），本结果仅用于流程与接口连通性验证，不得宣称模型具备普遍科研准确率。"
        self.assertIn(warning, report["warnings"])
        self.assertIn("**" + warning + "**", cli.markdown(report))
        self.assertEqual(report["counts"]["emptyPendingQuotes"], 1)
        self.assertEqual(report["counts"]["locatedQuotes"], 1)

    def test_flat_export_rechecks_quotes_and_cache(self):
        report = self.saved([
            {"reportId": "R0004", "decision": "纳入", "quote": "分别为 1.6 和 2.8 勒克斯",
             "cacheHit": True, "latencyMs": 300, "usage": USAGE},
            {"reportId": "R0003", "decision": "排除", "quote": "读数趋于稳定", "usage": None},
            {"reportId": "R0001", "decision": "纳入", "quote": "16 枚传感器", "quoteLocatable": True},
            {"reportId": "R0005", "decision": "待定", "quote": "   "},
            {"reportId": "R0002", "status": "running"},
        ])
        self.check_metrics(report, 4)
        m = report["metrics"]
        self.assertEqual(m["apiRequestSuccessRate"]["denominator"], 3)
        self.assertEqual(m["quoteLocatableRate"]["value"], 0.5)
        self.assertEqual(m["labelAgreementRate"]["value"], 0.5)
        self.assertEqual(m["falseExcludeCount"]["value"], 1)
        self.assertIsNone(m["avgLatencyMs"]["value"])
        self.assertIsNone(m["totalUsage"]["value"])
        self.assertIn("未提供", m["totalUsage"]["note"])
        self.assertEqual(report["counts"]["errors"], {"INVALID_QUOTE": 2})

    def test_custom_dataset_usage_and_zero_latency(self):
        args = ("--dataset", str(cli.DEFAULT_DATASET))
        items = [{"id": s["id"], "decision": s["referenceDecision"], "quote": s["keyEvidence"],
                  "latencyMs": 0, "usage": USAGE} for s in DATA["samples"][:2]]
        metrics = self.saved(items, *args)["metrics"]
        self.assertEqual(metrics["avgLatencyMs"]["value"], 0)
        self.assertEqual(metrics["totalUsage"]["value"],
                         dict(promptTokens=66, completionTokens=14, totalTokens=80, reportedItems=2))
        self.assertEqual(metrics["labelAgreementRate"]["value"], 1)
        for item in items:
            item.pop("usage")
        summary = {**USAGE, "reportedItems": 1}
        self.assertEqual(self.saved(items, *args, usage=summary)["metrics"]["totalUsage"]["value"], summary)

    def test_reject_misalignment(self):
        for rows in ([{"reportId": "wrong"}], [{"reportId": "R0001"}] * 2,
                     [{"reportId": "R0001", "abstractText": "另一版本"}]):
            with self.subTest(rows=rows), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                self.saved(rows)

    def test_mock_export_cannot_claim_usage(self):
        report = self.saved([{"reportId": "R0003", "decision": "待定", "quote": "",
                              "usage": USAGE, "latencyMs": 20}], mode="mock")
        self.assertIn("非真实模型指标", report["description"])
        self.assertIsNone(report["metrics"]["totalUsage"]["value"])
        self.assertIsNone(report["metrics"]["avgLatencyMs"]["value"])

    def test_live_requires_both_explicit_flags(self):
        for args in ([], ["--max-calls", "1"], ["--confirm-live"],
                     ["--confirm-live", "--max-calls", "0"],
                     ["--confirm-live", "--max-calls", "-1"],
                     ["--confirm", "--max-calls", "1"]):
            err = StringIO()
            with self.subTest(args=args), patch.object(cli, "run_screening") as adapter, redirect_stderr(err):
                with self.assertRaises(SystemExit) as exc:
                    cli.main(["--mode", "live", *args])
                self.assertNotEqual(exc.exception.code, 0)
                self.assertIn("--confirm-live", err.getvalue())
                adapter.assert_not_called()

    def test_budget_includes_failed_attempts_without_retries(self):
        def fake(**kwargs):
            self.assertEqual(os.environ["RESEARCH_LLM_MAX_RETRIES"], "0")
            self.assertEqual(set(kwargs["record"]), {"title", "abstractText"})
            raise screening.ScreeningError("LLM_TIMEOUT", "synthetic timeout")

        with patch.object(screening, "is_live_configured", return_value=True), \
                patch.object(screening, "screen_one_with_meta", side_effect=fake) as adapter, \
                patch.dict(os.environ, RESEARCH_LLM_MAX_RETRIES="4"):
            report = self.invoke("--mode", "live", "--confirm-live", "--max-calls", "2")
            self.assertEqual(adapter.call_count, 2)
            self.assertEqual(os.environ["RESEARCH_LLM_MAX_RETRIES"], "4")
        self.assertEqual(report["metrics"]["apiRequestSuccessRate"]["value"], 0)
        self.assertIsNone(report["metrics"]["jsonParseSuccessRate"]["value"])
        self.assertEqual(report["counts"]["errors"], {"LLM_TIMEOUT": 2})


if __name__ == "__main__":
    unittest.main()
