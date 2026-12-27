# ResearchFlow P1 多来源文献检索工作流（n8n 2.50.18）说明

本文件说明 `workflows/02-paper-search.json` 的导入、启动、参数配置、并行检索与容错、清洗去重规则，以及如何与 ResearchFlow 工作台的人工确认流程配合。

> **定位与安全边界**
> - 工作流固定 id 为 `rfP1SearchWf0002`（`active: false`、手动触发），便于 `import:workflow` / `execute --id=...` 重复定位与执行。
> - 仅真实调用公开只读接口 **OpenAlex** 与 **Crossref**，不硬编码任何 API Key / Token，不使用 `$env` 读取环境变量，不访问本地私密路径或私人项目数据。
> - 最终节点只输出**候选预览与人工确认提示**：**不自动写入/导入项目、不自动调用付费 LLM、不下载受限全文**。

---

## 1. 隔离安装、启动与导入

沿用项目隔离目录（不污染全局 n8n 与用户数据）：

- `.n8n-runtime/`：局部安装的 n8n（本机已验证 2.50.18）
- `.n8n-data/`：通过 `N8N_USER_FOLDER` 指定的独立用户数据目录

```bash
# 项目根目录；首次或重建环境时执行
mkdir -p .n8n-runtime .n8n-data
npm --prefix .n8n-runtime install n8n

# 启动隔离 n8n（监听 127.0.0.1:5678）
N8N_USER_FOLDER="$PWD/.n8n-data" \
N8N_HOST="127.0.0.1" \
N8N_PORT="5678" \
N8N_LISTEN_ADDRESS="127.0.0.1" \
N8N_DIAGNOSTICS_ENABLED="false" \
N8N_PERSONALIZATION_ENABLED="false" \
./.n8n-runtime/node_modules/.bin/n8n start
```

导入工作流（CLI 会读取 JSON 内固定的 `id: rfP1SearchWf0002`）：

```bash
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n import:workflow \
  --input="$PWD/workflows/02-paper-search.json"

# 查看固定 id 是否导入成功
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n list:workflow --onlyId

# 命令行手动执行
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n execute \
  --id=rfP1SearchWf0002 --rawOutput

# 如需发布当前版本（同样依赖固定 id）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n publish:workflow --id=rfP1SearchWf0002
```

也可在浏览器打开 `http://127.0.0.1:5678`，通过 **Workflows → Add workflow → Import from File** 选择 `workflows/02-paper-search.json`，确认画布从左到右无重叠后点击 **Test workflow / Execute workflow** 手动触发。不要开放公网监听或隧道。

如需联调工作台，先在另一终端启动本机工作台：

```bash
python3 workbench/server.py --open
```

测试/验收请加 `--data-dir` 指向临时目录并使用空闲端口，避免触碰正式数据。

---

## 2. 参数配置

双击 **`参数配置`**（Set 节点，v3.4）修改以下字段：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `workbenchUrl` | `http://127.0.0.1:8765` | 本机工作台地址；本工作流仅随输出记录与提示，不自动向其发起写请求 |
| `projectId` | `REPLACE_WITH_PROJECT_ID` | 占位符，仅随输出记录；可留空、保留占位符或填入 32 位小写十六进制项目 ID；**工作流绝不写入/修改任何项目** |
| `query` | `MEMS differential pressure sensor temperature compensation machine learning` | 公开合成示例英文检索式；校验为非空且 ≤500 字符 |
| `queryZh` | 空 | 可选中文检索式，仅随结果记录；公开 API 检索使用 `query` |
| `limitPerSource` | `10` | 每个来源抓取条数，**严格校验为 1..50 的整数** |
| `yearFrom` | 空 | 可选起始发表年份（1800..2100）；为空表示不限；同时用于 OpenAlex `from_publication_date` 与 Crossref `from-pub-date` |
| `yearTo` | 空 | 可选结束发表年份（1800..2100）；不得小于 `yearFrom` |
| `sources` | `openalex,crossref` | 逗号/分号/空格分隔或 JSON 数组（如 `["openalex","crossref"]`）；仅允许 `openalex`、`crossref`，至少选一个 |
| `enrichMissingAbstracts` | `false` | 是否请求缺摘要补全的标记。本工作流只记录并提示，**不会自动逐篇补全**；实际补全应在工作台检索接口中显式开启 |
| `risText` | 空 | 可选 RIS 原文占位；本工作流不解析、不上传、不回显其内容，仅记录是否提供；如需处理 RIS 请走工作台 `POST /api/search/run` |
| `batchId` | `S<yyyyMMdd-HHmmss>` 动态表达式 | 批次标识；可改为固定值用于人工对账 |

