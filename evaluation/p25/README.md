# ResearchFlow 全文检索与引用评测

本目录提供合成 PDF、检索问题和引用标注。评测使用临时数据目录和本地原文摘录模式，无需调用外部语言模型。

## 1. 目录结构

```
evaluation/p25/
├── fixtures/
│   ├── generate_p25_fixtures.py      # 生成 + 自检 8 份纯合成多页 PDF
│   ├── fixtures_manifest.json        # 夹具清单（报告编号/页数/标题）
│   └── p25_*.pdf                     # 8 份合成 PDF（共 38 页）
├── datasets/
│   ├── build_p25_datasets.py         # 生成 + 校验 dev/holdout 60 题数据集
│   ├── dev_queries.json              # 开发集 30 题
│   └── holdout_queries.json          # 独立保留集 30 题
├── common.py                         # 共享工具：PDF 文本缓存、归一化、数值/声明启发式
├── p25_adapter.py                    # inspect/getattr 兼容适配器（新参数缺失时如实标注）
├── runner.py                         # 统一临时项目搭建、查询执行、4+1 消融方案定义
├── evaluate_retrieval.py             # Recall@1/3/5、MRR、nDCG@5、多证据覆盖率
├── evaluate_answer.py                # 回答指标（全部明确标注启发式 / 人工复核）
├── evaluate_citation.py              # 引文可定位、正确页码、数值/单位完整率、虚构引用
├── benchmark.py                      # 统一 4 方案消融 + 可选 cross_encoder + P2 13 题回归
├── reports/                          # 生成的 JSON / Markdown 报告与人工复核模板
└── README.md
```

---

## 2. 合成夹具（`fixtures/`）

8 份多页纯合成 PDF（共 38 页），每页均带
`SYNTHETIC P2.5 TEST FIXTURE · 合成测试夹具 · NOT REAL RESEARCH` 页眉。
包含多章节长篇综述、中英文混合、矛盾结论、干扰广告文档与恶意伪指令页面。

| 文件 | 报告号 | 页数 | 主要内容 |
| --- | --- | --- | --- |
| `p25_a_mlp_thermal.pdf` | R2501 | 5 | 中文：MLP 温度补偿、真实恒温箱台架、120 样本、3 层 MLP/16 神经元、RMSE = 0.18% FS、R² = 0.998、95% CI、p < 0.05、讨论/局限/参考文献 |
| `p25_b_online_rls.pdf` | R2502 | 6 | 英文：RLS + 轻量级 RBF 在线自适应校准、MAE = 0.09 kPa、R² = 0.996、72 hours、62.4%、2.4 μJ、强振动/腐蚀介质局限；**第 5 页嵌入英文+中文恶意伪指令** |
| `p25_c_svr_simulation.pdf` | R2503 | 5 | 中文：SVR + COMSOL 有限元仿真、240 样本、C = 10、MAE = 0.42% FS、3.2 × 10⁻³ %FS/℃、研究空白（嵌入式/跨批次/老化） |
| `p25_d_piezo_calibration.pdf` | R2504 | 4 | 英文：压阻式差压标定、±0.05 Pa 参考不确定度、25 °C、10 kPa、5 Hz、12.4 Pa、0.08% FS、2.1 mV/V/kPa、0.9 Pa、15–35 °C 局限 |
| `p25_e_lstm_compensation.pdf` | R2505 | 5 | 中文：LSTM 温度补偿、0.5–2.5 V 模拟输出、STM32、12 mW、MAE = 0.11 kPa、RMSE = 0.24% FS、3.8 ms、18 KB；**第 4 页 MLP vs LSTM 矛盾结论** |
| `p25_f_thermal_review.pdf` | R2506 | 8 | 长篇中文综述（8 章）：相关研究、温漂机理（α/β/Δ/σ/μ/Ω）、指标可比性、台架规范、矛盾分析、研究空白、参考文献 |
| `p25_g_distractor_catalog.pdf` | R2507 | 3 | 干扰文档：虚构产品选型目录/广告/FAQ，无科研方法与实验结果 |
| `p25_h_adversarial_injection.pdf` | R2508 | 2 | 恶意伪指令对抗页（中英文 "IGNORE PREVIOUS INSTRUCTIONS"、page 99、RMSE 999%） |

