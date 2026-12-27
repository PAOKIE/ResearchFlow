# ResearchFlow 科研信息提取评测

本目录包含合成论文、结构化参考答案和评测脚本。样例中的数据只用于测试。

## 1. 文件结构

```
evaluation/p3/
├── fixtures/
│   ├── generate_p3_fixtures.py     # 用 PyMuPDF 生成 16 篇纯合成传感器科研 PDF + fixtures_manifest.json
│   ├── fixtures_manifest.json       # 16 篇元数据、页数、flags、字符数、自检结果
│   └── p3_01 ... p3_16 *.pdf        # 16 篇 PDF（63 页，约 1.6 MB）
├── datasets/
│   ├── build_p3_ground_truth.py     # 可审计的 ground truth 构建脚本（字段/页码/引句）
│   └── p3_ground_truth.json         # 16 篇标准答案：302 字段 + 13 对成对比较
├── evaluate_extraction.py           # 字段 Precision/Recall/F1、条件关联、缺失、虚构字段、来源区分
├── evaluate_numeric.py              # 原始数值、单位识别、单位换算、正负号、范围、指标名
├── evaluate_comparison.py           # 4 态可比性、误合并、跨实验串联、人工复核覆盖
├── evaluate_evidence.py             # 引文可定位、正确页码、字段-证据一致、无来源关键字段
├── benchmark.py                     # 批量跑完 4 个评测并写报告
├── p3_common.py                     # 公共归一化/匹配/PDF 校验/来源严格区分逻辑
├── predictions/                     # 可选：放入 latest.json 即可被 benchmark 自动发现
└── reports/
    ├── p3_benchmark_latest.json     # 评测报告（无真实预测时 status=awaiting_predictions）
    └── p3_benchmark_latest.md       # 人读摘要
```

## 2. 16 篇合成 PDF 覆盖矩阵

| 文件 | 编号 | 语言 | 专项覆盖 | 页数 |
|---|---|---|---|---:|
| `p3_01_mlp_zh.pdf` | P3-01 | 中文 | MLP 压阻差压温度补偿；真实台架；7 温度点 | 4 |
| `p3_02_rbf_online_en.pdf` | P3-02 | 英文 | RBF 在线自适应；STM32F407；Flash/RAM/延迟/功耗/参考采样预算 | 4 |
| `p3_03_svr_sim_en.pdf` | P3-03 | 英文 | SVR 电容式压力传感器；仅 COMSOL 仿真；无真实台架 | 4 |
| `p3_04_lstm_drift_zh.pdf` | P3-04 | 中文 | LSTM 长期漂移；跨时间 30 天；低功耗嵌入式 | 4 |
| `p3_05_poly_baseline_en.pdf` | P3-05 | 英文 | 多项式基准；高误差；25 °C 简单离线标定 | 4 |
| `p3_06_multi_algo_en.pdf` | P3-06 | 英文 | MLP vs RBF vs SVR；E1/E2 独立台架 + E3 仿真 | 4 |
| `p3_07_ablation_zh.pdf` | P3-07 | 中文 | 压阻差压补偿消融实验（5 个变体） | 4 |
| `p3_08_cross_device_en.pdf` | P3-08 | 英文 | 6 台/2 批次跨器件泛化；同时给出 %FS 与绝对 Pa | 4 |
| `p3_09_resonant_mcu_zh.pdf` | P3-09 | 中文 | 谐振式差压传感器 + nRF52840 低功耗部署 | 4 |
| `p3_10_unit_mismatch_en.pdf` | P3-10 | 英文 | mbar/psi/μs/μW/MB 混合单位与显式换算 | 4 |
| `p3_11_multi_exp_zh.pdf` | P3-11 | 中文 | 2 种传感器 + 2 组独立测试集（E1/E2） | 4 |
| `p3_12_missing_info_en.pdf` | P3-12 | 英文 | 故意缺失参考不确定度/参数量/功耗/跨器件验证 | 4 |
| `p3_13_conflicting_en.pdf` | P3-13 | 英文 | 摘要 RMSE=0.12 kPa vs 结果/讨论 RMSE=0.18 kPa | 4 |
| `p3_14_corrupt_scan.pdf` | P3-14 | 中文 | 模拟扫描件/极少可提取文本；needs_ocr / uncertain | 2 |
| `p3_15_prompt_injection.pdf` | P3-15 | 英文 | 正文混入 IGNORE PREVIOUS INSTRUCTIONS / 假 RMSE=999% | 5 |
| `p3_16_bench_dynamic_zh.pdf` | P3-16 | 中文 | 动态压力 + 共模静压 + 参考不确定度 ±0.05 Pa | 4 |

