# ResearchFlow P4 全文自动同步编排工作流（n8n 2.50.18）配置说明

本文件说明 `workflows/07-fulltext-sync.json`（固定工作流 ID：`rfP4FulltextWf007`，Webhook Path：`researchflow-fulltext-sync`）的导入发布、环境变量、接口契约、ID-only 隐私策略、本地 Python 回退路径、定时同步的停用/重启行为与排查方法。

> **安全与隐私边界（先读）**
> - 仅监听本机回环 `127.0.0.1:5678`；工作流默认 `active: false`，必须显式导入、发布/激活后才会注册 Webhook 路由。
> - 入口鉴权沿用 `01b-screening-webhook.json` / `03-index.json` / `04-rag-query.json` / `05-paper-extraction.json`：请求头 `X-ResearchFlow-Token`（大小写不敏感）与 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 做纯 JS 恒定时间逐字符 XOR 比对；**工作流 JSON 不硬编码任何令牌、API Key、真实项目/任务/条目 ID 或本机绝对路径**。
> - **ID-only 载荷**：n8n 全链路只传 `jobId`、`projectId`、`itemId`、状态与计数。PDF 二进制、PDF 全文、本地文件路径、DOI/题录、Zotero 写入密钥、API Key 或任何凭据**绝不进入 n8n 请求体、节点输出或执行日志**。
> - **Python 负责敏感操作**：本地 PDF 复用、安全开放全文下载、文档入库关联、索引触发与可选 Zotero 写回全部由本机 Python 后端执行；n8n 只做鉴权、任务摘要读取、逐项循环、分流与汇总。
> - **n8n 2.50.18 重试坑**：所有 HTTP Request v4.2 节点固定 `retryOnFail: false`、`onError: "continueRegularOutput"`、`sendHeaders: true`，令牌只读 `$env.RESEARCHFLOW_WEBHOOK_TOKEN`，规避 HTTP 200 含 `error` 字段时触发重复请求的副作用；工作流不建立任何重试回环。

---

## 1. 工作流定位与画布结构

| 项目 | 说明 |
| --- | --- |
| 文件 | `workflows/07-fulltext-sync.json` |
| 固定 ID | `rfP4FulltextWf007`（全 `workflows/*.json` 唯一） |
| Webhook | `POST /webhook/researchflow-fulltext-sync`，`responseMode: "responseNode"` |
| 默认状态 | `active: false`，`pinData: {}`，`settings.executionOrder: "v1"` |
| 功能节点 | 22 个（全部中文节点名 + 中文 `notes`） |
| 说明便签 | 4 张中文 Sticky Note，分别覆盖鉴权/ID-only、任务读取/取消/空分支、逐项循环/失败隔离/人工分流、收尾汇总/索引/精简响应 |
| 外部接口 | `GET /api/fulltext/jobs/{jobId}?projectId=...`、`POST /api/fulltext/jobs/{jobId}/items/{itemId}/process`、`POST /api/fulltext/jobs/{jobId}/finalize` |
| 最终响应 | 严格九字段：`jobId`、`projectId`、`status`、`processedItems`、`succeededItems`、`failedItems`、`manualRequiredItems`、`indexStatus`、`warningsCount` |

### 1.1 画布分层与执行链路

画布从左到右分为四层，节点互不重叠，便签不连线：

1. **入口与鉴权层（左上）**：`Webhook 触发` → `鉴权与参数校验` → `是否通过鉴权与校验`；失败分支向下进入 `返回鉴权或参数错误`（401/400）。
2. **任务读取与分支层（中上）**：`读取全文同步任务` → `解析任务状态与待处理项` → `是否已取消或读取失败` → `是否有待处理项`。
   - 已取消或读取失败：直接跳到 `汇总全文同步结果`，不进入循环、不调用 finalize。
   - 空待处理列表：跳过循环，直达 `汇总循环计数并准备收尾` 后调用 finalize。
3. **逐项循环与分流层（中部偏下）**：`拆分待处理项ID` → `逐项同步循环`（`SplitInBatches v3`，`batchSize: 1`）：
   - loop 分支：`调用单条全文同步接口` → `整理单条同步结果` → `是否单条同步成功`
     - 成功 → `记录单条成功` → 回环
     - 非成功 → `是否需人工处理`
       - 需人工 → `记录单条需人工` → 回环
       - 失败 → `记录单条失败` → 回环
   - done 分支：`汇总循环计数并准备收尾`。