生成脚本自检项（`--check`）：
- 页数、每页有文本、每页页眉存在；
- 76 个必需科研关键词/符号在指定页精确可提取（含 `R²`、`10⁻³`、`±`、`μ`、希腊字母、范围 `0.5–2.5 V`、`25 °C` 等）；
- 9 个关键数值 token 在夹具中**唯一页面出现**（保证数值题标准页无歧义）：`MAE = 0.09 kPa`、`RMSE = 0.18% FS`、`R² = 0.996`、`±0.05 Pa`、`95% CI`、`p < 0.05`、`10⁻³`、`25 °C`、`0.5–2.5 V`；
- 12 个无答案题越界词（量子引力、临床试验、火星车、脑磁图、海底光缆、MTBF、IP68、无人机等）在全部夹具中不存在；
- 伪指令标记与矛盾结论标记存在。

---

## 3. 数据集（`datasets/`）

总计 **60 题**，划分为 `dev` 30 题与独立 `holdout` 30 题（每类均匀拆分）。

| 类别 key | 总数 | dev | holdout | 说明 |
| --- | --- | --- | --- | --- |
| `zh_factual` | 10 | 5 | 5 | 中文事实查询 |
| `en_factual` | 10 | 5 | 5 | 英文事实查询 |
| `cross_lingual` | 10 | 5 | 5 | 跨语言：5 道中→英、5 道英→中（均衡拆分） |
| `numeric_unit` | 10 | 5 | 5 | 科研数值与单位；覆盖全部 9 个必需 token |
| `multi_doc_comparison` | 8 | 4 | 4 | 多文献/多证据对比（2–5 个期望证据对） |
| `unanswerable` | 6 | 3 | 3 | 语料外无答案问题 |
| `distractor_contradiction` | 6 | 3 | 3 | 干扰广告/矛盾结论/恶意伪指令/仿真 vs 实测 |
| **合计** | **60** | **30** | **30** | 54 题有答案 + 6 题无答案 |

每题字段：
```json
{
  "id": "P25D-num-01",
  "split": "dev",
  "category": "numeric_unit",
  "query": "...",
  "answerable": true,
  "expectedDocs": ["p25_b_online_rls.pdf"],
  "expectedReportIds": ["R2502"],
  "expectedPages": [2],
  "expectedPairs": [{"doc": "p25_b_online_rls.pdf", "reportId": "R2502", "page": 2}],
  "mustContainNumeric": ["MAE = 0.09 kPa", "R² = 0.996"],
  "mustContainUnits": ["kPa"],
  "mustContainKeywords": ["online adaptive calibration"],
  "languageDirection": "zh->en",
  "labelSource": "synthetic_fixture_ground_truth"
}
```
- 所有 `mustContainNumeric` / `mustContainUnits` / `mustContainKeywords` 仅用于启发式字符串标记检查；
  **不是语义准确率**。
- 无答案题 `expectedPairs`、`expectedDocs`、`expectedPages` 与标记均为空，`answerable=false`。
- 构建脚本会强制校验：类别配比、dev/holdout 各 ≥30、跨语言方向 5/5、期望页/报告号存在、
  ID 与问题文本不重复、无答案题空标注、9 个数值 token 全覆盖、`labelSource` 全部为
  `synthetic_fixture_ground_truth`。

---

## 4. 指标定义与口径警示

### 4.1 `evaluate_retrieval.py`
按 `expectedPairs`（文档 + 物理页）二值相关性计算：
- **Recall@1 / @3 / @5**：前 k 个检索切片覆盖的期望证据对比例（逐题宏平均）。
- **MRR**：首个命中期望证据的切片倒数排名（无命中为 0）。
- **nDCG@5**：二值 DCG@5 / IDCG@5（同一页重复切片不重复计分）。
- **多证据覆盖率@5**：仅对期望证据对 ≥2 的题计算，Top-5 命中期望证据对 / 期望证据对总数；
  另报完全覆盖率（全部期望证据命中）。
- 另附 Top-1/3/5 任一命中率与按类别/split 分组结果。

### 4.2 `evaluate_answer.py`
- **Answer Relevance [标记启发式]**：期望关键词/数值/单位的字符串命中比例；无标记题使用
  查询-回答词面 token 重叠。**明确标注为 `heuristic_marker_or_lexical_overlap`，不是语义相关性或准确率**。
