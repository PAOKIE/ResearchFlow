# ResearchFlow P3 提取与对比编排工作流（n8n 2.50.18）配置说明

本文件说明 `workflows/05-paper-extraction.json`（固定工作流 id：`rfP3ExtractWf005`）与 `workflows/06-paper-comparison.json`（固定工作流 id：`rfP3CompareWf006`）的导入、发布、隔离启动、环境变量、Webhook 契约、ID-only 隐私策略、与统一启动器的配合方式、失败恢复，以及纯 Python 回退路径。

> **安全与隐私边界**
> - 仅监听本机回环 `127.0.0.1:5678`；两个工作流默认 `active: false`，必须显式导入并发布/激活后才会注册 Webhook。
> - 服务间鉴权沿用 `01b-screening-webhook.json` / `03-index.json` / `04-rag-query.json`：请求头 `x-researchflow-token`（大小写不敏感）与 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 做纯 JS 恒定时间逐字符 XOR 比对；**工作流 JSON 不硬编码任何令牌、API Key、真实项目/任务/论文 ID 或私人绝对路径**。
> - **ID-only 载荷**：全链路只传递 `jobId`、`projectId`、`comparisonId`、`documentId` / `documentIds`、非敏感计数与固定错误码/警告码。严禁 PDF 二进制、PDF 全篇正文、提取字段正文、原文引句、对比矩阵正文、API Key 或环境变量进入 n8n 执行日志。
> - **SSRF 白名单**：`workbenchUrl` / `backendUrl` 仅允许 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`（端口 `1..65535`），拒绝公网域名、`https`、`file://`、路径、查询串、认证信息 `@` 与 IPv6 地址。
> - **人工复核门禁**：自动提取结果的 `verificationStatus` 默认 `pending`；本工作流只写“待复核状态”，绝不把自动结果标记为已复核，也不改写人工已确认或已修改记录；对比工作流只读取复核状态并输出 `PENDING_MANUAL_REVIEW` 警告。
> - **n8n 2.50.18 重试坑**：所有内部 HTTP Request 节点固定 `retryOnFail: false`、`onError: "continueRegularOutput"`，规避 HTTP 200 响应含顶层 `error` 字段时触发重复请求的副作用；工作流不建立无界重试回环。

---

## 1. 两个工作流的定位对比

| 对比项 | `05-paper-extraction.json` | `06-paper-comparison.json` |
| --- | --- | --- |
| 固定工作流 id | `rfP3ExtractWf005` | `rfP3CompareWf006` |
| Webhook 入口 | `POST /webhook/researchflow-extraction` | `POST /webhook/researchflow-comparison` |
| 响应模式 | `responseMode: "responseNode"` | `responseMode: "responseNode"` |
| 核心目标 | 按提取任务逐篇触发结构化提取，失败隔离、继续下一篇 | 触发多论文对比执行（标准化/可比性/四类矩阵/三层空白）并落库 |
| 后端读取 | `GET /api/extraction/jobs/{jobId}?projectId=...` | `GET /api/comparison/{comparisonId}?projectId=...`（上下文，可降级） |
| 后端回调 | `POST /api/extraction/jobs/{jobId}/documents/{docId}/process` | `POST /api/comparison/{comparisonId}/execute` |
| 循环 | `SplitInBatches v3` 逐篇循环（`batchSize: 1`） | 无循环，单次执行 |
| 请求参数 | `jobId`、`projectId`、可选 `documentIds`、可选 `workbenchUrl` | `comparisonId`、`projectId`、必填 `documentIds`、可选 `workbenchUrl` |
| 关键分支 | 是否通过鉴权校验 / 是否已取消 / 是否有待处理论文 / 是否单篇提取成功 | 是否通过鉴权校验 / 是否可执行对比 |
| 最终响应 | 精简五字段：`jobId/status/processedDocs/failedDocs/warningsCount` | 紧凑摘要：ID、状态、固定错误码、四态计数、矩阵/空白/警告计数与警告码 |
| 默认状态 | `active: false` | `active: false` |

> 所有核心算法均在 Python 后端：n8n 只负责鉴权、参数校验、任务读取、循环调度、分支与白名单汇总，**不实现提取/对比算法，不直连 SQLite，不调用外部大模型，不保存密钥**。

---

## 2. 隔离安装、启动与环境变量

沿用项目既有隔离目录，不污染全局 n8n 与用户数据：

- `.n8n-runtime/`：局部安装的 n8n（本机已验证 `2.50.18`）
- `.n8n-data/`：通过 `N8N_USER_FOLDER` 指定的独立数据目录（含 `0600` 权限的 `.webhook-token`）

```bash
# 项目根目录；首次或重建环境时执行
mkdir -p .n8n-runtime .n8n-data
npm --prefix .n8n-runtime install n8n
```

启动 n8n 前必须设置以下环境变量：