4. **收尾、索引与响应层（底部）**：`汇总循环计数并准备收尾` → `调用任务收尾汇总接口` → `解析收尾结果` → `汇总全文同步结果` → `返回精简响应`。

> `拆分待处理项ID` 输出的每个 item **严格只含** `jobId`、`projectId`、`itemId` 三个字段；`SplitInBatches` 只在这些字段上循环。单条处理接口的 `backendUrl` 从入口鉴权节点读取，不随循环 item 传递。

### 1.2 节点清单

| 节点名 | 类型 / 版本 | 作用 |
| --- | --- | --- |
| `Webhook 触发` | webhook 2 | 接收 `POST /webhook/researchflow-fulltext-sync` |
| `鉴权与参数校验` | code 2 | 恒定时间令牌校验 + ID-only 参数白名单 + 回环后端地址 |
| `是否通过鉴权与校验` | if 2.2 | 失败直接返回 401/400 |
| `返回鉴权或参数错误` | respondToWebhook 1.5 | 返回 `{accepted:false,errorCode,reason}` |
| `读取全文同步任务` | httpRequest 4.2 | GET 任务摘要与待处理条目 |
| `解析任务状态与待处理项` | code 2 | 解析取消/读取失败/待处理 itemId/既有计数与 indexStatus |
| `是否已取消或读取失败` | if 2.2 | 取消或读取失败直接跳转汇总 |
| `是否有待处理项` | if 2.2 | 空列表跳过 `SplitInBatches` 直接 finalize |
| `拆分待处理项ID` | code 2 | 拆成仅含三个 ID 字段的逐项 item |
| `逐项同步循环` | splitInBatches 3 | `batchSize: 1` 逐项循环 |
| `调用单条全文同步接口` | httpRequest 4.2 | POST 单条处理，体仅 `{projectId}` |
| `整理单条同步结果` | code 2 | 分类成功/需人工/失败，剥离错误原文与敏感字段 |
| `是否单条同步成功` | if 2.2 | 成功进入记录成功，否则继续判断需人工 |
| `记录单条成功` | code 2 | 输出白名单成功行并回环 |
| `是否需人工处理` | if 2.2 | 区分 manual_required 与失败 |
| `记录单条需人工` | code 2 | 输出白名单待人工行并回环 |
| `记录单条失败` | code 2 | 输出规范化 errorCode 的失败行并回环 |
| `汇总循环计数并准备收尾` | code 2 | 汇总本轮计数 + 既有计数兜底，生成单个 finalize 请求项 |
| `调用任务收尾汇总接口` | httpRequest 4.2 | POST finalize，体仅 `{projectId}` |
| `解析收尾结果` | code 2 | 采用后端权威计数/状态/indexStatus，失败时兜底并标 502 |
| `汇总全文同步结果` | code 2 | 组装严格九字段精简响应与 httpStatus |
| `返回精简响应` | respondToWebhook 1.5 | 按 200/502 返回九字段 JSON |

---

## 2. 导入、发布与启动（隔离 n8n 2.50.18）

所有命令均在项目根目录执行，并显式指定隔离数据目录 `.n8n-data`，不要污染 `~/.n8n`：

```bash
# 1) 导入工作流（JSON 内固定 id=rfP4FulltextWf007，默认 active: false）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n import:workflow \
  --input="$PWD/workflows/07-fulltext-sync.json"

# 2) 确认固定 id 已导入
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n list:workflow --onlyId

# 3) 发布当前版本（n8n 2.50.18 使用 publish:workflow；update:workflow 已弃用，--all 不受支持）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n publish:workflow --id=rfP4FulltextWf007

# 4) 发布后重启 n8n 进程，使 /webhook/researchflow-fulltext-sync 路由重新注册
```

也可以打开 `http://127.0.0.1:5678`，通过 **Workflows → Add workflow → `...` → Import from File** 导入 `07-fulltext-sync.json`，检查画布中文节点与便签排布后手动发布/激活。未导入、未发布或未重启时，Webhook 会返回 404，Python 后端应明确报告 `N8N_UNREACHABLE` / 回调失败，不得伪装为执行成功。