校验节点遇到空 `query`、非法来源、`limitPerSource` 越界、年份区间错误或非法 `projectId` 会直接抛出中文错误并停止执行，不会继续发起外部请求。

---

## 3. 节点流程与画布布局

画布从左到右：`手动触发 → 参数配置 → 校验检索参数 → 并行分支 → 合并两来源结果 → 合并与严格去重 → 统计汇总 → 输出人工确认提示`。上方另有 3 张中文说明便签（只读，不参与执行）。

| 节点（中文） | 类型（版本） | 作用与真实逻辑 |
| --- | --- | --- |
| `手动触发` | `manualTrigger` (v1) | 人工启动，避免后台自动抓取 |
| `参数配置` | `set` (v3.4) | 提供上述全部默认参数 |
| `校验检索参数` | `code` (v2) | 校验 query / sources / limitPerSource(1..50) / 年份 / 布尔值与占位 projectId；构造带编码和年份过滤的 OpenAlex、Crossref GET URL；不写项目、不调用付费 LLM |
| `判断是否检索 OpenAlex` / `判断是否检索 Crossref` | `if` (v2.2) | 按 `sources` 选择实际执行的分支 |
| `检索 OpenAlex 文献` | `httpRequest` (v4.2) | `GET https://api.openalex.org/works?search=...&per_page=...`（可带 `filter=from_publication_date:...` / `to_publication_date:...`），无硬编码密钥 |
| `检索 Crossref 文献` | `httpRequest` (v4.2) | `GET https://api.crossref.org/works?query.bibliographic=...&rows=...`（可带 `filter=from-pub-date:...` / `until-pub-date:...`），携带合规 `User-Agent: ResearchFlow/1.0` |
| `清洗 OpenAlex 文献` | `code` (v2) | 还原 `abstract_inverted_index` 为纯文本摘要；提取标题/作者/年份/期刊/DOI/来源 URL，生成 `sourceMap`、`candidateId`、`dedupeKey`，标记缺摘要；失败时输出 `status: failed` 来源报告 |
| `清洗 Crossref 文献` | `code` (v2) | 去除 Crossref `abstract` 的 JATS XML 标签、解码常见实体并折叠空白；提取同等标准化字段；失败时输出来源报告 |
| `合并两来源结果` | `merge` (v3.3, append, 2 输入) | input 0 接 OpenAlex 清洗、input 1 接 Crossref 清洗，汇总两路来源报告与候选 |
| `合并与严格去重` | `code` (v2) | DOI 优先与严格防误合并；合并 `sources`/`sourceMap`；补全仅缺失字段；输出来源报告与去重摘要 |
| `统计汇总` | `code` (v2) | 计算 `totalHits`、`fetchedCount`、`dedupedCount`、`uniqueCount`、`missingAbstractCount`、`screenableCount`、`failedSources` 等统计与整体 `completed/partial/failed` 状态 |
| `输出人工确认提示` | `code` (v2) | 输出候选预览、统计、失败来源详情、人工确认提示与工作台人工操作指引；不自动导入、不调用付费 LLM |

---

## 4. 并行多来源容错、重试与 n8n 2.50.18 注意事项

- **并发与隔离**：OpenAlex 与 Crossref 为两个独立并行分支，单个来源失败不会中断另一来源；清洗节点始终输出一条来源报告（成功或失败），因此 `合并两来源结果` 至少收到一条，统计节点可给出 `partial` 或 `failed`。
- **有限重试**：两个 HTTP Request 节点均设置：
  - `retryOnFail: true`
  - `maxTries: 3`（首次请求 + 最多 2 次重试，符合契约 `max_retries=2`）
  - `waitBetweenTries: 1000`（固定 1 秒间隔，n8n 内置重试不支持自定义指数退避；服务端 Python 检索实现使用指数退避）
  - `onError: "continueRegularOutput"`
  - `options.timeout: 30000`（30 秒）