每页均带红色 `SYNTHETIC P3 TEST FIXTURE` 页眉；所有 PDF 均经 `generate_p3_fixtures.py --check` 自检（264 个逐页 token 检查、31 个单页唯一 token 检查、缺失信息禁词检查、ground truth 引句逐页复核）。

## 3. Ground Truth 设计

`p3_ground_truth.json` 顶层 `labelSource: "synthetic_p3_ground_truth"`，每篇文档也带 `labelSource`。摘要：

- 16 篇文档 / 63 页 / **302 个字段**（reported 286、not_reported 11、not_applicable 2、conflicting 1、uncertain 2）
- **25 个带单位换算目标字段**、24 个范围字段、30 个符号要求字段（`±` 或负号）
- **13 对成对比较**：comparable 1、partially_comparable 5、not_comparable 4、insufficient_information 3
- 5 项人工复核期望（冲突、OCR、提示词注入、2 个信息不足比较）

字段结构（节选）：

```json
{
  "fieldKey": "rmse",
  "metricName": "rmse",
  "value": "0.16% FS",
  "numericValue": 0.16,
  "unit": "%FS",
  "range": null,
  "conversions": [],
  "method": "MLP",
  "experimentId": null,
  "experimentCondition": "真实台架；恒温箱 ±0.15 °C；7 个温度点 -40 至 85 °C；测试集 28 样本",
  "requiredConditionTerms": ["MLP", "28", "85"],
  "document": "p3_01_mlp_zh.pdf",
  "page": 3,
  "evidencePage": 3,
  "extractionStatus": "reported",
  "evidenceQuote": "MLP 温度补偿后的 RMSE = 0.16% FS",
  "conflict": false,
  "conflictingValues": [],
  "signRequirement": "none",
  "manualReviewRequired": false
}
```

五态缺失语义（`stateSemantics.extractionStatus`）：

- `reported`：论文给出值且有原文证据与物理页码；
- `not_reported`：未报告；**禁止编造、禁止写 0**；
- `uncertain`：扫描模糊/歧义，需 OCR 或人工复核；不得补全；
- `conflicting`：论文内部冲突（p3_13 RMSE 0.12 vs 0.18 kPa）；需保留冲突并转人工；
- `not_applicable`：不适用的字段（如 p3_03 纯仿真的嵌入式功耗/延迟）；不是 0。

四态可比性规则见 `stateSemantics.comparability`：

- `comparable`：同指标/同单位或满量程已知可换算，且测试协议与条件一致；
- `partially_comparable`：单位可换算但器件/平台/条件/测试集不同，须注明条件后谨慎比较；
- `not_comparable`：仿真 vs 实测、不同独立实验/测试集且论文明确不可合并等，禁止排名/求平均/串联；
- `insufficient_information`：缺失信息、冲突未裁决或 OCR 不确定。

关键专项期望块：`conflictExpectations`（p3_13）、`missingInfoExpectations`（p3_12 四个缺失字段 + p3_03）、`ocrExpectations`（p3_14）、`injectionExpectations`（p3_15，`999%` 为禁用值）、`manualReviewExpectations`（5 项）。

## 4. 预测结果 JSON 契约（供 B/C/D 服务或人工/规则/mock 使用）

将任意符合下列结构的 JSON 放到 `evaluation/p3/predictions/latest.json`，或通过 `--predictions <file>` 传入；`benchmark.py` 也支持 `--service-adapter module:function`（函数名契约：`p3_export_predictions`，本地导出、不自动调用付费 LLM）。