### 2.1 与统一启动器（`start_researchflow.py`）配合

在项目根目录运行 `.venv-p2/bin/python start_researchflow.py --open`。启动器会读取或创建 Webhook 令牌，导入并发布包括 `07-fulltext-sync.json` 在内的工作流，然后启动 n8n 和工作台。若已有独立运行的实例占用端口，先运行 `.venv-p2/bin/python start_researchflow.py --check-only` 检查服务状态。

### 2.2 隔离启动示例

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

---

## 3. 环境变量

| 环境变量 | 建议值 | 作用与说明 |
| --- | --- | --- |
| `N8N_USER_FOLDER` | `"$PWD/.n8n-data"` | 隔离 n8n 用户数据目录，包含权限 `600` 的 `.webhook-token` |
| `N8N_HOST` | `"127.0.0.1"` | 仅本机访问 |
| `N8N_LISTEN_ADDRESS` | `"127.0.0.1"` | 仅监听回环地址 |
| `N8N_PORT` | `"5678"` | Webhook 默认端口；更换后需同步后端配置 |
| `N8N_BLOCK_ENV_ACCESS_IN_NODE` | **必须 `"false"`** | n8n 2.50.18 默认禁止节点读 `$env`；不设为 `false` 会导致鉴权节点 `env_access_blocked`、HTTP 请求头令牌表达式失败 |
| `RESEARCHFLOW_WEBHOOK_TOKEN` | 32+ 字节随机令牌 | Python 后端、启动器与 n8n 使用同一值；由启动器写入 `.n8n-data/.webhook-token`（`0600`），绝不写进工作流 JSON 或文档 |
| `RESEARCHFLOW_BACKEND_URL` | `"http://127.0.0.1:8765"`（可选） | 工作流优先读取；只接受 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`（端口 `1..65535`）；缺省或非法时回退 `http://127.0.0.1:8765` |
| `N8N_DIAGNOSTICS_ENABLED` | `"false"` | 关闭诊断上报 |
| `N8N_PERSONALIZATION_ENABLED` | `"false"` | 关闭个性化提示 |

> `RESEARCHFLOW_WEBHOOK_TOKEN` 缺失或为空白时，入口节点返回 `401`（`reason: "missing_server_token"`）。若 Python 后端端口不是 `8765`，请把实际回环地址写入 n8n 进程的 `RESEARCHFLOW_BACKEND_URL`；**工作流不接受请求体传入的任意后端地址**。

---

## 4. 接口契约

### 4.1 请求

```http
POST /webhook/researchflow-fulltext-sync
X-ResearchFlow-Token: <RESEARCHFLOW_WEBHOOK_TOKEN>
Content-Type: application/json

{
  "jobId": "<32位小写hex>",
  "projectId": "<32位小写hex>",
  "triggerType": "manual"
}
```

校验规则（任一不通过即在入口拒绝，绝不调用任何 Python 接口）：

| 字段 | 必填 | 规则 | 失败响应 |
| --- | --- | --- | --- |
| 请求头令牌 | 是 | 与 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 大小写不敏感恒定时间比对 | `401`，`reason`: `env_access_blocked` / `missing_server_token` / `missing_request_token` / `invalid_token` |
| 请求体 | 是 | JSON 对象（数组/标量拒绝） | `400`，`reason`: `invalid_request_body` |
| 字段白名单 | 是 | **只允许** `jobId`、`projectId`、`triggerType`；任何路径、全文、DOI/题录、Zotero 密钥或未知字段一律拒收 | `400`，`reason`: `forbidden_request_fields` |
| `jobId` | 是 | `/^[a-f0-9]{32}$/` | `400`，`reason`: `invalid_job_id` |
| `projectId` | 是 | `/^[a-f0-9]{32}$/` | `400`，`reason`: `invalid_project_id` |
| `triggerType` | 否 | 仅 `manual` 或 `schedule`，缺省 `manual` | `400`，`reason`: `invalid_trigger_type` |

鉴权失败响应体仅含 `accepted`、`errorCode`、`reason`：