- **n8n 2.50.18 重要坑**：HTTP Request v4.2 的 `retryOnFail` 会把节点输出 JSON 中出现顶层 `error` 字段（包括 HTTP 200 但 JSON 含 `error` 字段的情况）视为失败并再次尝试。因此：
  - 本工作流只对 **OpenAlex / Crossref 这类公开只读 GET API** 谨慎开启 `retryOnFail`，并同时配置 `onError: continueRegularOutput`，让最终失败继续进入清洗节点记录错误，而不是中断整个流程；
  - **绝不对 Python 内部接口启用 `retryOnFail`**（例如返回 HTTP 200 且 JSON 含业务 `error` 字段的接口），否则会产生无意义的重复请求甚至重复副作用；如未来增加内部接口分支，应使用显式错误判断分支或关闭 n8n 重试、由后端统一重试；
  - 清洗节点同时兼容三种失败形态：HTTP 节点 `continueRegularOutput` 产生的 `{ error: ... }`、HTTP `200` 但响应体含 `error` 字段、以及非 2xx/空响应；失败来源报告包含 `status: "failed"`、`errorCode`、`errorMessage`、`fetchedCount: 0`，并最终汇入 `stats.failedSources`。
- 公开检索不需要也不应硬编码 API Key；若未来需要 OpenAlex 服务端密钥或 Crossref Polite Pool `mailto`，只应放在 Python 服务端环境变量中，且不得写入工作流 JSON、日志或前端。

---

## 5. 清洗、严格去重与统计口径

1. **OpenAlex 摘要还原**：读取 `abstract_inverted_index`（`{ 词: [位置...] }`），按位置升序拼接为纯文本并折叠空白；缺失时 `abstractText: ""`、`hasAbstract: false`、`abstractStatus: "needs_abstract"`。
2. **Crossref 摘要清洗**：移除 `<jats:...>` 等 XML 标签、解码 `&amp;`/`&#x...;` 等常见实体、折叠空白；缺失时同样标记 `needs_abstract`。
3. **标准化字段**：保留 `title`、`authors`、`year`、`doi`、`abstractText`、`journal`、`sourceDatabase`、`sources`、`sourceUrl`、`retrievedAt`、`batchId`、`rawQuery`、`sourceMap`、`fulltextStatus: "待获取"`、`hasAbstract`、`abstractStatus`、`dedupeStatus`、`dedupeKey`、`candidateId`（32 位十六进制）等治理字段。
4. **严格去重规则（与 P1 契约一致）**：
   - DOI 归一化：去 `https://doi.org/`、`doi:` 前缀、查询串与末尾标点，转小写；保留 DOI 中间的点号等合法字符。
   - 双方均有非空 DOI 且不同：**严禁合并**，两条都保留，标记 `dedupeStatus: "doi_conflict_kept"` 并计入 `stats.doiConflictCount`。
   - 双方均有非空 DOI 且相同：**合并**（DOI 优先）。
   - 仅一方有 DOI 或双方均无 DOI，且标题+年份的 `reference_key`（NFKC 规范化、小写、折叠空白 + `|` + 年份）相同且标题非空：**合并**，补全缺失的 DOI、摘要、作者、期刊、来源 URL 等字段。
   - 合并时合并 `sources`（去重有序）与 `sourceMap`，**不覆盖已有非空字段**。
5. **统计字段**：
   - `totalHits`：各来源报告 `totalHits` 之和；
   - `fetchedCount`：各来源实际抓取候选数之和（去重前）；
   - `dedupedCount = fetchedCount - uniqueCount`；
   - `uniqueCount`：去重后候选数；
   - `missingAbstractCount`：去重后仍缺摘要的候选数；
   - `screenableCount = uniqueCount - missingAbstractCount`；
   - `failedSources`：失败来源名称数组（如 `["openalex"]`），详细原因见 `sourceReports[].errorCode/errorMessage`。
   - 另含 `doiConflictCount`、`newCount`、`existingMatchCount` 等辅助统计供人工核对。

---

## 6. 与 ResearchFlow 工作台配合（双路径说明）