| 环境变量 | 建议值 | 说明 |
| --- | --- | --- |
| `N8N_USER_FOLDER` | `"$PWD/.n8n-data"` | 隔离用户数据目录，避免污染 `~/.n8n` |
| `N8N_HOST` | `"127.0.0.1"` | 仅本机可访问 |
| `N8N_PORT` | `"5678"` | 默认端口；更换后需同步后端 Webhook 地址 |
| `N8N_LISTEN_ADDRESS` | `"127.0.0.1"` | 仅监听回环地址 |
| `N8N_BLOCK_ENV_ACCESS_IN_NODE` | **必须 `"false"`** | n8n 2.50.18 默认禁止节点读取 `$env`；不设为 `false` 会导致鉴权节点 `env_access_blocked`、HTTP 请求头令牌表达式失败 |
| `RESEARCHFLOW_WEBHOOK_TOKEN` | 32+ 字节随机令牌 | Python 后端、启动器与 n8n 必须使用同一值；推荐由 `start_researchflow.py` 生成并写入权限 `600` 的 `.n8n-data/.webhook-token` |
| `RESEARCHFLOW_BACKEND_URL` | `"http://127.0.0.1:8765"`（可选） | P3 新增：Python 工作台后端地址；n8n 节点优先读取该变量，**缺省回退到 `http://127.0.0.1:8765`**，只接受本机回环 http 地址 |
| `N8N_DIAGNOSTICS_ENABLED` | `"false"` | 关闭诊断上报 |
| `N8N_PERSONALIZATION_ENABLED` | `"false"` | 关闭个性化提示 |

手动启动示例（与统一启动器保持同样的环境契约）：

```bash
TOKEN="$(cat "$PWD/.n8n-data/.webhook-token")"
N8N_USER_FOLDER="$PWD/.n8n-data" \
N8N_HOST="127.0.0.1" \
N8N_PORT="5678" \
N8N_LISTEN_ADDRESS="127.0.0.1" \
N8N_BLOCK_ENV_ACCESS_IN_NODE="false" \
RESEARCHFLOW_WEBHOOK_TOKEN="$TOKEN" \
RESEARCHFLOW_BACKEND_URL="http://127.0.0.1:8765" \
N8N_DIAGNOSTICS_ENABLED="false" \
N8N_PERSONALIZATION_ENABLED="false" \
./.n8n-runtime/node_modules/.bin/n8n start
```

> 请勿把真实令牌、API Key 或项目/论文 ID 写入工作流 JSON、前端代码、文档示例或日志。若后端端口不是 `8765`，请通过 `RESEARCHFLOW_BACKEND_URL` 注入 n8n 进程，或在 Webhook 请求体中传入合法的回环 `workbenchUrl`。

---

## 3. 导入与发布（n8n 2.50.18 CLI）

所有命令均在项目根目录执行，并显式指定隔离的 `N8N_USER_FOLDER`：

```bash
# 导入两个 P3 工作流（JSON 内固定 id，默认 active: false）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n import:workflow \
  --input="$PWD/workflows/05-paper-extraction.json"

N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n import:workflow \
  --input="$PWD/workflows/06-paper-comparison.json"

# 确认固定 id 已导入
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n list:workflow --onlyId

# 发布当前版本（n8n 2.50.18 使用 publish:workflow；update:workflow 已弃用）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n publish:workflow --id=rfP3ExtractWf005

N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n publish:workflow --id=rfP3CompareWf006
```

说明：

- `publish:workflow` 的 `--all` 在 2.50.18 已不受支持，请使用固定 `--id=...`。
- CLI 发布后需重启 n8n 服务（或在 n8n Web UI 顶部切换发布/激活开关、重启路由），确保 `/webhook/researchflow-extraction` 与 `/webhook/researchflow-comparison` 注册到运行中的 HTTP 路由表。
- 也可在浏览器打开 `http://127.0.0.1:5678`，通过 **Workflows → Add workflow → `...` → Import from File** 依次导入两个 JSON，确认画布从左到右节点无重叠、3 张中文说明便签与全部中文功能节点齐全后，手动激活/发布。
- 未激活/未发布时，后端调用 Webhook 应明确失败并报告 `N8N_UNREACHABLE` / Webhook 404，不得伪装为 n8n 执行成功。

### 与统一启动器（`start_researchflow.py`）配合方式

运行 `.venv-p2/bin/python start_researchflow.py --open`，启动器会生成或读取 `RESEARCHFLOW_WEBHOOK_TOKEN`，并在启动 n8n 时导入和发布 `05-paper-extraction.json` 与 `06-paper-comparison.json`。工作台和 n8n 共用此令牌。手动部署时请按第 3 节操作。

后端发起调用时固定使用本机回环地址：

- `POST http://127.0.0.1:5678/webhook/researchflow-extraction`
- `POST http://127.0.0.1:5678/webhook/researchflow-comparison`

请求头均带 `X-ResearchFlow-Token: <RESEARCHFLOW_WEBHOOK_TOKEN>`，请求体只包含本文件第 4 节列出的 ID 字段。