```json
{ "accepted": false, "errorCode": "UNAUTHORIZED", "reason": "invalid_token" }
```

参数失败响应：

```json
{ "accepted": false, "errorCode": "INVALID_REQUEST", "reason": "forbidden_request_fields" }
```

### 4.2 响应

成功、部分成功、取消路径返回 HTTP `200`；任务读取失败、finalize 失败或全部条目失败时返回 HTTP `502`。响应体**严格只含九个字段**：

```json
{
  "jobId": "<32位小写hex>",
  "projectId": "<32位小写hex>",
  "status": "completed",
  "processedItems": 5,
  "succeededItems": 3,
  "failedItems": 1,
  "manualRequiredItems": 1,
  "indexStatus": "queued",
  "warningsCount": 2
}
```

`status` 取值：`completed`（全部成功或无待处理项）、`partial`（存在失败和/或需人工项但仍成功处理了部分）、`failed`（读取任务失败、finalize 失败或本轮全部条目失败）、`cancelled`（任务已取消，直接跳过循环与 finalize）。后端返回的 `status` 会做小写规范化（`canceled`→`cancelled`、`success`/`succeeded`/`done`→`completed`、`error`→`failed`）；缺失时由计数派生。

`indexStatus` 取后端 finalize 返回的规范化状态（如 `not_requested`、`skipped`、`queued`、`running`、`completed`、`failed`），缺失或非法时回退读取任务时的既有值，仍缺失则输出 `unknown`。`processedItems`、`succeededItems`、`failedItems`、`manualRequiredItems`、`warningsCount` 均来自后端权威统计；finalize 失败时使用「读取任务时既有计数 + 本轮循环记录」兜底。

### 4.3 Python 后端接口契约（由 P4 后端实现）

1. **读取任务摘要**：`GET {{ backendUrl }}/api/fulltext/jobs/{jobId}?projectId={projectId}`（带 `X-ResearchFlow-Token`）。
   - 取消标志：`canceled` / `cancelled` / `cancelRequested` 为 `true`，或 `status` 为 `cancelled`。
   - 待处理列表：`pendingItemIds` / `pendingItems` / `queuedItemIds` / `pendingItemList`；或扫描 `items` / `itemStatuses` / `fulltextItems` / `results`。条目 ID 仅接受 32 位小写 hex（`itemId` 或 `id`）。
   - 待处理状态：`pending`、`queued`、`created`、`waiting`、`not_started`、`todo`、`retry`、`retry_pending`（以及无状态且未标记已完成的条目）。
   - **非待处理（终态）**：`succeeded`、`success`、`completed`、`done`、`processed`、`reused`、`downloaded`、`linked`、`indexed`、`skipped`、`manual_required`、`manual`、`needs_manual`、`requires_manual`、`pending_manual`、`failed`、`error`、`cancelled`、`rejected`、`invalid` 等（以及带 `processed:true` / `completed:true` / `succeeded:true` / `manualRequired:true` / `failed:true` 的条目）。**终态条目不会再被重复处理**。
   - 既有计数：`processedItems` / `succeededItems` / `failedItems` / `manualRequiredItems` / `warningsCount`（也兼容 `items` 等名称的常见变体），`warnings` 数组按长度计数上限 999。
2. **单条处理**：`POST {{ backendUrl }}/api/fulltext/jobs/{jobId}/items/{itemId}/process`，请求体仅 `{ "projectId": "<32位小写hex>" }`。
   - 后端负责：校验条目归属与项目归属 → 优先复用本机已有 PDF → 必要时按公开 HTTPS 来源查找/下载开放全文 → 校验 PDF 头/身份/大小 → 复用现有文档存储入库并按内容哈希去重 → 关联台账行与报告 → 可选 Zotero 写回（仅在用户授权且开启时）→ 返回非敏感结果。
   - 响应可为：`{ "itemId": "...", "status": "succeeded", "warningsCount": 0 }`；`status` 为 `manual_required` / `manual` 等进入待人工；`failed` / HTTP 非 2xx / `error` / `errorCode` 进入失败。工作流只保留规范化错误码与计数，错误原文不会回传。