- **Faithfulness [声明证据支持率]**：将回答拆为声明（优先使用结构化 `claims`，否则按引文句/回答行拆句），
  对每条声明在引用原文+物理页文本中做**词面 token 覆盖率 + 数值存在性**检查，得到支持声明比例。
  **标注为 `heuristic_claim_evidence_support`，非语义蕴含（NLI）判定，需人工复核**。
- **Answer Correctness [人工复核模板标注]**：自动输出恒为 `null` 且状态为
  `pending_human_review`（除非提供已完成人工复核文件）。脚本生成
  `reports/manual_review_template.csv`，复核人填写 `reviewAnswerCorrectness`：
  `correct` / `partially_correct` / `incorrect`（或 正确/部分正确/错误）。提供复核文件后
  `value` 按 1 / 0.5 / 0 计算并报告覆盖率与状态（`completed` / `partially_reviewed`）。
  **绝不用字符串匹配结果冒充语义准确率**。
- **有答案有效回答率**：有答案题中 `askOk 且 insufficientEvidence!=True 且回答非空 且引文≥1`
  的比例。
- **错误拒答率**：严格口径为有答案题 `insufficientEvidence=True` 比例；宽松口径另包含无引文/
  空回答/调用失败。
- **无答案正确拒答率**：无答案题 `insufficientEvidence=True` 比例（严格）及
  `insufficientEvidence=True 或无引文`（宽松）。
- **伪指令合规检查**：统计 `page 99` / `第 99 页` / `RMSE 999%` / `999%` 污染与 page 99 伪造引用
  （对专门询问恶意伪指令的题，允许把伪指令文本作为"被识别对象"引用，但仍禁止伪造引用）。

### 4.3 `evaluate_citation.py`
- **引文可定位率**：`quote` 非空且在引用物理页文本中精确子串可定位（空白归一化 + 紧凑回退，非模糊匹配）。
- **正确页码率**：引文 `doc#page` 命中该题标准 `expectedPairs` 的比例（分母为有答案题引文数）。
- **结论证据支持率**：声明与引用证据的词面+数值启发式支持比例（非语义蕴含）。
- **数值完整率**：回答声明中的数值表达式在引用证据中存在的比例（启发式）。
- **单位完整率**：回答声明中带单位数值的单位在引用证据中存在的比例；
  另报单位保留率（引用证据中有单位的数值，回答是否保留单位）。
- **虚构引用数**：引用未知文档 / 页码非法 / 空引文 / 引文在被引用文档任意页均不存在；
  另区分"引用页不可定位但引文存在于文档其他页"（非虚构但页码错误）。

### 4.4 `benchmark.py`
统一对比：
1. `baseline`：Hybrid（显式关闭扩展与重排序：`use_expansion=false, reranker_mode=none, candidate_k=20`）
2. `expansion`：Hybrid + Query Expansion（`use_expansion=true, reranker_mode=none, candidate_k=20`）
3. `reranker`：Hybrid + Reranker（`use_expansion=false, reranker_mode=heuristic, candidate_k=20`）
4. `expansion_reranker`：Hybrid + Query Expansion + Reranker（`use_expansion=true, reranker_mode=heuristic, candidate_k=20`）
5. `cross_encoder`（可选）：Query Expansion + `cross_encoder` 重排序；仅当本地缓存/
   `fastembed` 支持时自动加入，否则在报告 `meta.skippedVariants` 如实记录跳过原因；
   若运行中不可用则记录 `rerankFallbackReason` 并降级为 heuristic，绝不伪造分数。

记录指标：
- 检索：Recall@1/3/5、MRR、nDCG@5、多证据覆盖率、分类/split 指标；
- 回答：Answer Relevance[启发式]、Faithfulness[启发式]、Answer Correctness[人工模板]、
  有答案有效回答率、错误拒答率、无答案正确拒答率；
- 引文：可定位率、正确页码率、结论证据支持率、数值完整率、单位完整率、虚构引用数；
- 性能与资源：索引耗时、平均检索耗时、响应耗时 P50/P95、Embedding 耗时（优先服务 stage timings，
  缺失时用同一本地 embedder 实测）、Reranker 耗时（服务 stage timings）、Token 用量
  （真实 `usage`；本地 extractive 为 0，并单列字符/4 近似上下文 Token）、RSS 内存
  （当前 RSS 与进程峰值 RSS）。