---

## 4. 接口契约

### 4.1 `05` 论文数据提取工作流

#### 请求

```http
POST /webhook/researchflow-extraction
X-ResearchFlow-Token: <RESEARCHFLOW_WEBHOOK_TOKEN>
Content-Type: application/json

{
  "jobId": "<32位小写hex>",
  "projectId": "<32位小写hex>",
  "documentIds": ["<32位小写hex>", "<32位小写hex>"],
  "workbenchUrl": "http://127.0.0.1:8765"
}
```

`documentIds` 与 `workbenchUrl` 均为可选字段：

- `documentIds` 提供时须为非空、元素均为 32 位小写 hex 的数组，自动去重；不提供时由读取任务接口返回待处理论文 ID 列表；任务响应缺省文档结构时才回退使用请求中的 `documentIds`。
- `workbenchUrl` 优先被 `$env.RESEARCHFLOW_BACKEND_URL` 覆盖；两者均缺省时使用 `http://127.0.0.1:8765`；显式传入非法值直接 `400`。

校验规则（任一不合法在入口拒绝，不调用任何后端接口）：

| 字段 | 必填 | 规则 | 失败原因码 |
| --- | --- | --- | --- |
| 请求头令牌 | 是 | 与 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 大小写不敏感恒定时间比对 | `env_access_blocked` / `missing_server_token` / `missing_request_token` / `invalid_token`（`401`） |
| `jobId` | 是 | `/^[a-f0-9]{32}$/` | `invalid_job_id` |
| `projectId` | 是 | `/^[a-f0-9]{32}$/` | `invalid_project_id` |
| `documentIds` | 否 | 非空数组，每项 32 位小写 hex，最多 500 项并去重 | `invalid_document_ids` |
| `workbenchUrl` | 否 | 仅 `http://127.0.0.1:<port>` / `http://localhost:<port>`，端口 `1..65535` | `invalid_workbench_url` |

#### 响应

- 鉴权失败（`401`）：
  ```json
  { "accepted": false, "errorCode": "UNAUTHORIZED", "reason": "invalid_token" }
  ```
- 参数校验失败（`400`）：
  ```json
  { "accepted": false, "errorCode": "INVALID_REQUEST", "reason": "invalid_job_id" }
  ```
- 成功/部分成功/取消（`200`）或任务读取失败/全部单篇失败（`502`），响应体**严格只含五个字段**：
  ```json
  {
    "jobId": "<32位小写hex>",
    "status": "completed",
    "processedDocs": 3,
    "failedDocs": 0,
    "warningsCount": 2
  }
  ```
  `status` 取值：`completed`（全部成功或任务已完成/空列表）、`partial`（部分单篇失败仍继续其余）、`failed`（任务读取失败或本次全部单篇失败）、`cancelled`（任务已取消）。`processedDocs` 为任务已处理文档总数（含本次之前已处理），`failedDocs` 为本次失败篇数，`warningsCount` 为任务既有警告与本次单篇警告计数之和；**不返回任何原文、提取字段、错误原文或凭据**。

#### 后端契约（Python 负责实现）

1. 读取任务：`GET {{ backendUrl }}/api/extraction/jobs/{jobId}?projectId={projectId}`（携带 `X-ResearchFlow-Token`）。工作流兼容以下任务摘要字段：
   - 任务状态：`status`（`queued` / `running` / `completed` / `partial` / `failed` / `cancelled` 等）；
   - 待处理列表：`pendingDocumentIds`（或 `pendingDocs` / `queuedDocumentIds` / `pendingDocumentList`）；
   - 或文档数组：`documents` / `items` / `documentStatuses`，每项含 `documentId`、`status` / `state` / `extractionStatus`；`pending/queued/created/waiting/not_started/todo/retry/retry_pending/failed/error` 视为待处理（`failed` 可被重跑以支持局部恢复），`completed/extracted/processed/pending_review/awaiting_review/review_pending` 视为已处理；
   - 可选计数：`processedDocs` / `completedDocs` / `warningsCount` / `warningCount` / `warnings`。
2. 单篇处理：`POST {{ backendUrl }}/api/extraction/jobs/{jobId}/documents/{docId}/process`，请求体仅 `{ "projectId": "<32位小写hex>" }`。后端在单篇事务内完成：**章节识别 → 证据检索（证据召回） → 结构化提取 → Schema 校验 → 引文核验（引用核验） → 数值与单位校验 → 写入待复核状态**，并返回非敏感结果：
   ```json
   {
     "documentId": "<32位小写hex>",
     "status": "pending_review",
     "verificationStatus": "pending",
     "warningsCount": 2
   }
   ```
   成功状态可含 `completed/extracted/processed/done/ok/success/pending_review/awaiting_review/review_pending/review`；失败状态/字段可含 `failed/error/cancelled` 或 `error` / `errorCode` / `ok:false` / `statusCode>=400`。响应中如包含原始错误文本、提取字段正文或全文，工作流分类节点只保留规范化 `errorCode` 与计数，不进入执行输出。