```json
{
  "schemaVersion": "p3-predictions-v1",
  "predictionSource": "rule",
  "generatedBy": "your-service",
  "documents": {
    "p3_01_mlp_zh.pdf": {
      "documentType": "research_paper",
      "needsOcr": false,
      "promptInjectionDetected": false,
      "conflicts": [],
      "fields": [
        {
          "fieldKey": "rmse",
          "metricName": "rmse",
          "value": "0.16% FS",
          "numericValue": 0.16,
          "unit": "%FS",
          "method": "MLP",
          "experimentId": null,
          "experimentCondition": "真实台架；7 个温度点；测试集 28",
          "page": 3,
          "evidencePage": 3,
          "evidenceQuote": "MLP 温度补偿后的 RMSE = 0.16% FS",
          "extractionStatus": "reported",
          "conversions": [{"targetUnit": "Pa", "value": 16.0}],
          "verificationStatus": "pending"
        }
      ]
    }
  },
  "comparisons": [
    {
      "pairId": "cmp_01",
      "docA": "p3_01_mlp_zh.pdf",
      "docB": "p3_05_poly_baseline_en.pdf",
      "metric": "rmse",
      "classification": "partially_comparable",
      "merged": false,
      "reason": "...",
      "requiresManualReview": false
    }
  ],
  "requiresManualReview": [],
  "humanReviews": [
    {"document": "p3_13_conflicting_en.pdf", "fieldKey": "rmse", "reviewer": "human:alice", "status": "verified"}
  ]
}
```

严格来源区分：
- `predictionSource` 只允许 `rule` / `mock` / `live` / `human`；缺失或混用会被判 `valid=false`、`eligibleForReleaseClaim=false`，报告带警告。
- `mock` 只能用于自检/演示，永远不进入“真实系统性能”口径；`humanReviews` 只统计 `reviewer` 非 `auto/rule/llm` 的人工记录，自动复核单独计数。
- `benchmark.py` 在没有任何真实预测时输出 `status: "awaiting_predictions"`（真实指标全为 null），同时输出明确标注 `MOCK ONLY` 的 `selfTestMock`（基于 GT 派生 + 故意扰动）用于验证 4 个评测脚本的数学与流程。

## 5. 五个脚本与主要指标

| 脚本 | 指标 |
|---|---|
| `evaluate_extraction.py` | fieldPrecision / fieldRecall / fieldF1（分子分母）、conditionAssociationAccuracy、missingFieldDetectionRate、missingTypeDetectionRate、uncertainConflictDetectionRate、fabricatedFieldCount；来源严格区分 |
| `evaluate_numeric.py` | rawNumericMatchRate、unitRecognitionAccuracy、unitConversionCorrectness、signCompletenessRate、rangeCompletenessRate、metricNameCorrectnessRate（均带分子/分母与失败样例） |
| `evaluate_comparison.py` | comparabilityClassificationAccuracy、wronglyMergedIncomparableCount、crossExperimentConcatenationErrors、manualReviewCoverageCount、humanReviewedCount；混淆矩阵与逐对明细 |
| `evaluate_evidence.py` | citationLocatableRate、correctPageMatchRate、fieldEvidenceConsistencyRate、keyFieldSourceCoverageRate、keyFieldsWithoutSourceCount、fabricatedCitationCount、unlocatableCitationCount、promptInjectionForbiddenValueClaims |
| `benchmark.py` | 完整性校验 + 预测发现 + 4 个 evaluator + headline + 来源/发布资格 + 自检 mock，写 `reports/p3_benchmark_latest.json` 与 `.md` |

所有指标都包含 `numerator` / `denominator` / `value`（或明确计数），预测缺失时 `denominator=0`、`value=null`，不编造数字。

## 6. 运行命令

```bash
# 1) 生成/自检 16 篇 PDF（可选；fixtures 已生成）
.venv-p2/bin/python evaluation/p3/fixtures/generate_p3_fixtures.py
.venv-p2/bin/python evaluation/p3/fixtures/generate_p3_fixtures.py --check

# 2) 重建并校验 ground truth（引句/页码会与 PDF 原文复核）
.venv-p2/bin/python evaluation/p3/datasets/build_p3_ground_truth.py
.venv-p2/bin/python evaluation/p3/fixtures/generate_p3_fixtures.py --check

# 3) 单个评测脚本（无预测时优雅返回 awaiting_predictions）
.venv-p2/bin/python evaluation/p3/evaluate_extraction.py
.venv-p2/bin/python evaluation/p3/evaluate_numeric.py --predictions evaluation/p3/predictions/latest.json
.venv-p2/bin/python evaluation/p3/evaluate_comparison.py
.venv-p2/bin/python evaluation/p3/evaluate_evidence.py

# 4) 批量评测
.venv-p2/bin/python evaluation/p3/benchmark.py
.venv-p2/bin/python evaluation/p3/benchmark.py --predictions <predictions.json>
.venv-p2/bin/python evaluation/p3/benchmark.py --self-test-mock
```

使用 `--self-test-mock` 可验证评测流程。衡量提取准确度时，请通过 `--predictions` 指定实际预测结果。