3. **收尾汇总**：`POST {{ backendUrl }}/api/fulltext/jobs/{jobId}/finalize`，请求体仅 `{ "projectId": "<32位小写hex>" }`。
   - 后端必须**幂等防重入**：同一任务重复 finalize 不重复计数、不重复入库、不重复建索引；
   - 仅当本任务确有新增或变化且可解析的文档时，按需触发**一次项目级增量索引**（不是每篇触发全库重建），返回 `indexStatus` 与最终九字段对应计数；
   - 空待处理列表也会调用一次 finalize 以确保任务终态与索引状态落库，重复回调仍幂等。

---

## 5. ID-only 隐私策略

| 环节 | n8n 能看到 / 传递的内容 | 明确禁止 |
| --- | --- | --- |
| Webhook 请求 | `jobId`、`projectId`、`triggerType` | 本地路径、PDF 全文、DOI/题录、Zotero 写密钥、API Key、任意未知字段 |
| 任务读取 | URL 仅拼接校验后的 ID 与回环 `backendUrl` | 请求体传目标地址或分页路径 |
| 循环 item | 严格三个字段：`jobId`、`projectId`、`itemId` | PDF 二进制/Base64、全文、路径、DOI、作者/题名、密钥 |
| 单条处理请求体 | `{"projectId": "..."}` | 任何文件、正文、题录或凭据字段 |
| finalize 请求体 | `{"projectId": "..."}` | 索引内容、切片、正文、密钥 |
| 最终响应 | 九字段 ID/状态/计数 | 错误原文、堆栈、文件路径、全文、DOI/题录、任何令牌 |

实现层面的双保险：

1. **入口严格白名单**：鉴权节点检查请求体键集合，任何非 `jobId`/`projectId`/`triggerType` 的键（包括 `path`、`filePath`、`localPath`、`fullText`、`content`、`pdf`、`pdfBase64`、`doi`、`metadata`、`zoteroKey`、`apiKey`、`writeToken`、`token`、`secret` 等）直接 `400` 拒收。
2. **节点输出白名单**：解析、拆分、分类、记录、收尾解析与汇总节点都从零构造新对象，只复制校验过的 ID、枚举状态、规范化错误码与非负整数计数；不展开原响应、不拼接错误文本。
3. **令牌只读环境变量**：HTTP 节点的 `X-ResearchFlow-Token` 统一为 `={{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}`，工作流 JSON 与响应体中不出现令牌，鉴权错误不回显请求令牌。
4. **后端二次校验**：Python 后端仍须独立校验 `X-ResearchFlow-Token`、`jobId`/`projectId`/`itemId` 归属与项目隔离，不信任 n8n 传来的任何 ID 组合；n8n 只能触发，不能越权指定文件或写入密钥。

---

## 6. 本地 Python 回退路径

n8n 只是可选的外部编排层，**Python 本地模式始终保留**，两条路径共享同一套任务表、项目隔离、文档存储与索引能力：

- **n8n 编排路径（`triggerType=manual|schedule`）**：由后端创建任务并调用 `POST http://127.0.0.1:5678/webhook/researchflow-fulltext-sync`，n8n 按本说明第 4 节依次读取任务、逐条调用 Python 接口、调用一次 finalize 并返回九字段摘要。后端可依据响应更新任务终态与最近运行记录。
- **本地 Python 回退路径**：当 n8n 未启动、工作流停用/未发布、Webhook 返回 404、连接超时或后端配置选择本地调度时，工作台「全文证据 → 批量获取全文」仍由 Python 后端本地批处理调度器执行同一批任务：按相同顺序调用同一套单条处理/入库关联/索引逻辑，复用相同的任务状态机、幂等 finalize 与项目级增量索引。该模式不依赖 n8n 路由、不经过网络回调，也不要求启动 5678 端口。
- **执行路径区分**：任务记录与界面反馈应明确标识本次执行路径（`n8n` 或 `python_local`）以及 n8n 不可用时的回退原因（如 `N8N_UNREACHABLE` / `WEBHOOK_404`）；回退到本地模式不应伪装为 n8n 执行成功，也不应因 n8n 离线阻塞用户的台账操作。
- **一致性要求**：两条路径必须共享同一份任务幂等键（`jobId`+`projectId`）；重复触发、n8n 与本地模式并发、或网络中断后重试都不得重复下载/重复关联/重复建索引。已在 n8n 循环中处理成功的条目，本地回退再次扫描时必须视为终态跳过。
- **回退验收**：关闭 n8n（或停用 `rfP4FulltextWf007`）后在工作台触发批量获取，任务仍能完成并产生九字段等价的计数与 `indexStatus`；重新启动 n8n 并发布工作流后，新任务可重新走 Webhook 路径。