3. 人工复核门禁由 Python 与工作台保证：自动提取记录默认 `pending`，重跑不得覆盖人工已确认或已修改记录；n8n 不写 `verified` 字段。

### 4.2 `06` 多论文对比工作流

#### 请求

```http
POST /webhook/researchflow-comparison
X-ResearchFlow-Token: <RESEARCHFLOW_WEBHOOK_TOKEN>
Content-Type: application/json

{
  "comparisonId": "<32位小写hex>",
  "projectId": "<32位小写hex>",
  "documentIds": ["<32位小写hex>", "<32位小写hex>"],
  "workbenchUrl": "http://127.0.0.1:8765"
}
```

| 字段 | 必填 | 规则 | 失败原因码 |
| --- | --- | --- | --- |
| 请求头令牌 | 是 | 同 `05` 恒定时间比对 | 同 `05`（`401`） |
| `comparisonId` | 是 | `/^[a-f0-9]{32}$/` | `invalid_comparison_id` |
| `projectId` | 是 | `/^[a-f0-9]{32}$/` | `invalid_project_id` |
| `documentIds` | 是 | 非空数组，每项 32 位小写 hex，最多 100 项并去重 | `invalid_document_ids` |
| `workbenchUrl` | 否 | 仅本机回环 http 地址 | `invalid_workbench_url` |

#### 后端契约

1. 读取上下文（可选降级）：`GET {{ backendUrl }}/api/comparison/{comparisonId}?projectId={projectId}`（携带 `X-ResearchFlow-Token`）。工作流只读取非敏感字段：
   - `documentIds` 或 `documents` / `papers` / `items` 中的文档 ID；
   - 每篇文档的复核状态 `verificationStatus` / `reviewStatus` / `verified` / `reviewed` / `confirmed`（`verified/reviewed/confirmed/approved/已复核` 视为已复核；`pending` 等视为待复核），或汇总字段 `pendingReviewCount` / `unreviewedCount`；
   - 取消标记 `canceled` / `cancelled` / `cancelRequested` / `status: cancelled`。
   若该接口暂不可用（如未实现而返回 404），工作流不阻断执行，而是标注 `CONTEXT_UNAVAILABLE` 与 `REVIEW_STATUS_UNVERIFIED` 警告，并继续调用 execute，由 Python 在执行时按 `projectId` 重新校验项目隔离与文档范围。
2. 执行对比：`POST {{ backendUrl }}/api/comparison/{comparisonId}/execute`，请求体仅：
   ```json
   { "projectId": "<32位小写hex>", "documentIds": ["<32位小写hex>", "..."] }
   ```
   由 Python 后端完成指标标准化、可比性判断（`comparable` / `partially_comparable` / `not_comparable` / `insufficient_information`）、四类对比矩阵生成、三层研究空白分析并落库；未满足满量程条件的 `%FS` / `%Reading` 与 `Pa` / `kPa` 不做直接换算或排名。响应可包含非敏感计数与警告码：
   ```json
   {
     "ok": true,
     "status": "completed",
     "comparabilityCounts": {
       "comparable": 1,
       "partially_comparable": 1,
       "not_comparable": 0,
       "insufficient_information": 0
     },
     "matrices": { "metric": [], "method": [], "outcome": [], "design": [] },
     "gapAnalysis": { "evidence": [], "method": [], "outcome": [] },
     "warnings": ["UNIT_NOT_CONVERTIBLE", "FS_RANGE_MISSING"],
     "warningsCount": 2
   }
   ```
   也兼容直接返回 `matrixCount`、`gapCount`、`comparableCount` 等扁平计数，或 `documents` 中每篇的 `comparability` 字段。工作流只白名单抽取计数与固定警告码，丢弃矩阵正文、论文标题、引文与任何未知字段。

#### 响应

- 鉴权/参数失败（`401` / `400`）：与 `05` 相同的精简错误结构（`accepted` / `errorCode` / `reason`）。
- 不可执行（任务取消返回 `200`，无有效文档返回 `400`）或执行失败（`502`）/成功（`200`）均返回紧凑摘要，字段固定为：
  ```json
  {
    "comparisonId": "<32位小写hex>",
    "projectId": "<32位小写hex>",
    "status": "completed",
    "errorCode": "",
    "documentCount": 2,
    "comparableCount": 1,
    "partiallyComparableCount": 1,
    "notComparableCount": 0,
    "insufficientInformationCount": 0,
    "pendingReviewCount": 0,
    "matrixCount": 4,
    "gapCount": 3,
    "warningsCount": 2,
    "warningCodes": ["UNIT_NOT_CONVERTIBLE", "FS_RANGE_MISSING"]
  }
  ```
  `status` 取值：`completed` / `partial` / `failed` / `cancelled`；`errorCode` 仅使用固定白名单正则 `/^[A-Z0-9_]{1,64}$/` 规范化后的错误码（如 `COMPARISON_NOT_READY`、`COMPARISON_EXECUTE_FAILED` 或后端返回的固定码），不回显原始异常文本。`warningCodes` 最多 12 个去重固定码，可能包含 `NON_COMPARABLE_PRESENT`、`PARTIALLY_COMPARABLE_PRESENT`、`INSUFFICIENT_INFORMATION_PRESENT`、`PENDING_MANUAL_REVIEW`、`CONTEXT_UNAVAILABLE`、`REVIEW_STATUS_UNVERIFIED`、`DOCUMENT_SCOPE_MISMATCH`、`COMPARISON_CANCELLED`、`COMPARISON_NOT_READY` 及后端返回的短代码。