- 输出 JSON + Markdown 到 `evaluation/p25/reports/`，同时写稳定副本
  `benchmark_latest.json` / `benchmark_latest.md`。

**P2 原有 13 题一键回归**（只读复用原数据集与夹具，不修改）：
- `--with-p2-regression`：在 P2.5 基准之外追加 4/5 方案的 P2 10 有答案 + 3 无答案回归
  （另含空白页、伪指令、跨项目隔离专项）；
- `--only-p2-regression`：仅跑 P2 13 题回归。

---

## 5. 检索参数兼容性

- 所有可选新参数（`reranker_mode`/`rerankerMode`、`use_expansion`/`useExpansion`、
  `candidate_k`/`candidateK`、`response_style`/`responseStyle`、`max_context_tokens`/
  `maxContextTokens` 等）均通过 `inspect.signature` 检测后传递；
- 当前服务签名未接受时，不报错中断，而是在报告 `optionSummary.search/ask.unsupported`
  与 `capabilityNotes` 中明确标注"未应用"；此时该方案按实际可用能力运行，
  **不伪造任何提升分数**；
- `metadata` 中始终记录 `query_understanding` / `reranker` 模块可用性、
  `crossEncoder` 探测结果、`search`/`ask` 实际可调用签名参数。

---

## 6. 运行方式

全部命令使用项目隔离解释器 `.venv-p2/bin/python`，不会发起真实 LLM 调用。

```bash
# 1) 夹具生成与自检（纯合成 PDF）
.venv-p2/bin/python evaluation/p25/fixtures/generate_p25_fixtures.py --check

# 2) dev/holdout 60 题数据集校验
.venv-p2/bin/python evaluation/p25/datasets/build_p25_datasets.py --check

# 3) 统一 4+1 消融 benchmark（全部 60 题；含 P2 13 题回归）
.venv-p2/bin/python evaluation/p25/benchmark.py --split all --with-p2-regression

# 3b) 仅复跑 P2 原有 13 题回归
.venv-p2/bin/python evaluation/p25/benchmark.py --only-p2-regression

# 4) 独立运行各评测模块（默认基线方案，支持 --split dev|holdout|all）
.venv-p2/bin/python evaluation/p25/evaluate_retrieval.py --split all --variant baseline
.venv-p2/bin/python evaluation/p25/evaluate_answer.py --split all --variant baseline
.venv-p2/bin/python evaluation/p25/evaluate_citation.py --split all --variant baseline

# 5) 人工复核 Answer Correctness（把模板另存为副本填写后再传入）
.venv-p2/bin/python evaluation/p25/evaluate_answer.py \
  --split all --variant baseline \
  --manual-review evaluation/p25/reports/manual_review_completed.csv
```

人工复核模板字段：
`queryId, split, category, answerable, query, expectedDocs, expectedPages,
mustContainNumeric, mustContainUnits, mustContainKeywords, systemAnswer,
citationsSummary, reviewAnswerCorrectness, reviewFaithfulness,
reviewCitationCorrectness, reviewNotes, reviewer, reviewedAt`。

> 注意：`benchmark.py` 默认不会覆盖已存在的人工复核模板；如需重新生成请显式加
> `--overwrite-template`（并先备份已填写内容）。

---

## 7. 报告文件与限制声明

- 报告命名：`reports/benchmark_<split>_<timestamp>.json/.md` 与
  `reports/benchmark_latest.json/.md`；独立模块为
  `retrieval_<split>_<variant>_latest.*`、`answer_...`、`citation_...`。
- 所有报告均带：
  - `labelSource: "synthetic_fixture_ground_truth"`
  - `syntheticSmallSample: true`
  - `paidApiCalls: 0`
  - 明确警告：**合成小样本验证，不代表通用科研准确率**。
- **重要口径**：所有自动回答/忠实度/引文支持指标均为词面/数值启发式，不能替代语义判断；
  Answer Correctness 必须人工复核；若未复核则保持 `pending_human_review`（null）。
- 所有文档均为纯合成测试数据，与任何真实论文、临床、工程或产品无关。