> **两条独立检索路径说明**：
> - **工作台智能检索页（`#smart-search`）**：由 Python 后端 `POST /api/search/run` 直接执行（支持 OpenAlex、Crossref、本地 RIS、缺摘要补全与策略确认校验），适合日常研究与入库。
> - **n8n 工作流模板（`workflows/02-paper-search.json`）**：独立运行的自动化预览/核对工作流，不直接写库、不自动调用付费 LLM。单源勾选时未勾选分支会经对应清洗节点输出 `status: "skipped"`，不会挂起 Merge 节点。

本工作流是**预览/核对**工具，不直接写库。需要将检索结果落库时，请由人工走工作台流程：

1. **服务端执行检索并可选取补全/RIS**：`POST /api/search/run`
   ```json
   {
     "projectId": "<32位十六进制项目ID>",
     "query": "MEMS differential pressure sensor temperature compensation machine learning",
     "queryZh": "可选中文检索式",
     "sources": ["openalex", "crossref"],
     "limitPerSource": 10,
     "yearFrom": 2015,
     "yearTo": 2026,
     "enrichMissingAbstracts": false,
     "risText": "可选 RIS 原文字符串",
     "batchId": "可选"
   }
   ```
   服务端会执行同样的标准化、严格去重与统计，落入 `search_runs` / `search_candidates` 等独立表，并返回 `runId`、`status`、`stats`、`sources`、`candidates`。本工作流输出中的 `workbenchGuidance.requestPreview` 可作为填写该请求的参考；`queryZh` 用于工作台记录，`enrichMissingAbstracts` 与 `risText` 的实际处理以工作台接口为准。
2. **人工核对候选**：通过 `GET /api/search/runs?projectId=<id>` 与 `GET /api/search/runs/{runId}` 查看完整统计、各来源状态与候选列表。
3. **人工确认后再导入**：由人工确认选中候选后，调用 `POST /api/search/runs/{runId}/import`，提交 `{ "projectId": "...", "revision": <当前项目 revision>, "candidateIds": [...] }`。服务端在 `BEGIN IMMEDIATE` 原子事务中校验 `revision`（冲突返回 `409 REVISION_CONFLICT`），执行共享去重与增量合并，绝不覆盖人工评审字段，并递增 `revision`。
4. 本工作流**不会**调用 `POST /api/search/run`、`POST /api/search/runs/{runId}/import` 或任何项目写接口，也不会修改 `projects.sqlite3`；所有持久化动作必须由人工在工作台或命令行显式触发。

---

## 7. 隐私、限流与安全注意事项

- **禁止上传私人项目**：不要把真实项目 ID、项目备份、私人研究资料或用户路径写入工作流默认值、便签、日志或节点输出；`projectId` 保持占位符即可。
- **禁止自动批量调用付费 LLM**：本工作流不含任何 LLM 节点，也不自动调用模型或付费 API；不要自行添加自动触发/循环调用付费 LLM 的节点。
- **禁止下载受限全文**：本工作流只读取 OpenAlex / Crossref 公开元数据与摘要，不抓取出版商全文、不绕过付费墙。
- **不保存/不回显敏感文本**：`risText` 只统计是否填写与字符数，不进入输出载荷；运行历史如包含真实项目信息，请仅在隔离 `.n8n-data/` 中保留，不要提交到版本库。
- **限流礼貌**：公开接口请保持 `limitPerSource ≤ 50`、手动触发、避免短时间内高频重复执行；Crossref 请求已带 `User-Agent: ResearchFlow/1.0`，遇到 `429` / `5xx` 依赖有限重试与失败汇总，不要绕过限流或并发轰炸。
- **本机隔离**：n8n 仅监听 `127.0.0.1`，不开放公网隧道；`.n8n-runtime/` 与 `.n8n-data/` 应保持在 `.gitignore` 中。

---

## 8. 离线校验

执行测试验证 JSON 结构、固定 id、无重复节点/无悬空连接、中文节点与安全红线，并通过 `subprocess + node` 离线验证 Code 节点内的 URL 构造、OpenAlex `abstract_inverted_index` 还原、Crossref JATS 清洗、DOI 冲突防误合并、统计汇总与人工确认输出逻辑：

```bash
python3 -m unittest tests/test_search_workflow.py -v
```