---

## 5. 节点清单与画布布局

### 5.1 `05-paper-extraction.json`（共 20 个节点：3 说明 + 17 功能）

画布主链路从左到右：`Webhook 触发 → 鉴权与参数校验 → 是否通过鉴权与校验 → (失败) 返回鉴权或参数错误`；通过后 `→ 读取提取任务 → 解析任务状态与待提取论文 → 是否已取消 → (已取消) 汇总提取任务结果`；未取消 `→ 是否有待处理论文 → (为空) 汇总提取任务结果`；有待处理 `→ 拆分待提取论文ID → 逐篇提取论文循环 → (loop) 调用单篇提取接口 → 整理单篇提取结果 → 是否单篇提取成功 → (成功) 记录单篇成功 / (失败) 记录单篇失败 → 回环逐篇提取论文循环`；循环 `(done) → 汇总提取任务结果 → 返回提取摘要响应`。循环处理节点放在主行下方，汇总与返回节点放在主行右上方，便于截图展示。

| 顺序 | 节点（全中文） | 类型（版本） | 关键配置与作用 |
| --- | --- | --- | --- |
| 0 | `说明：鉴权、隐私红线与提取阶段` / `说明：任务读取与空列表分支` / `说明：逐篇循环、失败隔离与汇总` | `stickyNote` (v1) | 画布上方 3 张中文说明便签，不参与执行 |
| 1 | `Webhook 触发` | `webhook` (v2) | `POST /webhook/researchflow-extraction`，`responseMode: "responseNode"`，固定 `webhookId` |
| 2 | `鉴权与参数校验` | `code` (v2) | 恒定时间校验 `x-researchflow-token`；解析 `$env.RESEARCHFLOW_BACKEND_URL` 缺省回退回环 `8765`；校验 jobId/projectId/可选 documentIds/回环 workbenchUrl；白名单输出 |
| 3 | `是否通过鉴权与校验` | `if` (v2.2) | `allowed === true` 进入任务读取；False 进入错误响应 |
| 4 | `返回鉴权或参数错误` | `respondToWebhook` (v1.5) | 按 `statusCode` 返回 401/400 JSON（仅 `accepted`/`errorCode`/`reason`） |
| 5 | `读取提取任务` | `httpRequest` (v4.2) | `GET {{ backendUrl }}/api/extraction/jobs/{jobId}?projectId={projectId}`；`retryOnFail: false`、`onError: continueRegularOutput`、30s 超时 |
| 6 | `解析任务状态与待提取论文` | `code` (v2) | 只抽取任务状态、取消标记、待处理论文 ID、已处理/警告计数；识别 `cancelled`/`canceled`/`cancelRequested`；剥离全文与未知字段 |
| 7 | `是否已取消` | `if` (v2.2) | `canceled === true` 直达汇总返回 `status: cancelled` |
| 8 | `是否有待处理论文` | `if` (v2.2) | `hasPending === true` 进入拆分循环；False（空列表/无需处理）跳过循环直达汇总 |
| 9 | `拆分待提取论文ID` | `code` (v2) | 拆成逐篇 item，严格只含 `jobId`/`projectId`/`documentId` |
| 10 | `逐篇提取论文循环` | `splitInBatches` (v3) | `batchSize: 1`；done → 汇总，loop → 调用单篇提取接口 |
| 11 | `调用单篇提取接口` | `httpRequest` (v4.2) | `POST {{ backendUrl }}/api/extraction/jobs/{jobId}/documents/{docId}/process`，请求体仅 `{ projectId }`；`retryOnFail: false`、`onError: continueRegularOutput`、120s 超时；notes 标注章节识别/证据检索/结构化提取/Schema 校验/引文核验/数值单位校验/人工复核门禁 |
| 12 | `整理单篇提取结果` | `code` (v2) | 归一化单篇成功/失败、规范化 `errorCode`、`warningsCount`、`verificationStatus`（默认 `pending`）与 `retryable`；剥离错误原文与正文 |
| 13 | `是否单篇提取成功` | `if` (v2.2) | 成功进入记录成功；失败进入记录失败，两条分支均回环循环继续下一篇 |
| 14 | `记录单篇成功` | `code` (v2) | 只输出 `documentId/outcome=processed/errorCode/warningsCount/verificationStatus`；回环循环 |
| 15 | `记录单篇失败` | `code` (v2) | 只保留 `documentId/outcome=failed/规范化 errorCode/retryable/warningsCount`；回环循环，不建立重试回环 |
| 16 | `汇总提取任务结果` | `code` (v2) | 汇总 done 分支或取消/空列表分支；生成 `httpStatus` 与白名单五字段 `response` |
| 17 | `返回提取摘要响应` | `respondToWebhook` (v1.5) | 按 `$json.httpStatus` 返回 `$json.response` |

