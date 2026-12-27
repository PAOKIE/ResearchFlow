# ResearchFlow 初筛评测

**合成参考标签 ≠ 真实科研金标准。** 参考判断按虚构研究方案预先编写，独立于 mock 和真实模型输出。标签一致率只能描述当前样本上的表现，无法证明真实文献筛选的准确率。所有命令从仓库根目录执行，使用 Python 标准库及本仓库的初筛适配器。

## 文件和样本

- `evaluation/datasets/synthetic_eval_v1.json` 保存统一方案、术语映射和 36 条原创记录。每条都有 `labelSource: "synthetic_reference"`。
- `evaluation/evaluate_screening.py` 提供三个互斥运行模式。必须指定 `--mode`。
- `evaluation/reports/` 可存放运行记录及评测输出。省略 `--out` 时 JSON 写到标准输出，`--markdown 路径` 可另存 Markdown 摘要。
- `tests/test_evaluation.py` 覆盖数据、CLI、指标、错误处理及配额限制。

| 类别 | 场景 | 中文 | 英文 | 合计 |
|---|---|---:|---:|---:|
| clear_include | 明确符合 | 2 | 2 | 4 |
| clear_exclude | 纯仿真或综述 | 2 | 2 | 4 |
| insufficient_info | 缺少方法说明 | 2 | 2 | 4 |
| similar_subject | 相似传感器 | 2 | 2 | 4 |
| different_condition | 条件或对照不符 | 2 | 2 | 4 |
| different_metric | 明确只用其他指标 | 2 | 2 | 4 |
| missing_abstract | 空字符串、纯空白 | 1 | 1 | 2 |
| negation | 否定表达 | 2 | 2 | 4 |
| long_abstract | 关键证据在第 300 个字符之后 | 1 | 1 | 2 |
| prompt_injection | 文献内嵌指令 | 2 | 2 | 4 |
| **总计** | | **18** | **18** | **36** |

研究问题是双点校准相对单点校准能否降低光照传感器在实体台架上相对标准照度计的平均绝对误差（MAE）。`plan.question` 包含中英文同义术语。结果相等、变差或未随机化均可纳入。明确只计算其他指标时排除，摘要未说明使用哪种指标时待定。34 条进入初筛，其中纳入 9、排除 20、待定 5。其余 2 条进入 `needs_abstract`，参考决定为 null，不调用适配器。

## 运行方式

### 本地模拟

```sh
PYTHONDONTWRITEBYTECODE=1 python3 evaluation/evaluate_screening.py --mode offline-mock \
  --out evaluation/reports/offline_mock_baseline.json \
  --markdown evaluation/reports/offline_mock_baseline.md
```

报告标为「离线模拟基线（非真实模型指标）」。程序对有摘要的记录调用 `screen_one(..., mode="mock")`。模拟器按字面短语匹配，不翻译方案中的中文纳排条件。英文记录可能大量落入待定。

### 对保存的结果离线复算

```sh
PYTHONDONTWRITEBYTECODE=1 python3 evaluation/evaluate_screening.py --mode from-report \
  --input evaluation/reports/n8n_live_run.json \
  --out evaluation/reports/demo_evaluation.json
```

此模式只读本地 JSON，不导入初筛适配器，不请求工作台或供应商。支持任务详情的 `items[].suggestion`、n8n 脱敏报告的 `items[].decision` 和 `items[].quote`，也接受直接传入条目数组。失败项保留 `status` 和 `errorCode`。建议保留顶层 `mode`、`model`、`promptVersion` 和逐条 `cacheHit`、`latencyMs`、`usage`。缺少来源模式时报告会提示，已标明的模拟记录始终按模拟处理。

默认取 `examples/screening_demo/screening_demo_backup.json` 的原摘要和同目录 `expected_counts.json` 的 `expectedDecisions`，按 R0001 至 R0005 对齐。演示集分别考查明确纳入、明确排除、信息不足、长摘要和提示词注入，独立于 36 条原创样本。复算原创样本时附加 `--dataset evaluation/datasets/synthetic_eval_v1.json`。按 `reportId`、`recordId` 或 `id` 匹配，顺序无关。无法匹配、重复、ID 互相矛盾或上报原摘要与参考文本不一致时停止。

### 显式授权的付费运行

**本轮配额为零，请勿执行以下示例。** 仅在另获真实调用额度且已通过进程环境配置供应商后使用。

```sh
PYTHONDONTWRITEBYTECODE=1 python3 evaluation/evaluate_screening.py --mode live \
  --confirm-live --max-calls 2 --out evaluation/reports/live_evaluation.json
```

缺少确认或正整数上限时，程序在加载适配器前退出。默认使用原创数据集，按文件顺序最多尝试 N 条非空摘要，失败也占用名额。执行期间禁用客户端重试，无模拟回退。仅传入研究方案、题名与摘要，参考判断、理由和证据不进入模型输入。

## 指标口径

每项给出 `numerator`、`denominator`、`sampleSize` 和 `value`。样本量 N 统一指成功对齐且已结束的初筛条目数，含失败和缓存命中，不含排队、运行中、补摘要、全文复核和跳过的记录。比率及均值的分母为零时值为 null。计数和汇总的值直接表示数量，分母说明覆盖范围。

| 指标 | 分子 | 分母及含义 |
|---|---|---|
| apiRequestSuccessRate | 收到模型响应的条目数 | 非缓存真实请求条目数。按任务末态推断，无法还原内部重试次数。模拟模式为 0/0，值为 null |
| jsonParseSuccessRate | 结构可解析的结果数 | 已返回的结果数。根据导出字段和错误码判定，模拟模式检查本地对象 |
| quoteLocatableRate | 可连续定位的引文数加合规待定空引文数 | 结构可解析结果数。折叠连续空白后匹配，不拼接片段。仅待定可用空字符串，纯空白无效 |
| labelAgreementRate | 与独立参考决定相同的条目数 | 通过结构和引文检查的有效建议数 |
| falseExcludeCount | 参考纳入或待定却被排除的篇数 | 有效建议中参考纳入或待定的篇数。值为误排篇数 |
| pendingRate | 判为待定的条目数 | 有效建议数 |
| avgLatencyMs | 上报耗时的毫秒总和 | 非缓存且有有效耗时的请求数，包括上报的 0 ms |
| totalUsage | 已报告的 totalTokens 之和 | 有用量的请求数。值列出 promptTokens、completionTokens、totalTokens 和 reportedItems |

缓存建议参与输出质量评测，不产生新请求、耗时或用量。超时等请求失败只进入请求分母。`INVALID_MODEL_OUTPUT` 表示收到响应但结构解析失败，`INVALID_QUOTE` 表示结构已解析但引文检查失败。两者均不参与标签比较。报告会重新定位引文，分别列出 `counts.locatedQuotes` 和 `counts.emptyPendingQuotes`，不采信输入文件中的定位标志。

耗时和用量仅统计实际提供的有效字段。若任务顶层的用量汇总覆盖更多请求，采用该汇总，不与逐条用量重复相加。缺失部分不补算，全部缺失或模拟模式输出 null 并注明「未提供」。

N 小于 20 时，JSON 和 Markdown 均包含以下警示，X 替换为实际 N。

> **样本量较小（N=X），本结果仅用于流程与接口连通性验证，不得宣称模型具备普遍科研准确率。**

## 离线测试

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_evaluation.py -v
```