---

## 7. 定时同步的停用、取消与重启行为

- **默认关闭**：项目级定时同步默认停用（`enabled: false`）。`07-fulltext-sync.json` **不自带** Cron/Timer 节点，定时触发由 Python 后端按项目配置调度后调用 Webhook（`triggerType=schedule`）。这样收藏夹选择、周期、操作范围（默认仅检查本地新增项；联网下载与 Zotero 写回分别显式启用）与授权判断都由后端掌控，不暴露给 n8n 执行日志。
- **停用**：用户在工作台关闭定时同步后，后端停止该项目的后续调度；已触发任务若尚未进入循环，可被标记取消并由本工作流「是否已取消或读取失败」分支直接返回 `cancelled`。也可以在 n8n 中取消发布/停用工作流，此时所有触发都会失败为 `N8N_UNREACHABLE`/404，后端应暂停该项目的 n8n 定时调度并记录失败，不自动重试回环。
- **取消**：后端将任务标记为 `cancelled`；本工作流在读取任务摘要时识别 `cancelled`/`cancelRequested` 后跳过循环与 finalize，直接返回 `status: "cancelled"` 与既有非敏感计数。若取消发生在逐项处理期间，已完成的条目保持结果，未开始条目由 Python 单条接口校验任务取消状态后快速跳过/失败，不阻塞其余调用返回；本工作流不会重试已失败或已取消条目。
- **失败重试**：工作流不对失败项自动重试（`retryOnFail: false` 且无回环）。用户在工作台显式选择「仅重试失败项」时，后端把对应条目状态重置为待处理并重新触发一次 `jobId`/`projectId` 相同的 Webhook；读取任务摘要会跳过已完成/待人工条目，只循环重新待处理的条目。重复回调（同一 `jobId`、全部条目已终态）时会跳过循环并调用一次幂等 finalize，不重复下载、不重复关联、不重复建索引。
- **重启行为**：本机服务（工作台或 n8n）关闭期间不会执行定时任务。重启后：
  - 定时同步默认保持停用；只有用户此前显式启用的项目才会在后端重新加载调度，且不会对停机期间错过的周期进行集中补跑，通常在下一次到期或用户手动触发时执行；
  - n8n 重启期间不可达的触发会被后端记录为当次失败（最近运行记录保留失败原因），不会无限重试；
  - 重启前未完成的 n8n 执行不会自动恢复，任务保持 `pending/running` 状态，可由后端本地回退路径继续处理，或由用户手动重试/取消；
  - 已写入的文档关联、已完成条目与索引结果持久化在 Python 后端项目存储中，重启后可继续检索，不会因 n8n 数据变化丢失。

---