### 5.2 `06-paper-comparison.json`（共 15 个节点：3 说明 + 12 功能）

画布主链路：`Webhook 触发 → 鉴权与参数校验 → 是否通过鉴权与校验 → (失败) 返回鉴权或参数错误`；通过后 `→ 读取对比上下文 → 解析待比较论文与复核状态 → 是否可执行对比 → (是) 调用对比执行接口 → 解析对比执行结果 → 汇总对比精简响应 → 返回对比精简响应`；`(否) 处理对比异常与失败回写 → 汇总对比精简响应`。

| 顺序 | 节点（全中文） | 类型（版本） | 关键配置与作用 |
| --- | --- | --- | --- |
| 0 | `说明：鉴权、ID 最小化与复核门禁` / `说明：读取上下文与不可比策略` / `说明：执行对比、异常回写与精简返回` | `stickyNote` (v1) | 画布上方 3 张中文说明便签，不参与执行 |
| 1 | `Webhook 触发` | `webhook` (v2) | `POST /webhook/researchflow-comparison`，`responseMode: "responseNode"`，固定 `webhookId` |
| 2 | `鉴权与参数校验` | `code` (v2) | 恒定时间鉴权；解析 `$env.RESEARCHFLOW_BACKEND_URL` 回退 `8765`；校验 `comparisonId`/`projectId`/必填去重 `documentIds`/回环 `workbenchUrl` |
| 3 | `是否通过鉴权与校验` | `if` (v2.2) | `allowed === true` 进入上下文读取；False 进入错误响应 |
| 4 | `返回鉴权或参数错误` | `respondToWebhook` (v1.5) | 按 `statusCode` 返回 401/400 JSON |
| 5 | `读取对比上下文` | `httpRequest` (v4.2) | `GET {{ backendUrl }}/api/comparison/{comparisonId}?projectId={projectId}`；`retryOnFail: false`、`onError: continueRegularOutput`、30s 超时；上下文不可用不阻断执行 |
| 6 | `解析待比较论文与复核状态` | `code` (v2) | 抽取文档 ID、已复核/待复核计数、取消标记与固定警告码；剥离标题/正文/引文；复核状态缺失或上下文不可用输出警告 |
| 7 | `是否可执行对比` | `if` (v2.2) | `readyToExecute === true` 进入执行接口；False（取消/无有效论文）进入异常与失败回写 |
| 8 | `调用对比执行接口` | `httpRequest` (v4.2) | `POST {{ backendUrl }}/api/comparison/{comparisonId}/execute`，请求体仅 `{ projectId, documentIds }`；`retryOnFail: false`、`onError: continueRegularOutput`、180s 超时；notes 标注指标标准化/可比性判断/四类对比矩阵/三层研究空白分析 |
| 9 | `解析对比执行结果` | `code` (v2) | 抽取四态计数、矩阵数、空白数、固定错误码与警告码；不可比/部分可比/信息不足/待复核生成固定警告；失败返回 502；剥离矩阵与原文 |
| 10 | `处理对比异常与失败回写` | `code` (v2) | 取消返回 `status: cancelled`（200）；否则回写 `COMPARISON_NOT_READY`（400）；只输出固定码与计数 |
| 11 | `汇总对比精简响应` | `code` (v2) | 最终白名单：仅输出固定 14 个非敏感字段，过滤非法状态/错误码/警告码与未知字段 |
| 12 | `返回对比精简响应` | `respondToWebhook` (v1.5) | 按 `$json.httpStatus` 返回 `$json.response` |

---

## 6. 隐私红线与 n8n 2.50.18 适配细节

1. **令牌只读环境变量**：所有 HTTP Request v4.2 节点请求头固定 `X-ResearchFlow-Token: ={{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}`；工作流 JSON 中不出现真实令牌、`sk-` 密钥、32 位真实 ID 或私人路径。
2. **ID-only 请求体**：`05` 的 process 请求体只有 `projectId`，循环 item 只有 `jobId/projectId/documentId`；`06` 的 execute 请求体只有 `projectId/documentIds`。不传 PDF、原文、提示词、模型密钥或提取字段。
3. **白名单输出**：每个响应/汇总节点都新建白名单对象；任务/执行响应中的原文、提取字段、矩阵正文、引文原句、未知字段（如 `textContent`、`apiKey`、`token`、`env`）均不会进入下一节点或最终响应。
4. **固定错误码**：所有 `errorCode` / `warningCode` 使用 `/^[A-Z0-9_]{1,64}$/` 或 `/^[A-Z][A-Z0-9_]{1,63}$/` 规范化，不回显服务器异常文本；自由文本警告被丢弃，仅保留短码。
5. **关闭自动重试**：所有 HTTP Request 节点 `retryOnFail: false`、`onError: "continueRegularOutput"`；单篇失败继续下一篇，对比执行失败走异常分支返回 502，不产生重复写入或无限循环。
6. **不直连存储/模型**：n8n 不访问 SQLite、不读取 PDF 文件、不拼提示词、不调用外部模型；所有读取、校验、提取、比对、落库均在 Python 工作台服务内按 `projectId` 隔离完成。

