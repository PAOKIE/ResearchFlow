"""Unit tests for P3 comparison, research-gap analysis and export helpers.

All fixtures are local synthetic structured extraction records; no network or
external LLM calls are made.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import unittest
from unittest import mock

import openpyxl

from workbench.services import comparison, export_utils, research_gap


# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------

def _field(name, value, **overrides):
    record = {
        "fieldName": name,
        "value": value,
        "status": "reported",
        "pageNumber": 2,
        "quote": value if isinstance(value, str) else str(value),
    }
    record.update(overrides)
    return record


def _main_documents():
    paper_a = {
        "documentId": "docA",
        "reportId": "R1001",
        "title": "基于MLP的差压传感器温度补偿",
        "year": 2021,
        "fields": [
            _field("research_question", "如何补偿MEMS压阻式差压传感器温度漂移？",
                   pageNumber=1, quote="本文研究温度漂移补偿"),
            _field("sensor_type", "MEMS 压阻式差压传感器",
                   pageNumber=1, quote="MEMS压阻式差压传感器"),
            _field("pressure_mode", "差压", pageNumber=1, quote="差压测量"),
            _field("algorithm", "MLP", pageNumber=2, quote="采用MLP神经网络"),
            _field("core_method", "离线温度补偿", pageNumber=2, quote="静态离线标定流程"),
            _field("input_features", "温度、桥路输出", pageNumber=2, quote="输入为温度与输出"),
            _field("online_update", "否", pageNumber=3, quote="不支持在线更新"),
            _field("validation", "恒温箱静态标定", pageNumber=3, quote="恒温箱静态标定"),
            _field("sensor_range", "0-10 kPa", pageNumber=2, quote="量程0-10 kPa"),
            _field("temperature_range", "-40~85 ℃", pageNumber=2, quote="工作温度-40到85℃"),
            _field("metric", "RMSE", pageNumber=3, quote="以RMSE评价"),
            _field("raw_result", "0.08", unit="%FS", pageNumber=3, quote="RMSE 0.08 %FS"),
            _field("conditions", "恒温箱静态标定", pageNumber=3, quote="恒温箱静态标定"),
            _field("deployment_platform", "PC 离线", pageNumber=4, quote="仅PC离线处理"),
            _field("actually_deployed", "否", pageNumber=4, quote="尚未实际部署"),
            _field("evidence_role", "核心研究"),
            _field("real_bench_experiment", "是", pageNumber=2, quote="真实台架实验"),
            _field("independent_test_set", "是", pageNumber=3, quote="独立测试集"),
            _field("cross_device_validation", "否", pageNumber=4, quote="未做跨器件验证"),
            _field("cross_time_validation", "否", pageNumber=4, quote="未做跨时间验证"),
            _field("long_term_drift", "否", pageNumber=4, quote="未报告长期漂移"),
            _field("reference_sampling_overhead", "未报告", status="not_reported"),
            _field("author_limitations", "仅在单一温度箱静态标定，未进行部署后在线验证。",
                   pageNumber=4, quote="局限：仅在单一温度箱静态标定。"),
        ],
        "experiments": [],
    }
    paper_b = {
        "documentId": "docB",
        "reportId": "R1002",
        "title": "RLS-RBF部署后在线自适应校准",
        "year": 2023,
        "fields": [
            _field("research_question", "如何在部署后在线补偿长期漂移？",
                   pageNumber=1, quote="部署后在线补偿"),
            _field("sensor_type", "MEMS 差压传感器", pageNumber=1, quote="MEMS差压传感器"),
            _field("pressure_mode", "差压", pageNumber=1, quote="差压"),
            _field("algorithm", "RLS+RBF", pageNumber=2, quote="RLS与RBF网络"),
            _field("core_method", "部署后在线自适应校准", pageNumber=2, quote="在线自适应校准"),
            _field("input_features", "温度、桥路输出、历史残差",
                   pageNumber=2, quote="输入特征包括温度"),
            _field("online_update", "支持", pageNumber=2, quote="支持部署后在线更新"),
            _field("validation", "真实台架长期测试", pageNumber=3, quote="真实台架长期测试"),
            _field("sensor_range", "0-10 kPa", pageNumber=2, quote="量程0-10 kPa"),
            _field("temperature_range", "-40~85 ℃", pageNumber=2, quote="工作温度-40~85℃"),
            _field("metric", "RMSE", pageNumber=3, quote="以RMSE评价"),
            _field("raw_result", "12.4", unit="Pa", pageNumber=3, quote="RMSE 12.4 Pa"),
            _field("conditions", "恒温箱静态标定", pageNumber=3, quote="恒温箱静态标定"),
            _field("deployment_platform", "STM32F407", pageNumber=4, quote="部署平台为STM32F407"),
            _field("mcu", "STM32F407", pageNumber=4, quote="主控STM32F407"),
            _field("parameter_count", "1200", pageNumber=4, quote="参数量1200"),
            _field("flash", "48 KB", pageNumber=4, quote="Flash 48KB"),
            _field("ram", "12 KB", pageNumber=4, quote="RAM 12KB"),
            _field("inference_speed", "2.1 ms", pageNumber=4, quote="推理耗时2.1ms"),
            _field("power", "18 mW", pageNumber=4, quote="功耗18mW"),
            _field("actually_deployed", "是", pageNumber=4, quote="已在设备上实际部署"),
            _field("evidence_role", "核心研究"),
            _field("real_bench_experiment", "是", pageNumber=3, quote="真实台架"),
            _field("independent_test_set", "是", pageNumber=3, quote="独立测试集"),
            _field("cross_device_validation", "否", pageNumber=4, quote="未做跨器件验证"),
            _field("cross_time_validation", "否", pageNumber=4, quote="未做跨时间验证"),
            _field("long_term_drift", "否", pageNumber=4, quote="未报告长期漂移"),
            _field("reference_sampling_overhead", "每 5 分钟 1 次参考采样",
                   pageNumber=4, quote="参考采样每5分钟一次"),
        ],
        "experiments": [],
    }
    paper_c = {
        "documentId": "docC",
        "reportId": "R1003",
        "title": "SVR仿真温漂拟合",
        "year": 2024,
        "fields": [
            _field("sensor_type", "差压传感器（仿真模型）", pageNumber=1, quote="仿真模型"),
            _field("pressure_mode", "差压", pageNumber=1, quote="差压"),
            _field("algorithm", "SVR", pageNumber=2, quote="采用SVR"),
            _field("core_method", "仿真数据离线拟合", pageNumber=2, quote="仿真数据离线拟合"),
            _field("online_update", "否", pageNumber=2, quote="仅离线"),
            _field("validation", "有限元仿真", pageNumber=2, quote="有限元仿真"),
            _field("sensor_range", "0-10 kPa", pageNumber=2, quote="量程0-10 kPa"),
            _field("temperature_range", "-20~60 ℃", pageNumber=2, quote="-20到60℃"),
            _field("metric", "MAE", pageNumber=3, quote="以MAE评价"),
            _field("raw_result", "12.4", unit="Pa", pageNumber=3, quote="MAE 12.4 Pa"),
            _field("conditions", "仿真工况", pageNumber=3, quote="仿真工况"),
            _field("actually_deployed", "否", pageNumber=4, quote="未部署"),
            _field("real_bench_experiment", "否", pageNumber=2, quote="仿真而非实测"),
            _field("cross_device_validation", "未报告", status="not_reported"),
            _field("evidence_role", "方法旁证"),
        ],
        "experiments": [],
    }
    return [paper_a, paper_b, paper_c]


def _comparable_documents(raw_b="12.4", unit_b="Pa", metric_b="RMSE"):
    common = {
        "sensor_type": "MEMS 差压传感器",
        "pressure_mode": "差压",
        "sensor_range": "0-10 kPa",
        "temperature_range": "-40~85 ℃",
        "conditions": "恒温箱静态标定",
        "real_bench_experiment": "是",
        "cross_device_validation": "否",
        "independent_test_set": "是",
        "evidence_role": "核心研究",
    }

    def build(doc_id, report_id, title, year, metric, raw, unit, algorithm):
        fields = []
        for key, value in common.items():
            fields.append(_field(key, value, pageNumber=2, quote=value))
        fields.extend([
            _field("metric", metric, pageNumber=3, quote=f"{metric} {raw} {unit}"),
            _field("raw_result", raw, unit=unit, pageNumber=3, quote=f"{metric} {raw} {unit}"),
            _field("algorithm", algorithm, pageNumber=2, quote=algorithm),
        ])
        return {
            "documentId": doc_id, "reportId": report_id, "title": title,
            "year": year, "fields": fields, "experiments": [],
        }

    return [
        build("docA", "R1001", "论文A", 2021, "RMSE", "0.08", "%FS", "MLP"),
        build("docB", "R1002", "论文B", 2023, metric_b, raw_b, unit_b, "RLS+RBF"),
    ]


def _extraction_records():
    return [
        {
            "documentId": "ex1",
            "reportId": "R2001",
            "title": "压差传感器温度补偿测试记录",
            "year": 2023,
            "fields": [
                _field("sensor_type", "MEMS 压阻式差压传感器",
                       pageNumber=1, quote="研究MEMS压阻式差压传感器",
                       verificationStatus="accepted"),
                _field("sensor_range", "0-10 kPa", pageNumber=2, quote="量程0-10 kPa",
                       verificationStatus="pending"),
                _field("raw_result", "0.08", unit="%FS", normalizedValue=8.0,
                       normalizedUnit="Pa", pageNumber=3, quote="RMSE为0.08 %FS",
                       verificationStatus="pending"),
                _field("missing_field", 0, status="not_reported",
                       pageNumber=None, quote=None, verificationStatus="pending"),
                _field("notes", "包含|竖线与\n换行", pageNumber=4, quote="中文引句|竖线",
                       verificationStatus="edited"),
            ],
            "experiments": [
                {"experimentId": "EXP1", "name": "静态标定",
                 "fields": [], "results": []},
            ],
        },
        {
            "documentId": "ex2",
            "reportId": "R2002",
            "title": "公式注入与数值边界测试",
            "year": 2024,
            "fields": [
                _field("metric", "=1+1", pageNumber=1, quote="@SUM(A1)"),
                _field("raw_result", "+1+1", unit="Pa", normalizedValue="-2+3",
                       pageNumber=2, quote="=CMD|' /C calc'!A0"),
                _field("sensor_range", "-12.4", pageNumber=3, quote="负数值应保留"),
            ],
            "experiments": [],
        },
    ]


# ---------------------------------------------------------------------------
# Comparison tests
# ---------------------------------------------------------------------------

class ComparisonMatrixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.documents = _main_documents()
        cls.result = comparison.run_comparison(cls.documents, title="传感器多论文对比")

    def test_four_matrices_and_exact_columns(self):
        expected_columns = {
            "methods": ["论文", "年份", "研究问题", "传感器类型", "压力模式", "算法名称",
                        "核心方法", "输入特征", "在线更新能力", "验证方式", "原文出处"],
            "performance": ["论文", "算法", "传感器量程", "温度范围", "评价指标",
                            "原始结果", "统一单位结果", "实验条件", "可比性状态及理由", "原文出处"],
            "deployment": ["论文", "部署平台", "MCU 型号", "参数量", "Flash", "RAM",
                           "推理速度", "功耗", "是否实际部署", "原文出处"],
            "evidence": ["论文", "证据角色", "真实台架实验", "独立测试集", "跨器件验证",
                         "跨时间验证", "长期漂移报告", "参考采样开销", "原文出处"],
        }
        self.assertEqual(set(self.result["matrices"]), set(expected_columns))
        for name, columns in expected_columns.items():
            matrix = self.result["matrices"][name]
            self.assertEqual(matrix["columns"], columns)
            self.assertEqual(matrix["columnKeys"], [item["key"] for item in matrix["columnDefs"]])
            self.assertIn("rows", matrix)
        self.assertEqual(self.result["title"], "传感器多论文对比")
        self.assertEqual(self.result["documentCount"], 3)
        self.assertEqual(len(self.result["matrices"]["methods"]["rows"]), 3)
        self.assertEqual(len(self.result["matrices"]["deployment"]["rows"]), 3)
        self.assertEqual(len(self.result["matrices"]["evidence"]["rows"]), 3)
        self.assertEqual(len(self.result["matrices"]["performance"]["rows"]), 3)
        self.assertEqual(self.result["matrixNames"], list(comparison.MATRIX_NAMES))

    def test_rows_use_real_values_and_have_evidence(self):
        methods_rows = self.result["matrices"]["methods"]["rows"]
        by_report = {row["reportId"]: row for row in methods_rows}
        self.assertEqual(by_report["R1001"]["algorithm"], "MLP")
        self.assertEqual(by_report["R1002"]["algorithm"], "RLS+RBF")
        self.assertEqual(by_report["R1003"]["algorithm"], "SVR")
        self.assertEqual(by_report["R1001"]["sensorType"], "MEMS 压阻式差压传感器")
        self.assertEqual(by_report["R1001"]["onlineUpdate"], "否")
        self.assertEqual(by_report["R1002"]["onlineUpdate"], "支持")
        self.assertEqual(by_report["R1001"]["year"], 2021)
        # Chinese aliases and snake_case aliases exist.
        self.assertEqual(by_report["R1001"]["论文"], "基于MLP的差压传感器温度补偿")
        self.assertEqual(by_report["R1001"]["algorithm_name"], "MLP")
        # Every reported row carries citations with report ID + page + quote.
        for row in methods_rows:
            self.assertTrue(row["evidence"])
            self.assertIn(row["reportId"], row["source"])
            for citation in row["evidence"]:
                self.assertEqual(citation["reportId"], row["reportId"])
                self.assertIsInstance(citation["pageNumber"], int)
                self.assertTrue(citation["quote"])
            self.assertIn("source", row["cells"])
        # Missing values are explicit 未报告, not zero.
        self.assertEqual(by_report["R1003"]["researchQuestion"], "未报告")
        self.assertEqual(by_report["R1003"]["pressureMode"], "差压")
        self.assertEqual(by_report["R1001"]["inputFeatures"], "温度、桥路输出")

    def test_deployment_and_evidence_matrices(self):
        deployment = {row["reportId"]: row for row in self.result["matrices"]["deployment"]["rows"]}
        self.assertEqual(deployment["R1002"]["mcu"], "STM32F407")
        self.assertEqual(deployment["R1002"]["flash"], "48 KB")
        self.assertEqual(deployment["R1002"]["ram"], "12 KB")
        self.assertEqual(deployment["R1002"]["inferenceSpeed"], "2.1 ms")
        self.assertEqual(deployment["R1002"]["power"], "18 mW")
        self.assertEqual(deployment["R1002"]["actuallyDeployed"], "是")
        self.assertEqual(deployment["R1001"]["actuallyDeployed"], "否")
        self.assertEqual(deployment["R1003"]["mcu"], "未报告")

        evidence = {row["reportId"]: row for row in self.result["matrices"]["evidence"]["rows"]}
        self.assertEqual(evidence["R1001"]["evidenceRole"], "核心研究")
        self.assertEqual(evidence["R1003"]["evidenceRole"], "方法旁证")
        self.assertEqual(evidence["R1001"]["realBenchExperiment"], "是")
        self.assertEqual(evidence["R1003"]["realBenchExperiment"], "否")
        self.assertEqual(evidence["R1001"]["crossDeviceValidation"], "否")
        self.assertEqual(evidence["R1003"]["crossDeviceValidation"], "未报告")
        self.assertEqual(evidence["R1002"]["referenceSamplingOverhead"], "每 5 分钟 1 次参考采样")

    def test_missing_never_becomes_zero(self):
        document = {
            "documentId": "d_zero", "reportId": "RZ", "title": "缺字段测试", "year": 2020,
            "fields": [
                _field("raw_result", 0, status="not_reported", pageNumber=None, quote=None),
                _field("flash", 0, status="not_reported"),
            ],
            "experiments": [],
        }
        result = comparison.run_comparison([document])
        row = result["matrices"]["deployment"]["rows"][0]
        self.assertEqual(row["flash"], "未报告")
        self.assertNotEqual(row["flash"], 0)
        self.assertEqual(row["flash_status"] if "flash_status" in row else row["fieldStatus"]["flash"],
                         "not_reported")
        perf = result["matrices"]["performance"]["rows"][0]
        self.assertEqual(perf["rawResult"], "未报告")
        self.assertEqual(perf["metric"], "未报告")
        self.assertEqual(perf["comparabilityStatus"], "insufficient_information")
        self.assertFalse(result["rankingAllowed"])
        self.assertTrue(result["rankingWarning"])

    def test_comparable_units_are_normalized_and_rank_allowed(self):
        result = comparison.run_comparison(_comparable_documents())
        rows = result["matrices"]["performance"]["rows"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["comparabilityStatus"], "comparable")
            self.assertIn("Pa", row["normalizedResult"])
        values = {row["reportId"]: row["normalizedValue"] for row in rows}
        self.assertAlmostEqual(values["R1001"], 8.0)
        self.assertAlmostEqual(values["R1002"], 12.4)
        self.assertTrue(result["rankingAllowed"])
        self.assertIsNone(result["rankingWarning"])
        self.assertTrue(result["matrices"]["performance"]["pairwiseComparable"])
        self.assertEqual(result["comparabilityCounts"]["comparable"], 2)

        # kPa <-> Pa conversion also works for absolute error units.
        kpa_docs = _comparable_documents(raw_b="0.012", unit_b="kPa")
        kpa_result = comparison.run_comparison(kpa_docs)
        kpa_rows = kpa_result["matrices"]["performance"]["rows"]
        self.assertTrue(kpa_result["rankingAllowed"])
        self.assertEqual(kpa_rows[1]["normalizedUnit"], "Pa")
        self.assertAlmostEqual(kpa_rows[1]["normalizedValue"], 12.0, places=6)

    def test_incomparable_records_block_ranking(self):
        # Paper B reports %Reading; Paper C reports %FS without any full-scale
        # context; Paper A reports Pa.  None may be directly ranked.
        docs = [
            {
                "documentId": "d1", "reportId": "R1", "title": "KPa论文", "year": 2022,
                "fields": [
                    _field("metric", "RMSE"), _field("sensor_range", "0-10 kPa"),
                    _field("temperature_range", "-40~85 ℃"), _field("conditions", "恒温箱"),
                    _field("raw_result", "0.012", unit="kPa"),
                ], "experiments": [],
            },
            {
                "documentId": "d2", "reportId": "R2", "title": "Reading论文", "year": 2023,
                "fields": [
                    _field("metric", "RMSE"),
                    _field("temperature_range", "-40~85 ℃"), _field("conditions", "恒温箱"),
                    _field("raw_result", "0.5", unit="%Reading"),
                ], "experiments": [],
            },
            {
                "documentId": "d3", "reportId": "R3", "title": "FS论文", "year": 2024,
                "fields": [
                    _field("metric", "RMSE"),
                    _field("temperature_range", "-40~85 ℃"), _field("conditions", "恒温箱"),
                    _field("raw_result", "0.08", unit="%FS"),
                ], "experiments": [],
            },
        ]
        result = comparison.run_comparison(docs)
        rows = result["matrices"]["performance"]["rows"]
        statuses = {row["reportId"]: row["comparabilityStatus"] for row in rows}
        self.assertFalse(result["rankingAllowed"])
        self.assertIsNotNone(result["rankingWarning"])
        self.assertIn("禁止", result["rankingWarning"])
        self.assertNotEqual(statuses["R2"], "comparable")
        self.assertNotEqual(statuses["R3"], "comparable")
        for row in rows:
            if row["comparabilityStatus"] in ("not_comparable", "insufficient_information"):
                self.assertEqual(row["normalizedResult"], "不适用")
                self.assertIsNone(row["normalizedValue"])
        self.assertIn("not_comparable", result["comparabilityCounts"])

        # %FS vs Pa without full-scale context must be insufficient, not ranked.
        no_fs = _comparable_documents()
        for field in no_fs[0]["fields"]:
            if field["fieldName"] == "sensor_range":
                field["status"] = "not_reported"
                field["value"] = None
        for field in no_fs[1]["fields"]:
            if field["fieldName"] == "sensor_range":
                field["status"] = "not_reported"
                field["value"] = None
        no_fs_result = comparison.run_comparison(no_fs)
        self.assertFalse(no_fs_result["rankingAllowed"])
        self.assertIn(
            "insufficient_information",
            {row["comparabilityStatus"] for row in no_fs_result["matrices"]["performance"]["rows"]},
        )

    def test_different_metric_families_never_ranked(self):
        docs = _comparable_documents(metric_b="MAE")
        # Make both otherwise identical and valid.
        docs[1]["fields"] = [
            item if item["fieldName"] != "metric" else {**item, "value": "MAE"}
            for item in docs[1]["fields"]
        ]
        result = comparison.run_comparison(docs)
        rows = result["matrices"]["performance"]["rows"]
        self.assertFalse(result["rankingAllowed"])
        self.assertEqual(rows[1]["comparabilityStatus"], "not_comparable")
        self.assertIn("指标不同", rows[1]["comparabilityReason"])
        self.assertEqual(rows[1]["normalizedResult"], "不适用")

    def test_builtin_fallback_when_comparability_module_unavailable(self):
        with mock.patch.object(comparison, "_load_comparability_module", return_value=(None, None)):
            comparable = comparison.run_comparison(_comparable_documents())
            self.assertTrue(comparable["rankingAllowed"])
            self.assertEqual(comparable["comparabilityEngine"]["mode"], "builtin_fallback")
            self.assertEqual(
                {row["comparabilityStatus"] for row in comparable["matrices"]["performance"]["rows"]},
                {"comparable"},
            )
            # %FS vs %Reading is never comparable in fallback either.
            docs = [
                {
                    "documentId": "1", "reportId": "R1", "title": "A", "year": 2022,
                    "fields": [_field("metric", "RMSE"), _field("raw_result", "0.08", unit="%FS"),
                               _field("sensor_range", "0-10 kPa")], "experiments": [],
                },
                {
                    "documentId": "2", "reportId": "R2", "title": "B", "year": 2023,
                    "fields": [_field("metric", "RMSE"), _field("raw_result", "1.0", unit="%Reading"),
                               _field("sensor_range", "0-10 kPa")], "experiments": [],
                },
            ]
            fallback = comparison.run_comparison(docs)
            self.assertFalse(fallback["rankingAllowed"])
            statuses = {row["reportId"]: row["comparabilityStatus"]
                        for row in fallback["matrices"]["performance"]["rows"]}
            self.assertEqual(statuses["R2"], "not_comparable")
            self.assertEqual(fallback["comparabilityEngine"]["mode"], "builtin_fallback")

    def test_comparability_fn_override(self):
        calls = []

        def blocker(record):
            calls.append(record["metric"])
            return {"status": "not_comparable", "reason": "自定义阻断：需人工复核"}

        result = comparison.run_comparison(_comparable_documents(), comparability_fn=blocker)
        self.assertTrue(calls)
        for row in result["matrices"]["performance"]["rows"]:
            self.assertEqual(row["comparabilityStatus"], "not_comparable")
            self.assertEqual(row["comparabilityReason"], "自定义阻断：需人工复核")
            self.assertEqual(row["comparabilitySource"], "comparability_fn")
        self.assertFalse(result["rankingAllowed"])
        self.assertTrue(result["rankingWarning"])

    def test_distributions_are_derived_from_real_input(self):
        dist = self.result["distributions"]
        self.assertEqual(dist["year"]["counts"], {"2021": 1, "2023": 1, "2024": 1})
        self.assertEqual(dist["researchMethod"]["counts"],
                         {"MLP": 1, "RLS+RBF": 1, "SVR": 1})
        self.assertEqual(dist["sensorType"]["counts"], {
            "MEMS 压阻式差压传感器": 1,
            "MEMS 差压传感器": 1,
            "差压传感器（仿真模型）": 1,
        })
        self.assertEqual(dist["validation"]["counts"], {
            "恒温箱静态标定": 1,
            "真实台架长期测试": 1,
            "有限元仿真": 1,
        })
        completeness = dist["fieldCompleteness"]
        self.assertEqual(completeness["docCount"], 3)
        self.assertEqual(len(completeness["heatmap"]), 3)
        self.assertEqual(len(completeness["dates"] if "dates" in completeness else completeness["documents"]), 3)
        for doc_cell, row in zip(completeness["documents"], completeness["heatmap"]):
            self.assertEqual(len(row), len(completeness["fields"]))
            self.assertTrue(all(value in (0, 1) for value in row))
            expected_rate = doc_cell["reported"] / doc_cell["total"]
            self.assertAlmostEqual(doc_cell["rate"], expected_rate)
            for key, value in doc_cell["cells"].items():
                self.assertEqual(value, 1 if doc_cell["statuses"][key] == "reported" else 0)
        self.assertEqual(completeness["rates"]["researchQuestion"], 2 / 3)
        self.assertEqual(completeness["rates"]["mcu"], 1 / 3)
        self.assertIn("fieldCompletenessHeatmap", dist)

        # Change input -> statistics must change accordingly (no hardcoding).
        mutated = copy.deepcopy(self.documents)
        mutated.append({
            "documentId": "docD", "reportId": "R1004", "title": "新增论文", "year": 2025,
            "fields": [
                _field("algorithm", "LSTM"), _field("sensor_type", "MEMS 差压传感器"),
                _field("validation", "独立测试集"), _field("research_question", "研究问题"),
                _field("sensor_range", "0-10 kPa"),
            ],
            "experiments": [],
        })
        updated = comparison.run_comparison(mutated)
        self.assertEqual(updated["distributions"]["year"]["counts"]["2025"], 1)
        self.assertEqual(updated["distributions"]["researchMethod"]["counts"]["LSTM"], 1)
        self.assertEqual(sum(updated["distributions"]["year"]["counts"].values()), 4)
        self.assertNotEqual(
            updated["distributions"]["fieldCompleteness"]["rates"],
            completeness["rates"],
        )

        # Custom field_names limits the heatmap columns.
        custom = comparison.run_comparison(
            self.documents, field_names=["algorithm", "flash", "custom_field"],
        )
        custom_fields = custom["distributions"]["fieldCompleteness"]["fieldKeys"]
        self.assertEqual(custom_fields, ["algorithm", "flash", "custom_field"])
        self.assertEqual(custom["distributions"]["fieldCompleteness"]["rates"]["algorithm"], 1.0)

    def test_domain_answers_are_grounded_in_evidence(self):
        answers = self.result["domainAnswers"]
        expected_keys = {
            "existingCompensationMethods", "onlineUpdateAfterDeployment",
            "offlineOptimizationOnly", "realDifferentialPressureSensor",
            "crossDeviceGeneralization", "mcuApplicability",
            "referenceSamplingBudgetControl",
        }
        self.assertEqual(set(answers), expected_keys)
        for entry in answers.values():
            self.assertIn("question", entry)
            self.assertIn("answer", entry)
            self.assertIn("status", entry)
            self.assertIn("evidence", entry)
            self.assertIn("documents", entry)

        methods = answers["existingCompensationMethods"]
        self.assertEqual(methods["status"], "supported")
        self.assertIn("MLP", methods["answer"])
        self.assertIn("RLS+RBF", methods["answer"])
        self.assertTrue(any(ev["reportId"] == "R1001" for ev in methods["evidence"]))

        online = answers["onlineUpdateAfterDeployment"]
        self.assertEqual(online["status"], "supported")
        self.assertIn("R1002", {doc["reportId"] for doc in online["documents"]})
        self.assertNotIn("R1001", {doc["reportId"] for doc in online["documents"]})
        self.assertIn("实际部署", online["answer"])

        offline = answers["offlineOptimizationOnly"]
        offline_reports = {doc["reportId"] for doc in offline["documents"]}
        self.assertIn("R1001", offline_reports)
        self.assertIn("R1003", offline_reports)
        self.assertNotIn("R1002", offline_reports)

        real_sensor = answers["realDifferentialPressureSensor"]
        self.assertEqual(real_sensor["status"], "supported")
        self.assertEqual({doc["reportId"] for doc in real_sensor["documents"]}, {"R1001", "R1002"})
        self.assertEqual(len(real_sensor["simulationOnlyDocuments"]), 1)

        cross = answers["crossDeviceGeneralization"]
        self.assertEqual(cross["counts"], {"yes": 0, "no": 2, "unknown": 1, "total": 3})
        self.assertEqual(cross["status"], "not_reported_in_selection")
        self.assertTrue(cross["evidence"] == [])
        self.assertIn("仅针对当前所选论文", cross["answer"])

        mcu = answers["mcuApplicability"]
        self.assertEqual(mcu["status"], "supported")
        mcu_b = [doc for doc in mcu["documents"] if doc["reportId"] == "R1002"][0]
        self.assertEqual(mcu_b["metrics"]["MCU"], "STM32F407")
        self.assertEqual(mcu_b["metrics"]["Flash"], "48 KB")
        self.assertEqual(mcu_b["metrics"]["推理速度"], "2.1 ms")

        ref = answers["referenceSamplingBudgetControl"]
        self.assertEqual(ref["status"], "supported")
        self.assertEqual({doc["reportId"] for doc in ref["documents"]}, {"R1002"})
        self.assertTrue(any("参考采样" in str(ev.get("quote")) for ev in ref["evidence"]))

    def test_no_documents_is_safe(self):
        result = comparison.run_comparison([])
        self.assertEqual(result["documentCount"], 0)
        for matrix in result["matrices"].values():
            self.assertEqual(matrix["rows"], [])
        self.assertFalse(result["rankingAllowed"])
        self.assertTrue(result["rankingWarning"])
        self.assertEqual(result["distributions"]["year"]["counts"], {})
        self.assertEqual(result["distributions"]["fieldCompleteness"]["docCount"], 0)
        for entry in result["domainAnswers"].values():
            self.assertEqual(entry["status"], "not_reported_in_selection")

    def test_extraction_schema_output_is_supported(self):
        """Flat extract_document fields + evidenceMap + experiments metadata."""
        doc1 = {
            "documentId": "d1", "reportId": "R1", "title": "MLP温补研究",
            "docType": "research_paper", "templateId": "sensor_ml_v1",
            "experiments": [{"experimentId": "EXP1", "label": "静态标定",
                             "experimentType": "bench", "conditions": "恒温箱静态标定"}],
            "evidenceMap": {
                "E1": {"evidenceId": "E1", "pageNumber": 1, "section": "Abstract",
                       "text": "本文研究MEMS压阻式差压传感器", "quote": "本文研究MEMS压阻式差压传感器"},
            },
            "fields": [
                {"field": "sensor_type", "label": "传感器类型", "experimentId": "EXP1",
                 "status": "reported", "value": "MEMS 压阻式差压传感器",
                 "quote": "本文研究MEMS压阻式差压传感器", "pageNumber": 1,
                 "evidenceId": "E1", "verificationStatus": "pending"},
                {"field": "measurement_range", "label": "量程/压力范围", "experimentId": "EXP1",
                 "status": "reported", "value": "0-10 kPa", "quote": "量程0-10 kPa",
                 "pageNumber": 2, "verificationStatus": "pending"},
                {"field": "temperature_range", "label": "温度范围", "experimentId": "EXP1",
                 "status": "reported", "value": "-40~85 ℃", "quote": "-40~85℃",
                 "pageNumber": 2, "verificationStatus": "pending"},
                {"field": "algorithm_type", "label": "算法类型", "experimentId": "EXP1",
                 "status": "reported", "value": ["MLP"], "quote": "采用MLP",
                 "pageNumber": 2, "verificationStatus": "pending"},
                {"field": "experiment_type", "label": "实验类型", "experimentId": "EXP1",
                 "status": "reported", "value": "bench", "quote": "真实台架实验",
                 "pageNumber": 2, "verificationStatus": "pending"},
                {"field": "test_conditions", "label": "测试条件", "experimentId": "EXP1",
                 "status": "reported", "value": "恒温箱静态标定", "quote": "恒温箱静态标定",
                 "pageNumber": 2, "verificationStatus": "pending"},
                {"field": "validation_methods", "label": "验证方式", "experimentId": "EXP1",
                 "status": "reported", "value": ["跨器件", "独立测试"], "quote": "跨器件与独立测试",
                 "pageNumber": 3, "verificationStatus": "pending"},
                {"field": "rmse", "label": "均方根误差 (RMSE)", "experimentId": "EXP1",
                 "status": "reported", "value": "0.08 %FS", "rawValue": "0.08 %FS",
                 "numericValue": 0.08, "unit": "%FS", "quote": "RMSE 0.08 %FS",
                 "pageNumber": 3, "verificationStatus": "pending"},
                {"field": "mcu_platform", "label": "MCU/嵌入式平台", "experimentId": "EXP1",
                 "status": "reported", "value": "STM32F407", "quote": "部署在STM32F407",
                 "pageNumber": 4, "verificationStatus": "pending"},
                {"field": "flash_usage", "label": "Flash 占用", "experimentId": "EXP1",
                 "status": "reported", "value": "48 KB", "numericValue": 48, "unit": "KB",
                 "quote": "Flash 48KB", "pageNumber": 4, "verificationStatus": "pending"},
                {"field": "ram_usage", "label": "RAM 占用", "experimentId": "EXP1",
                 "status": "reported", "value": "12 KB", "numericValue": 12, "unit": "KB",
                 "quote": "RAM 12KB", "pageNumber": 4, "verificationStatus": "pending"},
                {"field": "author_limitations", "label": "作者报告的局限", "experimentId": "EXP1",
                 "status": "reported", "value": ["仅在单一温度箱标定"],
                 "quote": "局限：仅在单一温度箱标定", "pageNumber": 4,
                 "verificationStatus": "pending"},
            ],
        }
        result = comparison.run_comparison([doc1])
        methods = result["matrices"]["methods"]["rows"][0]
        self.assertEqual(methods["algorithm"], "MLP")
        self.assertEqual(methods["sensorType"], "MEMS 压阻式差压传感器")
        performance_rows = result["matrices"]["performance"]["rows"]
        self.assertEqual(len(performance_rows), 1)
        perf = performance_rows[0]
        self.assertEqual(perf["metric"], "RMSE")
        self.assertEqual(perf["rawResult"], "0.08 %FS")
        self.assertEqual(perf["experimentId"], "EXP1")
        self.assertIn("p.3", perf["source"])
        deployment = result["matrices"]["deployment"]["rows"][0]
        self.assertEqual(deployment["mcu"], "STM32F407")
        self.assertEqual(deployment["deploymentPlatform"], "STM32F407")
        self.assertEqual(deployment["flash"], "48 KB")
        evidence_row = result["matrices"]["evidence"]["rows"][0]
        self.assertEqual(evidence_row["evidenceRole"], "核心研究")
        self.assertEqual(evidence_row["realBenchExperiment"], "是")
        self.assertEqual(evidence_row["crossDeviceValidation"], "是")
        self.assertEqual(evidence_row["independentTestSet"], "是")
        # Flat fields with experimentId are grouped under the experiment once.
        normalized = comparison.normalize_document(doc1)
        self.assertEqual(len(normalized["experiments"]), 1)
        self.assertGreater(len(normalized["experiments"][0]["fields"]), 5)
        self.assertEqual(
            research_gap.analyze_research_gaps([doc1])["authorLimitations"][0]["text"],
            "仅在单一温度箱标定",
        )


# ---------------------------------------------------------------------------
# Research gap tests
# ---------------------------------------------------------------------------

class ResearchGapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.documents = _main_documents()
        cls.matrices = comparison.run_comparison(cls.documents)["matrices"]
        cls.gaps = research_gap.analyze_research_gaps(cls.documents, cls.matrices)

    def test_three_layers_are_strictly_separated(self):
        gaps = self.gaps
        self.assertIn("authorLimitations", gaps)
        self.assertIn("evidenceObservations", gaps)
        self.assertIn("aiHypotheses", gaps)
        self.assertTrue(gaps["layersSeparated"])
        self.assertEqual(gaps["layers"]["A"]["count"], len(gaps["authorLimitations"]))
        self.assertEqual(gaps["layers"]["B"]["count"], len(gaps["evidenceObservations"]))
        self.assertEqual(gaps["layers"]["C"]["count"], len(gaps["aiHypotheses"]))
        # Layer A only from actual author limitation fields and always cited.
        self.assertEqual(len(gaps["authorLimitations"]), 1)
        limitation = gaps["authorLimitations"][0]
        self.assertEqual(limitation["reportId"], "R1001")
        self.assertEqual(limitation["sourceType"], "author_statement")
        self.assertTrue(limitation["evidence"])
        self.assertEqual(limitation["evidence"][0]["pageNumber"], 4)
        self.assertIn("局限", limitation["evidence"][0]["quote"])
        # Layer B are explicitly labelled statistical observations of this selection.
        for obs in gaps["evidenceObservations"]:
            self.assertEqual(obs["layer"], "B")
            self.assertEqual(obs["kind"], "statistical_observation")
            self.assertTrue(obs["isStatisticalObservation"])
            self.assertIn("不代表整个研究领域不存在", obs["scopeNote"])
            self.assertIn("不代表整个研究领域不存在", obs["statement"])
            self.assertIn("仅针对当前知识库所选论文", obs["statement"])
        # Layer C are explicitly hypotheses labelled hypothesis_to_verify.
        for hypothesis in gaps["aiHypotheses"]:
            self.assertEqual(hypothesis["status"], "hypothesis_to_verify")
            self.assertEqual(hypothesis["kind"], "hypothesis_to_verify")
            self.assertEqual(hypothesis["layer"], "C")
            self.assertTrue(hypothesis["requiresHumanVerification"])
            self.assertTrue(hypothesis["derivedFrom"])
            self.assertTrue(hypothesis["evidenceRefs"])
        # The three layer arrays do not duplicate each other's contents.
        self.assertFalse(
            {item["id"] for item in gaps["authorLimitations"]}
            & {item["id"] for item in gaps["evidenceObservations"]}
        )
        self.assertFalse(
            {item["id"] for item in gaps["evidenceObservations"]}
            & {item["id"] for item in gaps["aiHypotheses"]}
        )

    def test_coverage_and_missing_engineering_observations_match_input(self):
        obs_by_metric = {
            obs["metric"]: obs for obs in self.gaps["evidenceObservations"]
            if obs["category"] == "coverage"
        }
        self.assertEqual(obs_by_metric["cross_device_validation_coverage"]["counts"],
                         {"yes": 0, "no": 2, "unknown": 1, "total": 3, "reported": 2})
        self.assertEqual(obs_by_metric["online_update_coverage"]["counts"],
                         {"yes": 1, "no": 2, "unknown": 0, "total": 3, "reported": 3})
        self.assertEqual(obs_by_metric["actual_deployment_coverage"]["counts"],
                         {"yes": 1, "no": 2, "unknown": 0, "total": 3, "reported": 3})
        self.assertEqual(obs_by_metric["real_bench_experiment_coverage"]["counts"],
                         {"yes": 2, "no": 1, "unknown": 0, "total": 3, "reported": 3})
        # Unknown fields are not counted as "no".
        self.assertEqual(obs_by_metric["cross_device_validation_coverage"]["counts"]["unknown"], 1)
        self.assertEqual(obs_by_metric["reference_sampling_overhead_coverage"]["counts"]["yes"], 1)
        self.assertEqual(obs_by_metric["reference_sampling_overhead_coverage"]["counts"]["unknown"], 2)

        missing = [obs for obs in self.gaps["evidenceObservations"]
                   if obs["category"] == "missing_engineering_metrics"][0]
        self.assertEqual(missing["metric"], "missing_engineering_metrics")
        self.assertEqual(missing["missingByField"]["deploymentPlatform"]["missing"], 1)
        self.assertEqual(missing["missingByField"]["mcu"]["missing"], 2)
        self.assertEqual(missing["missingByField"]["flash"]["missing"], 2)
        self.assertEqual(missing["missingByField"]["ram"]["missing"], 2)
        self.assertEqual(missing["missingByField"]["inferenceSpeed"]["missing"], 2)
        self.assertEqual(missing["missingByField"]["power"]["missing"], 2)
        self.assertEqual(missing["missingByField"]["actuallyDeployed"]["missing"], 0)
        self.assertIn("mcu", missing["missingMetrics"])
        self.assertNotIn("actuallyDeployed", missing["missingMetrics"])
        self.assertIn("Flash", missing["statement"])
        self.assertIn("RAM", missing["statement"])

        divergence = [obs for obs in self.gaps["evidenceObservations"]
                      if obs["category"] == "divergence"]
        metrics = {obs["metric"] for obs in divergence}
        self.assertIn("online_update_divergence", metrics)
        self.assertIn("actual_deployment_coverage", {
            obs.get("metric") for obs in self.gaps["evidenceObservations"]
        })
        online_div = [obs for obs in divergence if obs["metric"] == "online_update_divergence"][0]
        self.assertEqual(online_div["counts"], {"yes": 1, "no": 2, "total": 3})

        # Changing the selected papers changes the observations.
        one = research_gap.analyze_research_gaps(
            [self.documents[1]], comparison.run_comparison([self.documents[1]])["matrices"],
        )
        one_coverage = {obs["metric"]: obs for obs in one["evidenceObservations"]
                        if obs["category"] == "coverage"}
        self.assertEqual(one_coverage["cross_device_validation_coverage"]["counts"]["total"], 1)
        self.assertEqual(one_coverage["cross_device_validation_coverage"]["counts"]["no"], 1)
        self.assertEqual(one_coverage["online_update_coverage"]["counts"]["yes"], 1)
        self.assertEqual(one["authorLimitations"], [])

    def test_scope_disclaimer_and_no_forbidden_words(self):
        self.assertTrue(self.gaps["scope"]["knowledgeBaseOnly"])
        self.assertEqual(self.gaps["scope"]["documentCount"], 3)
        self.assertIn("不代表整个研究领域不存在", self.gaps["disclaimer"])
        self.assertIn("不代表整个研究领域不存在", self.gaps["scopeNote"])
        self.assertEqual(set(self.gaps["scope"]["documentIds"]), {"docA", "docB", "docC"})
        dump = json.dumps(self.gaps["aiHypotheses"], ensure_ascii=False)
        for phrase in ("全球首次", "绝对创新", "必然发表", "首次提出", "填补空白"):
            self.assertNotIn(phrase, dump)
        self.assertTrue(self.gaps["forbiddenTermCheck"]["passed"])
        for hypothesis in self.gaps["aiHypotheses"]:
            self.assertEqual(research_gap.validate_forbidden_terms(hypothesis["text"]), [])
            self.assertEqual(hypothesis["status"], "hypothesis_to_verify")

    def test_rule_hypotheses_cover_observed_gaps(self):
        texts = "\n".join(item["text"] for item in self.gaps["aiHypotheses"])
        self.assertIn("跨器件", texts)
        self.assertIn("在线更新", texts)
        self.assertIn("MCU", texts)
        self.assertIn("参考采样", texts)
        self.assertTrue(all(item["source"] == "rule_based" for item in self.gaps["aiHypotheses"]))
        self.assertTrue(all(item["evidence"] for item in self.gaps["aiHypotheses"]))

    def test_forbidden_terms_sanitizer_and_validator(self):
        raw = "该方法是全球首次提出、绝对创新且必然发表，属于颠覆性创新。"
        found = research_gap.validate_forbidden_terms(raw)
        self.assertIn("全球首次", found)
        self.assertIn("绝对创新", found)
        self.assertIn("必然发表", found)
        cleaned = research_gap.sanitize_hypothesis_text(raw)
        self.assertNotIn("全球首次", cleaned)
        self.assertNotIn("绝对创新", cleaned)
        self.assertNotIn("必然发表", cleaned)
        self.assertNotIn("颠覆性创新", cleaned)
        self.assertTrue(cleaned.strip())
        self.assertEqual(research_gap.validate_forbidden_terms(cleaned), [])
        # Idempotent.
        self.assertEqual(research_gap.sanitize_hypothesis_text(cleaned), cleaned)
        # Pure exaggeration falls back to cautious neutral wording.
        fallback = research_gap.sanitize_hypothesis_text("全球首次 绝对创新 必然发表")
        self.assertTrue(fallback)
        self.assertEqual(research_gap.validate_forbidden_terms(fallback), [])
        english = research_gap.sanitize_hypothesis_text(
            "This is the world's first guaranteed publication and a revolutionary breakthrough."
        )
        self.assertEqual(research_gap.validate_forbidden_terms(english), [])

    def test_live_completer_requires_explicit_confirmation(self):
        calls = []

        def fake_completer(prompt):
            calls.append(prompt)
            self.assertIsInstance(prompt, str)
            return json.dumps([
                {"hypothesis": "该方法是全球首次提出的绝对创新方法，必然发表。",
                 "rationale": "基于证据观察，必然发表。"},
            ], ensure_ascii=False)

        skipped = research_gap.analyze_research_gaps(
            self.documents, self.matrices, completer=fake_completer, confirmed_live=False,
        )
        self.assertEqual(calls, [])
        self.assertFalse(skipped["liveEnhancement"]["used"])
        self.assertEqual(skipped["liveEnhancement"]["reason"], "confirmed_live_required")
        self.assertTrue(all(item["source"] == "rule_based" for item in skipped["aiHypotheses"]))

        live = research_gap.analyze_research_gaps(
            self.documents, self.matrices, completer=fake_completer, confirmed_live=True,
        )
        self.assertEqual(len(calls), 1)
        self.assertTrue(live["liveEnhancement"]["used"])
        live_items = [item for item in live["aiHypotheses"] if item["source"] == "live_completer"]
        self.assertEqual(len(live_items), 1)
        hypothesis = live_items[0]
        self.assertEqual(hypothesis["status"], "hypothesis_to_verify")
        self.assertEqual(hypothesis["kind"], "hypothesis_to_verify")
        self.assertIn("confirmedLive", hypothesis)
        for phrase in ("全球首次", "绝对创新", "必然发表"):
            self.assertNotIn(phrase, hypothesis["text"])
            self.assertNotIn(phrase, hypothesis["rationale"])
        self.assertEqual(research_gap.validate_forbidden_terms(hypothesis["text"]), [])
        self.assertGreaterEqual(live["forbiddenTermCheck"]["cleanedCount"], 1)
        self.assertTrue(live["forbiddenTermCheck"]["passed"])
        self.assertTrue(hypothesis["evidence"])
        self.assertTrue(hypothesis["derivedFrom"])

    def test_live_completer_errors_are_contained(self):
        def broken(prompt):
            raise RuntimeError("mock failure")

        result = research_gap.analyze_research_gaps(
            self.documents, self.matrices, completer=broken, confirmed_live=True,
        )
        self.assertFalse(result["liveEnhancement"]["used"])
        self.assertEqual(result["liveEnhancement"]["reason"], "completer_error")
        self.assertTrue(result["aiHypotheses"])
        self.assertTrue(all(item["status"] == "hypothesis_to_verify"
                            for item in result["aiHypotheses"]))

    def test_no_documents_is_safe(self):
        result = research_gap.analyze_research_gaps([])
        self.assertEqual(result["authorLimitations"], [])
        self.assertEqual(result["documentCount"], 0)
        self.assertTrue(result["evidenceObservations"])
        for obs in result["evidenceObservations"]:
            self.assertIn("不代表整个研究领域不存在", obs["scopeNote"])
        for hypothesis in result["aiHypotheses"]:
            self.assertEqual(hypothesis["status"], "hypothesis_to_verify")
        self.assertTrue(result["forbiddenTermCheck"]["passed"])

    def test_matrices_optional(self):
        gaps = research_gap.analyze_research_gaps(self.documents)
        self.assertEqual(
            len(gaps["evidenceObservations"]),
            len(self.gaps["evidenceObservations"]),
        )
        self.assertEqual(
            len(gaps["aiHypotheses"]),
            len(self.gaps["aiHypotheses"]),
        )


# ---------------------------------------------------------------------------
# Export tests
# ---------------------------------------------------------------------------

class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = _extraction_records()
        cls.comparison_result = comparison.run_comparison(
            _main_documents(), title="导出测试多论文对比",
        )

    def test_export_extraction_xlsx_structure_and_values(self):
        payload = export_utils.export_extraction_xlsx(
            self.records, meta={"title": "数据提取导出测试", "projectName": "合成项目"},
        )
        self.assertIsInstance(payload, bytes)
        self.assertTrue(payload.startswith(b"PK"))
        wb = openpyxl.load_workbook(io.BytesIO(payload))
        self.assertEqual(wb.sheetnames, ["数据汇总", "提取明细", "原文证据"])
        self.assertEqual(wb.properties.title, "数据提取导出测试")
        self.assertIn("合成项目", wb.properties.description or "")

        detail = wb["提取明细"]
        self.assertEqual(detail.freeze_panes, "A2")
        headers = [cell.value for cell in detail[1]]
        for required in ("原始值", "单位", "规范化值", "可信状态", "复核状态",
                         "页码", "原文引句", "原文出处"):
            self.assertIn(required, headers)
        self.assertTrue(detail["A1"].font.bold)
        self.assertEqual(detail["A1"].fill.fill_type, "solid")
        self.assertTrue(detail.column_dimensions["A"].width > 0)
        self.assertTrue(detail.column_dimensions["P"].width > 0)

        header_index = {label: index + 1 for index, label in enumerate(headers)}
        rows = {}
        for row_number in range(2, detail.max_row + 1):
            key = (detail.cell(row_number, header_index["文档 ID"]).value,
                   detail.cell(row_number, header_index["字段键"]).value)
            rows[key] = row_number

        row_index = rows[("ex1", "rawResult")]
        self.assertEqual(detail.cell(row_index, header_index["论文标题"]).value,
                         "压差传感器温度补偿测试记录")
        self.assertEqual(detail.cell(row_index, header_index["字段名"]).value, "原始结果")
        raw_cell = detail.cell(row_index, header_index["原始值"])
        self.assertAlmostEqual(raw_cell.value, 0.08)
        self.assertEqual(raw_cell.number_format, "0.##########")
        self.assertEqual(detail.cell(row_index, header_index["单位"]).value, "%FS")
        self.assertAlmostEqual(detail.cell(row_index, header_index["规范化值"]).value, 8.0)
        self.assertEqual(detail.cell(row_index, header_index["规范单位"]).value, "Pa")
        self.assertEqual(detail.cell(row_index, header_index["可信状态"]).value, "reported")
        self.assertEqual(detail.cell(row_index, header_index["复核状态"]).value, "pending")
        self.assertEqual(detail.cell(row_index, header_index["页码"]).value, 3)
        self.assertEqual(detail.cell(row_index, header_index["原文引句"]).value, "RMSE为0.08 %FS")

        missing_index = rows[("ex1", "missing_field")]
        self.assertEqual(detail.cell(missing_index, header_index["原始值"]).value, "未报告")
        self.assertEqual(detail.cell(missing_index, header_index["规范化值"]).value, "未报告")
        self.assertEqual(detail.cell(missing_index, header_index["页码"]).value, "未报告")
        self.assertEqual(detail.cell(missing_index, header_index["原文引句"]).value, "未报告")
        self.assertEqual(detail.cell(missing_index, header_index["可信状态"]).value, "not_reported")
        self.assertNotEqual(detail.cell(missing_index, header_index["原始值"]).value, 0)

        summary = wb["数据汇总"]
        self.assertEqual(summary.freeze_panes, "A2")
        summary_headers = [cell.value for cell in summary[1]]
        self.assertIn("完整率", summary_headers)
        self.assertIn("原文证据数", summary_headers)
        completeness_col = summary_headers.index("完整率") + 1
        self.assertEqual(summary.cell(2, completeness_col).number_format, "0.00%")
        self.assertEqual(summary.max_row, 3)  # header + 2 documents
        self.assertEqual(summary.cell(2, summary_headers.index("文档 ID") + 1).value, "ex1")
        self.assertEqual(summary.cell(2, summary_headers.index("论文标题") + 1).value,
                         "压差传感器温度补偿测试记录")

        evidence = wb["原文证据"]
        self.assertEqual(evidence.freeze_panes, "A2")
        evidence_headers = [cell.value for cell in evidence[1]]
        self.assertIn("原文引句", evidence_headers)
        self.assertIn("页码", evidence_headers)
        quotes = [evidence.cell(r, evidence_headers.index("原文引句") + 1).value
                  for r in range(2, evidence.max_row + 1)]
        self.assertIn("RMSE为0.08 %FS", quotes)
        self.assertIn("中文引句|竖线", quotes)

    def test_export_extraction_xlsx_formula_injection_and_flat_records(self):
        flat_records = [
            {
                "documentId": "flat1", "reportId": "RF1", "title": "平面记录测试",
                "year": "2024", "fieldName": "metric", "value": "=CMD|' /C calc'!A0",
                "status": "reported", "pageNumber": 1, "quote": "+1+1",
                "verificationStatus": "accepted",
            },
            {
                "documentId": "flat1", "reportId": "RF1", "title": "平面记录测试",
                "year": "2024", "fieldName": "raw_result", "value": "+1+1",
                "unit": "Pa", "normalizedValue": "-2+3", "status": "reported",
                "pageNumber": 2, "quote": "@SUM(A1)", "verificationStatus": "pending",
            },
            {
                "documentId": "flat1", "reportId": "RF1", "title": "平面记录测试",
                "year": "2024", "fieldName": "sensor_range", "value": "-12.4",
                "status": "reported", "pageNumber": 3, "quote": "负数值应保留",
                "verificationStatus": "pending",
            },
        ]
        payload = export_utils.export_extraction_xlsx(flat_records)
        wb = openpyxl.load_workbook(io.BytesIO(payload), data_only=False)
        detail = wb["提取明细"]
        headers = [cell.value for cell in detail[1]]
        index = {label: i + 1 for i, label in enumerate(headers)}
        values = {}
        for row_number in range(2, detail.max_row + 1):
            key = detail.cell(row_number, index["字段键"]).value
            values[key] = {
                "raw": detail.cell(row_number, index["原始值"]),
                "normalized": detail.cell(row_number, index["规范化值"]),
                "quote": detail.cell(row_number, index["原文引句"]),
            }
        # Formula-looking text is prefixed and stored as string, not formula.
        self.assertEqual(values["metric"]["raw"].value, "'=CMD|' /C calc'!A0")
        self.assertEqual(values["metric"]["raw"].data_type, "s")
        self.assertEqual(values["metric"]["quote"].value, "'+1+1")
        self.assertEqual(values["metric"]["quote"].data_type, "s")
        self.assertEqual(values["rawResult"]["raw"].value, "'+1+1")
        self.assertEqual(values["rawResult"]["normalized"].value, "'-2+3")
        self.assertEqual(values["rawResult"]["quote"].value, "'@SUM(A1)")
        # A legitimate negative number is preserved as a numeric cell.
        self.assertEqual(values["sensorRange"]["raw"].value, -12.4)
        self.assertEqual(values["sensorRange"]["raw"].data_type, "n")
        # Flat record verification status preserved in detail and summary.
        summary = wb["数据汇总"]
        summary_headers = [cell.value for cell in summary[1]]
        self.assertEqual(summary.max_row, 2)  # grouped one document
        self.assertEqual(
            summary.cell(2, summary_headers.index("文档 ID") + 1).value, "flat1",
        )
        self.assertEqual(summary.cell(2, summary_headers.index("字段总数") + 1).value, 3)

    def test_export_extraction_csv_bom_and_injection(self):
        text = export_utils.export_extraction_csv(self.records)
        self.assertIsInstance(text, str)
        self.assertTrue(text.startswith("\ufeff"))
        self.assertEqual(text.encode("utf-8")[:3], b"\xef\xbb\xbf")
        decoded = text.encode("utf-8").decode("utf-8-sig")
        self.assertIn("压差传感器温度补偿测试记录", decoded)
        rows = list(csv.reader(io.StringIO(decoded)))
        self.assertEqual(rows[0][:4], ["文档 ID", "报告 ID", "论文标题", "年份"])
        for required in ("原始值", "单位", "规范化值", "可信状态", "复核状态", "页码", "原文引句"):
            self.assertIn(required, rows[0])
        index = {label: i for i, label in enumerate(rows[0])}
        by_key = {(row[index["文档 ID"]], row[index["字段键"]]): row for row in rows[1:]}
        row = by_key[("ex1", "rawResult")]
        self.assertEqual(row[index["原始值"]], "0.08")
        self.assertEqual(row[index["单位"]], "%FS")
        self.assertEqual(row[index["规范化值"]], "8")
        self.assertEqual(row[index["可信状态"]], "reported")
        self.assertEqual(row[index["复核状态"]], "pending")
        self.assertEqual(row[index["页码"]], "3")
        self.assertEqual(row[index["原文引句"]], "RMSE为0.08 %FS")
        missing = by_key[("ex1", "missing_field")]
        self.assertEqual(missing[index["原始值"]], "未报告")
        injection = by_key[("ex2", "metric")]
        self.assertEqual(injection[index["原始值"]], "'=1+1")
        self.assertEqual(injection[index["原文引句"]], "'@SUM(A1)")
        self.assertEqual(by_key[("ex2", "rawResult")][index["原始值"]], "'+1+1")
        self.assertEqual(by_key[("ex2", "rawResult")][index["规范化值"]], "'-2+3")
        # Valid negative number is not prefixed.
        self.assertEqual(by_key[("ex2", "sensorRange")][index["原始值"]], "-12.4")

    def test_export_extraction_markdown(self):
        markdown = export_utils.export_extraction_markdown(
            self.records, meta={"title": "Markdown 提取报告", "note": "合成测试"},
        )
        self.assertIn("# Markdown 提取报告", markdown)
        self.assertIn("## 数据汇总", markdown)
        self.assertIn("## 提取明细", markdown)
        self.assertIn("## 原文证据", markdown)
        self.assertIn("| --- |", markdown)
        self.assertIn("压差传感器温度补偿测试记录", markdown)
        self.assertIn("RMSE为0.08 %FS", markdown)
        self.assertIn("未报告", markdown)
        self.assertIn("\\|", markdown)  # pipe escaped inside table cell
        self.assertIn("<br>", markdown)  # newline rendered inside GFM cell
        self.assertIn("合成测试", markdown)

    def test_export_comparison_xlsx_sheets_and_warnings(self):
        payload = export_utils.export_comparison_xlsx(self.comparison_result)
        self.assertIsInstance(payload, bytes)
        self.assertTrue(payload.startswith(b"PK"))
        wb = openpyxl.load_workbook(io.BytesIO(payload))
        self.assertEqual(
            wb.sheetnames,
            ["研究方法", "实验性能", "工程部署", "研究证据", "研究局限与空白", "说明"],
        )
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            self.assertEqual(ws.freeze_panes, "A2")
            self.assertTrue(ws["A1"].font.bold)
            self.assertTrue(ws.column_dimensions["A"].width > 0)

        methods = wb["研究方法"]
        headers = [cell.value for cell in methods[1]]
        self.assertEqual(headers[:3], ["论文", "年份", "研究问题"])
        self.assertEqual(methods.max_row, 4)
        titles = [methods.cell(r, 1).value for r in range(2, 5)]
        self.assertIn("基于MLP的差压传感器温度补偿", titles)
        self.assertIn("RLS-RBF部署后在线自适应校准", titles)

        performance = wb["实验性能"]
        perf_headers = [cell.value for cell in performance[1]]
        self.assertIn("可比性状态及理由", perf_headers)
        self.assertIn("统一单位结果", perf_headers)
        self.assertEqual(performance.max_row, 4)

        notes = wb["说明"]
        note_values = "\n".join(
            str(notes.cell(r, col).value or "")
            for r in range(2, notes.max_row + 1) for col in (1, 2)
        )
        self.assertIn("不可比", note_values)
        self.assertIn("人工复核", note_values)
        self.assertIn("禁止直接排名", note_values)
        self.assertIn(self.comparison_result["rankingWarning"], note_values)

        gaps = wb["研究局限与空白"]
        gap_headers = [cell.value for cell in gaps[1]]
        self.assertEqual(gap_headers[:3], ["层级", "编号", "内容"])
        gap_values = "\n".join(
            str(gaps.cell(r, col).value or "")
            for r in range(2, gaps.max_row + 1) for col in range(1, 6)
        )
        self.assertIn("A. 论文作者明确提出的局限", gap_values)
        self.assertIn("B. 多论文证据观察", gap_values)
        self.assertIn("C. 待验证研究假设", gap_values)
        self.assertIn("hypothesis_to_verify", gap_values)
        self.assertIn("不代表整个研究领域不存在", gap_values)
        self.assertIn("仅在单一温度箱静态标定", gap_values)

    def test_export_comparison_xlsx_formula_injection(self):
        docs = [{
            "documentId": "inj", "reportId": "RI", "title": "=HYPERLINK(\"http://x\")", "year": 2024,
            "fields": [
                _field("metric", "RMSE", pageNumber=1, quote="RMSE"),
                _field("raw_result", "=1+1", unit="Pa", pageNumber=2, quote="@SUM(A1)"),
                _field("conditions", "+cmd", pageNumber=2, quote="=2+2"),
            ],
            "experiments": [],
        }]
        result = comparison.run_comparison(docs)
        wb = openpyxl.load_workbook(
            io.BytesIO(export_utils.export_comparison_xlsx(result)), data_only=False,
        )
        found = []
        for ws in wb.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    value = cell.value
                    if not isinstance(value, str):
                        continue
                    if any(token in value for token in ("HYPERLINK", "=1+1", "=2+2", "+cmd")):
                        found.append(cell)
                        self.assertNotEqual(cell.data_type, "f")
                        stripped = value.lstrip()
                        if stripped[:1] in ("=", "+", "-", "@"):
                            self.fail(f"formula-like cell was not escaped: {value!r}")
                        if value.startswith("'") or value.startswith("RI"):
                            continue
        self.assertTrue(found)

    def test_export_comparison_csv(self):
        text = export_utils.export_comparison_csv(self.comparison_result)
        self.assertTrue(text.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(text.encode("utf-8").decode("utf-8-sig"))))
        self.assertEqual(rows[0], [
            "论文", "算法", "传感器量程", "温度范围", "评价指标", "原始结果",
            "统一单位结果", "实验条件", "可比性状态及理由", "原文出处",
        ])
        self.assertEqual(len(rows), 4)  # header + 3 performance rows
        joined = "\n".join(",".join(row) for row in rows)
        self.assertIn("基于MLP的差压传感器温度补偿", joined)
        self.assertIn("不适用", joined)
        self.assertIn("not_comparable", joined)

        methods_text = export_utils.export_comparison_csv(self.comparison_result, "methods")
        method_rows = list(csv.reader(io.StringIO(methods_text.encode("utf-8").decode("utf-8-sig"))))
        self.assertEqual(method_rows[0][:5], ["论文", "年份", "研究问题", "传感器类型", "压力模式"])
        self.assertEqual(len(method_rows), 4)

        with self.assertRaises(ValueError):
            export_utils.export_comparison_csv(self.comparison_result, "unknown_matrix")

        # Formula injection protection in comparison CSV.
        docs = [{
            "documentId": "inj", "reportId": "RI", "title": "普通标题", "year": 2024,
            "fields": [
                _field("metric", "RMSE", pageNumber=1, quote="RMSE"),
                _field("raw_result", "=1+1", unit="Pa", pageNumber=2, quote="@SUM(A1)"),
                _field("conditions", "+cmd", pageNumber=2, quote="q"),
            ],
            "experiments": [],
        }]
        result = comparison.run_comparison(docs)
        csv_text = export_utils.export_comparison_csv(result)
        parsed = list(csv.reader(io.StringIO(csv_text.encode("utf-8").decode("utf-8-sig"))))
        flat = [cell for row in parsed for cell in row]
        self.assertIn("'=1+1 Pa", flat)
        self.assertIn("'+cmd", flat)
        # Source column contains embedded quote text, but the cell itself is
        # safe because it starts with a report prefix rather than a formula char.
        self.assertTrue(any("RI ·" in cell and "@SUM(A1)" in cell for cell in flat))

    def test_export_comparison_markdown(self):
        markdown = export_utils.export_comparison_markdown(self.comparison_result)
        self.assertIn("# 导出测试多论文对比", markdown)
        self.assertIn("## 概览", markdown)
        self.assertIn("不可比警告", markdown)
        self.assertIn("禁止直接排名", markdown)
        for heading in ("研究方法比较矩阵", "实验性能比较矩阵", "工程部署比较矩阵",
                        "研究证据比较矩阵"):
            self.assertIn(heading, markdown)
        self.assertIn("| --- |", markdown)
        self.assertIn("## 分布统计", markdown)
        self.assertIn("年份分布", markdown)
        self.assertIn("研究方法分布", markdown)
        self.assertIn("传感器类型分布", markdown)
        self.assertIn("实验验证方式分布", markdown)
        self.assertIn("字段完整率 heatmap", markdown)
        self.assertIn("## 领域核心问题回答索引", markdown)
        self.assertIn("现有补偿方法", markdown)
        self.assertIn("真正部署后在线更新", markdown)
        self.assertIn("## 研究局限与潜在研究空白", markdown)
        self.assertIn("A. 论文作者明确提出的局限", markdown)
        self.assertIn("B. 基于当前所选论文的证据观察", markdown)
        self.assertIn("C. 待验证研究假设", markdown)
        self.assertIn("hypothesis_to_verify", markdown)
        self.assertIn("不代表整个研究领域不存在", markdown)
        self.assertIn("仅在单一温度箱静态标定", markdown)
        self.assertIn("R1001", markdown)
        self.assertIn("RLS+RBF", markdown)

    def test_export_comparison_xlsx_without_gap_result(self):
        minimal = {
            "title": "最小对比结果",
            "documentCount": 0,
            "matrices": {
                "methods": {"columns": ["论文"], "columnKeys": ["paper"],
                            "columnDefs": [{"key": "paper", "label": "论文"}],
                            "rows": []},
                "performance": {"columns": [], "columnKeys": [], "columnDefs": [],
                                "rows": []},
                "deployment": {"columns": [], "columnKeys": [], "columnDefs": [],
                               "rows": []},
                "evidence": {"columns": [], "columnKeys": [], "columnDefs": [],
                             "rows": []},
            },
        }
        payload = export_utils.export_comparison_xlsx(minimal)
        wb = openpyxl.load_workbook(io.BytesIO(payload))
        self.assertEqual(len(wb.sheetnames), 6)
        gaps = wb["研究局限与空白"]
        gap_text = "\n".join(
            str(gaps.cell(r, c).value or "")
            for r in range(1, gaps.max_row + 1) for c in range(1, 6)
        )
        self.assertIn("尚无可用的研究局限与空白分析结果", gap_text)
        notes = wb["说明"]
        note_text = "\n".join(
            str(notes.cell(r, c).value or "")
            for r in range(1, notes.max_row + 1) for c in range(1, 3)
        )
        self.assertIn("人工复核", note_text)


if __name__ == "__main__":
    unittest.main()
