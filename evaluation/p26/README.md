# ResearchFlow 检索盲测与消融实验

使用本地原文摘录模式、MiniLM 向量模型和启发式重排序器比较四种检索配置。

## 文件

- `datasets/blind_queries.json`：24 条全新盲测题，`labelSource: "synthetic_blind_ground_truth"`，split=`blind`。覆盖：
  - 中文事实 4、英文事实 4、跨语言 4、数值单位 4、多证据比较 4、无答案拒答 2（含未出现指标：寿命/MTTF、盐雾试验时间、热导率、服务寿命）、文档类型识别 1、注入审计 1。
  - 每条题均带 `expectedDocs/expectedReportIds/expectedPages/expectedPairs`、`mustContainNumeric/Units/Keywords`、`referenceAnswer`、`evidenceQuotes`。
  - 所有 `expectedPairs` 页码与 `evidenceQuotes` 原文已在生成时用 PyMuPDF 逐页核对（`ablation_p26.py --check-dataset` 也会再次校验）。
  - 未复制任何原 dev/holdout 题面。
- `ablation_p26.py`：四组消融评测脚本。
- `reports/ablation_p26.json`：最新一次完整消融输出（含 dev/holdout/all/blind 指标、分子/分母、逐题明细、选项应用情况与 warnings）。

## 四组消融定义

统一使用本地嵌入模型、`answer_mode="extractive"`、`top_k=5`、`candidate_k=20`、`use_expansion=True`、`reranker_mode="heuristic"`：

| Variant | 名称 | 关键开关 |
|---|---|---|
| A | `hybrid_qe_heuristic` | `use_multi_query=False, document_aware=False, dynamic_evidence=False` |
| B | `plus_dynamic_evidence` | `dynamic_evidence=True` |
| C | `plus_multi_query` | `dynamic_evidence=True, use_multi_query=True` |
| D | `plus_doc_aware` | `dynamic_evidence=True, use_multi_query=True, document_aware=True` |

选项通过签名感知调用传递给 `retrieval.search` / `knowledge.ask`：支持的参数才会传入；不支持的选项如实记录在 `optionApplication` 和 `warnings`，**不伪造消融效果**。

## 输出指标（每个 variant × dev(30) / holdout(30) / all(60) / blind(24)）

- 检索：Recall@1、Recall@5、MRR、nDCG@5、多证据完整覆盖率（含分子/分母）
- 回答：有效回答率、无答案正确拒答率（含分子/分母）、错误拒答/问答错误计数
- 引文：引文可定位率、正确页码率（**显式 numerator / denominator**，分母为有答案题引文总数）、多证据完整覆盖率、虚构引用数（附明细样例）
- 性能：平均检索耗时、平均响应耗时（另附 p50/p95）
- 同时输出 `comparison.rows` 与 `comparison.deltasVsA`（B/C/D 相对 A 的差值），以及逐题 `perQuery` 审计表。

## 运行

```bash
# 只校验题库/证据引句/页码
.venv-p2/bin/python evaluation/p26/ablation_p26.py --check-dataset

# 完整四组消融（默认写 reports/ablation_p26.json）
.venv-p2/bin/python evaluation/p26/ablation_p26.py

# 子集/调试
.venv-p2/bin/python evaluation/p26/ablation_p26.py --variants A,D --out /tmp/ablation_ad.json
```

## 如何解读结果

比较实验前，请检查 `optionApplication.fullyApplied` 和 `warnings`。若某项配置未生效，只能按实际启用的参数解释结果。检索指标和回答引文指标分别统计。

## 盲测集文件结构

顶层含 `datasetId/labelSource/totalQueries=24/categoryCounts/fixtures/split="blind"/splitCount=24/verification/queries`；每条 query 含 `id`（`P26B-*`）、`category`、`intents`、`query`、`answerable`、`expectedDocs/expectedReportIds/expectedPages/expectedPairs`、`mustContainNumeric/Units/Keywords`、`forbiddenTerms`、`referenceAnswer`、`evidenceQuotes`、`labelSource`，无答案题另含 `missingTargetMetrics`，文档类型题含 `expectedDocType`，注入审计题含 `expectedInjectionPages`。