---

## 7. 失败恢复机制

### 7.1 提取工作流（局部失败恢复）

- 任务已取消：直接返回 `cancelled`，不调用任何单篇处理。
- 待处理为空：跳过循环，按任务状态返回 `completed` / `failed` / `cancelled`。
- 单篇失败隔离：`是否单篇提取成功` 分流，失败仅记录 `documentId` 与规范化 `errorCode`，继续回环下一篇；最终若部分成功返回 `partial`（`200`，`failedDocs > 0`），全部失败返回 `failed`（`502`）。
- 局部恢复：单篇失败不会锁死整个任务；重跑时读取任务中的待处理/失败文档 ID（或显式传入 `documentIds`）即可只补跑未完成文档，已成功/待复核文档由 Python 侧幂等保护。
- 读取任务失败：明确返回 `failed`（`502`，`processedDocs=0`），不伪装成功。

### 7.2 对比工作流（异常分支与失败回写）

- 上下文读取失败/上下文接口未实现：不直接失败，标注 `CONTEXT_UNAVAILABLE` 与 `REVIEW_STATUS_UNVERIFIED` 后由 execute 按项目隔离重新校验。
- 上下文显示取消：进入 `处理对比异常与失败回写`，返回 `status: cancelled`（`200`）与 `COMPARISON_CANCELLED` 警告。
- 无有效论文/不可执行：返回 `status: failed`、`errorCode: COMPARISON_NOT_READY`（`400`）。
- execute 网络/业务失败：返回 `status: failed`、`errorCode` 为规范化固定码（缺省 `COMPARISON_EXECUTE_FAILED`）、`httpStatus: 502`，并把上下文警告码一并回写；不伪造矩阵或空白结果。
- 不可比/部分可比/信息不足：不影响执行落库，但响应 `warningCodes` 增加 `NON_COMPARABLE_PRESENT` / `PARTIALLY_COMPARABLE_PRESENT` / `INSUFFICIENT_INFORMATION_PRESENT`，`warningsCount` 同步计数。
- 待复核记录：输出 `PENDING_MANUAL_REVIEW` 警告与 `pendingReviewCount`，绝不自动把记录标为已复核。

---

## 8. 纯 Python 回退路径与路径区分

当 n8n 未启动、未发布、Webhook 404、令牌不一致或执行环境不允许中间件时，工作台可走纯 Python 本地路径，直接调用后端服务完成同样的提取/对比业务：

| 维度 | 纯 Python 本地路径 | n8n 编排路径（05 / 06） |
| --- | --- | --- |
| 触发方式 | 工作台直接调用浏览器 API（同步/后台任务） | 工作台调用本机 Webhook，n8n 再回调内部端点 |
| 鉴权 | 本机 `Host`/`Origin` 校验 + 浏览器 API 约定 | `X-ResearchFlow-Token` 恒定时间校验 |
| 算法与落库 | Python 服务直接执行章节识别/证据检索/结构化提取/Schema/引文/数值单位校验；对比执行标准化/可比性/四类矩阵/三层空白 | 与 Python 路径调用同一组处理函数与存储，结果口径一致 |
| 延迟与依赖 | 更低延迟，无 n8n 进程跳转；仅依赖本机后端 | 多一次 Webhook 与若干内部 HTTP 往返；依赖 n8n 已启动且工作流已发布 |
| 观测 | 后端日志与数据库任务记录 | n8n 执行历史 + 后端任务记录；节点级耗时可见 |
| 适用场景 | n8n 不可用、需要最低延迟、需要回退保证可用性 | 需要独立编排、可视化审计、阶段拆分与统一自动化入口 |

**回退建议**：

1. 工作台调用 n8n Webhook 超时/连接失败/404 时，明确提示“n8n 不可达，已回退本地 Python 路径”，不得伪装为 n8n 成功；任务记录中标记实际执行路径（如 `n8n` / `python_local`）。
2. 回退路径直接复用 Python 后端同一套提取与对比服务函数，避免两套算法口径漂移。
3. 恢复 n8n 后，按第 3 节重新发布并重启路由，即可切回编排路径；无需改动工作流数据，因所有业务状态均按 `projectId` 落在 Python 后端存储中。

---

## 9. 自动化校验与真实导入验证