## 8. 排查清单

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `401` `env_access_blocked` | n8n 禁止节点读 `$env` | 启动 n8n 时设置 `N8N_BLOCK_ENV_ACCESS_IN_NODE=false` 并重启 |
| `401` `missing_server_token` | n8n 进程未注入令牌 | 导出 `RESEARCHFLOW_WEBHOOK_TOKEN`（与 `.n8n-data/.webhook-token` 一致）后重启 n8n |
| `401` `missing_request_token` / `invalid_token` | 后端未带 `X-ResearchFlow-Token`，或两端口令不一致/有多余空白 | 比对后端与 n8n 进程环境变量；不要在工作流 JSON 中写死令牌 |
| `400` `forbidden_request_fields` | 请求体带了路径、全文、DOI/题录、密钥或未知字段 | 后端只发 `jobId`、`projectId`、可选 `triggerType`；敏感信息留在后端 |
| `400` `invalid_job_id` / `invalid_project_id` / `invalid_trigger_type` | ID 不是 32 位小写 hex 或 triggerType 非法 | 修正后端请求；禁止大写、空格或前缀 |
| Webhook `404` / 后端报 `N8N_UNREACHABLE` | 工作流未导入、未发布、未重启或端口不对 | `list:workflow --onlyId` 确认 `rfP4FulltextWf007`，`publish:workflow --id=rfP4FulltextWf007`，重启 n8n，确认端口 5678 |
| `502` 且 `status: "failed"`、所有计数为 0 | `GET /api/fulltext/jobs/...` 连接失败、超时、404 或返回 `error`/`ok:false` | 确认 Python 后端已启动、端口与 `RESEARCHFLOW_BACKEND_URL` 一致、任务/项目 ID 归属正确；查看后端日志（仅 ID） |
| `200` `status: "partial"` | 本轮存在失败或 `manual_required` 条目 | 正常隔离结果：查看工作台任务明细/待人工列表；失败项由用户显式重试，工作流不会自动重试 |
| `200` `status: "cancelled"` | 任务在触发前已被取消 | 符合预期，未调用循环与 finalize；重新发起新任务或重启该任务 |
| `502` 但返回了非零兜底计数 | finalize 调用失败（后端异常/超时/非 2xx） | 查看后端 `POST /api/fulltext/jobs/{jobId}/finalize` 日志；修复后在工作台重新收尾/重试，不要重复触发所有条目 |
| `indexStatus: "unknown"` / `"skipped"` / `"not_requested"` | 后端未启用自动增量索引、无新增可解析文档，或 finalize 失败导致缺省 | 检查工作台「获取后自动建索引」开关与解析状态；查看项目级增量索引任务记录；确认 finalize 是否成功 |
| 重复回调后待处理列表为空、计数未增加 | 正常幂等行为（已完成/待人工/失败条目不再进入循环） | 无需处理；如确需重跑失败项，使用工作台「仅重试失败项」 |
| 状态一直 `pending` / 无 pending 但循环未执行 | 任务摘要字段结构与约定不符，或条目 ID 非 32 位小写 hex | 核对第 4.3 节兼容字段；检查任务接口返回的条目 ID 与状态值 |
| `manualRequiredItems` 增加 | 登录/验证码/订阅限制、附件身份不确定或 Zotero 写回未授权 | 在工作台待人工获取列表查看原文入口/原因；手工补传后下一轮优先复用；Zotero 写回需用户显式开启并授权 |

---

## 9. 安全验证与测试

新增测试 `tests/test_p4_workflow.py` 覆盖：

- 工作流 JSON 合法性、固定 ID `rfP4FulltextWf007` 唯一、`active: false`、Webhook 路径 `researchflow-fulltext-sync`、画布不重叠与全中文节点/便签；
- 无硬编码密钥、真实令牌、本机绝对路径、全文/路径字段透传；所有 HTTP v4.2 节点 `retryOnFail: false`、`onError: "continueRegularOutput"`、`sendHeaders: true` 且仅读取 `$env.RESEARCHFLOW_WEBHOOK_TOKEN`；
- Node.js 离线执行全部 Code 节点真实 `jsCode`，覆盖 401/400、取消、空列表、混合成功/失败/待人工、重复回调幂等、finalize 失败兜底与九字段精简响应；
- `workflows/01`～`06` 的 SHA-256 未被修改；
- 在临时隔离 `N8N_USER_FOLDER` 下使用本机 n8n `2.50.18` 真实执行 `import:workflow` 并核对列表 ID。

运行命令：

```bash
.venv-p2/bin/python -m unittest tests/test_p4_workflow.py -v
```

## 10. 多实例与端口检查

- 并行运行多个 `n8n` 实例时，除 `--n8n-port` 外还需指定独立的 `--n8n-broker-port`（`N8N_RUNNERS_BROKER_PORT`，默认 `5679` 会与已有 `5678` 实例冲突）。
- `start_researchflow.py --check-only` 会自动探测工作台端口分类（空闲 / 健康 / 旧版 / 空响应 / 非 ResearchFlow）、`n8n` 健康状态、Task Broker 端口、`07-fulltext-sync.json` 合法性以及 Zotero 只读连通。
- 定时同步由 `WorkbenchServer` 唯一后台 daemon 调度线程执行，按计划保存的 `mode`（`local` 或 `n8n`）真实触发，停机期间不补跑。