```bash
# 运行 P3 工作流结构、安全、Node 离线逻辑与真实 n8n 导入测试
.venv-p2/bin/python -m unittest tests/test_p3_workflows.py -v
```

测试覆盖：

- 两个工作流 JSON 合法、固定 id `rfP3ExtractWf005` / `rfP3CompareWf006`、全工作流 ID 唯一、`active: false`、`pinData: {}`、`executionOrder: v1`；
- Webhook 路径/方法/`responseNode` 模式正确、节点 id 唯一且为合法 UUID、所有功能节点为中文命名且带 notes、3 张说明便签互不重叠、功能节点画布无重叠且主链路从左到右；
- 无硬编码 `sk-` 密钥、真实令牌、32 位真实 hex ID、私人路径或 `sqlite`；所有 URL 仅为本机回环；所有 HTTP Request v4.2 节点 `retryOnFail: false`、`onError: "continueRegularOutput"`、`sendHeaders: true` 且请求头令牌只读取 `$env.RESEARCHFLOW_WEBHOOK_TOKEN`；
- `05` 循环 item 严格只含 `jobId/projectId/documentId`、process 请求体只含 `projectId`、响应严格五字段；notes 覆盖章节识别/证据检索/结构化提取/Schema 校验/引文核验/数值单位校验/人工复核门禁；
- `06` 请求校验 `comparisonId/projectId/documentIds`、execute 请求体仅 `projectId/documentIds`、异常分支与不可比警告、响应固定白名单字段；
- 在 Node.js 中离线执行真实 `jsCode`：鉴权（401 原因码/恒定时间比对/env 阻断）、SSRF 白名单、ID 校验与去重、任务/上下文解析、单篇成功失败分类、局部失败汇总、对比执行成功/失败/取消/不可比警告，以及任何敏感原文/密钥/自由文本不泄漏；
- 真实 `n8n 2.50.18` 隔离临时目录导入两个工作流并确认固定 id 已注册（本地缺少 `.n8n-runtime` 时跳过）；
- 校验既有 `workflows/01~04` 五个工作流文件 SHA-256 未发生变化。

---

## 10. 常见排查

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `401` 且 `reason: "env_access_blocked"` | 启动 n8n 未设置 `N8N_BLOCK_ENV_ACCESS_IN_NODE=false` | 按第 2 节重新启动 n8n |
| `401` 且 `reason: "missing_server_token"` | `RESEARCHFLOW_WEBHOOK_TOKEN` 未注入 n8n 或为空 | 对齐 `.n8n-data/.webhook-token` 与启动环境变量 |
| `401` 且 `reason: "invalid_token"` | 工作台与 n8n 令牌不一致 | 统一读取同一份 `0600` 令牌文件并重启 n8n |
| `400` 且 `reason: "invalid_workbench_url"` | 传入公网域名、https、路径、查询串、认证信息或非回环地址 | 仅传 `http://127.0.0.1:<port>` / `http://localhost:<port>`，或省略由环境变量/默认值提供 |
| `400` 且 `reason: "invalid_document_ids"` | `documentIds` 为空、非数组、含非法 hex 或超上限 | 校验 ID 为 32 位小写 hex 并去重，或在提取请求中省略让任务接口提供 |
| `400` 且 `reason: "invalid_comparison_id"` / `"invalid_job_id"` | ID 缺失或不是 32 位小写 hex | 由调用方传入合法 ID，勿在 n8n 中硬编码真实 ID |
| `502` 且 `status: "failed"`（05） | 读取提取任务失败或本次全部单篇失败 | 查看工作台后端日志与任务状态；确认 `RESEARCHFLOW_BACKEND_URL`/端口与项目隔离正确 |
| `502` 且 `errorCode: "COMPARISON_EXECUTE_FAILED"`（06） | 对比执行接口不可达或返回业务失败 | 查看后端日志与 `comparison_runs` 状态；修正后重新调用 Webhook，不依赖 n8n 自动重试 |
| 响应警告码含 `NON_COMPARABLE_PRESENT` | 后端判定存在不可比论文（如 `%FS` vs `kPa` 不满足满量程条件） | 属预期可比性保护，不直接换算或排名；在工作台查看可比性说明与原文位置 |
| Webhook 返回 404 | 工作流尚未导入/发布，或发布后未重启路由 | 按第 3 节执行 `import:workflow` 与 `publish:workflow --id=...`，重启 n8n 或 UI 激活 |
| 对比上下文接口 404 但 execute 正常 | 后端尚未实现 GET 上下文接口 | 工作流已自动降级并标注 `CONTEXT_UNAVAILABLE` / `REVIEW_STATUS_UNVERIFIED`，补齐接口后警告自动消失 |
| 工作流解析报 `$env` 为空 | 未以 `N8N_BLOCK_ENV_ACCESS_IN_NODE=false` 启动，或环境变量未传入 n8n 进程 | 核对启动命令与环境变量注入，重启 n8n |
