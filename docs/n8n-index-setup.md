# ResearchFlow P2 知识库索引工作流（n8n 2.50.18）配置说明

本文件说明 `workflows/03-index.json`（固定工作流 id：`rfP2IndexWf0003`）的导入、发布、隔离启动、服务间鉴权、逐篇索引编排、隐私红线，以及工作台「通过 n8n 建索引」的配合方式与执行路径区分。

> **安全与隐私边界**
> - 仅监听本机回环 `127.0.0.1:5678`，Webhook 路径固定为 `POST /webhook/researchflow-index`，默认 `active: false`。
> - 服务间鉴权沿用 `01b-screening-webhook.json`：请求头 `x-researchflow-token` 与 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 做纯 JS 恒定时间逐字符 XOR 比对；**工作流 JSON 不硬编码任何令牌、API Key、真实项目/任务 ID 或私人绝对路径**。
> - **严格隐私红线**：全链路只传递 ID 与非敏感计数（`jobId`、`projectId`、`documentIds`、`workbenchUrl`、`chunksIndexed`、`status`、`errorCode`）。**严禁 PDF 二进制、PDF 全文正文、页面文本、切片内容、向量数组、API Key 或任何凭据进入 n8n 执行日志**。
> - **SSRF 防护**：`workbenchUrl` 仅允许 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`（端口 `1..65535`），拒绝公网域名、`https`、`file://`、路径、查询串、认证信息 `@` 与 IPv6 地址。
> - 工作流不直连 SQLite，不调用项目写入/评审接口，也不调用付费 LLM。

---

## 1. 与手动初筛工作流（`01b-screening-webhook.json`）的异同

| 对比项 | `01b-screening-webhook.json`（初筛 Webhook） | `03-index.json`（知识库索引 Webhook） |
| --- | --- | --- |
| 固定工作流 id | Unset（由 n8n 导入生成） | `rfP2IndexWf0003`（JSON 内固定，便于重复定位） |
| Webhook 入口 | `POST /webhook/researchflow-screen` | `POST /webhook/researchflow-index` |
| 响应模式 | `responseMode: "onReceived"` | `responseMode: "responseNode"`（鉴权/参数失败 401/400，成功立即 202 后继续异步索引） |
| 鉴权方式 | `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 恒定时间 XOR 比对 | 同左，并在失败时返回 401 JSON |
| 参数校验 | `taskId`/`projectId` 32 位小写 hex + loopback `callbackBaseUrl` | `jobId`/`projectId` 32 位小写 hex + 非空 hex `documentIds` 数组（去重）+ loopback `workbenchUrl` |
| 循环对象 | 待初筛条目（`route=screen && status=queued`） | 待索引文档 ID（后端逐篇跳过已完成未变更文档） |
| 单篇接口 | `POST /api/tasks/{taskId}/items/{itemId}/process`（`{}`） | `POST /api/knowledge/jobs/{jobId}/items/{documentId}/process`（`{}`，携带环境变量令牌） |
| 终态汇总 | `GET /api/tasks/{taskId}` 回查一次 | 汇总节点统计 total/completed/skipped/failed/chunksIndexedTotal/failedDocs，可选 `GET /api/knowledge/jobs/{jobId}?projectId=...` 回查 |
| 默认状态 | `active: false` | `active: false`（导入后需显式发布/激活） |

---

## 2. 隔离安装、启动与环境变量

沿用项目既有隔离目录，不污染全局 n8n 与用户数据：

- `.n8n-runtime/`：局部安装的 n8n（本机已验证 `2.50.18`）
- `.n8n-data/`：通过 `N8N_USER_FOLDER` 指定的独立用户数据目录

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
| `N8N_PORT` | `"5678"` | 默认端口；如需更换需同步后端 Webhook 地址 |
| `N8N_LISTEN_ADDRESS` | `"127.0.0.1"` | 仅监听回环地址 |
| `N8N_BLOCK_ENV_ACCESS_IN_NODE` | **必须 `"false"`** | n8n 2.50.18 默认禁止节点读取 `$env`；不设为 `false` 会导致鉴权节点 `env_access_blocked`、HTTP 请求头令牌表达式失败 |
| `RESEARCHFLOW_WEBHOOK_TOKEN` | 32+ 字节随机令牌 | Python 后端与 n8n 必须使用同一值；推荐由 `start_researchflow.py` 生成并写入权限 `600` 的 `.n8n-data/.webhook-token` |
| `N8N_DIAGNOSTICS_ENABLED` | `"false"` | 关闭诊断上报 |
| `N8N_PERSONALIZATION_ENABLED` | `"false"` | 关闭个性化提示 |

启动命令：

```bash
TOKEN="$(cat "$PWD/.n8n-data/.webhook-token")"
N8N_USER_FOLDER="$PWD/.n8n-data" \
N8N_HOST="127.0.0.1" \
N8N_PORT="5678" \
N8N_LISTEN_ADDRESS="127.0.0.1" \
N8N_BLOCK_ENV_ACCESS_IN_NODE="false" \
RESEARCHFLOW_WEBHOOK_TOKEN="$TOKEN" \
N8N_DIAGNOSTICS_ENABLED="false" \
N8N_PERSONALIZATION_ENABLED="false" \
./.n8n-runtime/node_modules/.bin/n8n start
```

> 日常启动推荐统一使用 `python3 start_researchflow.py`，由启动器管理令牌生成、权限 `600` 与 Python/Workbench 双服务启动。请勿把 `RESEARCHFLOW_WEBHOOK_TOKEN` 写入前端代码、浏览器配置、工作流 JSON 或日志。

---

## 3. 导入与发布（n8n 2.50.18 CLI）

所有命令均在项目根目录执行，并显式指定隔离的 `N8N_USER_FOLDER`。

```bash
# 导入工作流（JSON 内固定 id: rfP2IndexWf0003；默认 active: false）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n import:workflow \
  --input="$PWD/workflows/03-index.json"

# 确认固定 id 已导入
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n list:workflow --onlyId

# 发布当前版本（n8n 2.50.18 使用 publish:workflow；update:workflow 已弃用）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n publish:workflow \
  --id=rfP2IndexWf0003
```

说明：

- `publish:workflow` 的 `--all` 在 2.50.18 已不受支持，请使用固定 `--id=rfP2IndexWf0003`。
- CLI 发布后请重启 n8n 服务（或在 n8n Web UI 顶部切换发布/激活开关），确保 `/webhook/researchflow-index` 注册到运行中的 HTTP 路由表。
- 也可在浏览器打开 `http://127.0.0.1:5678`，通过 **Workflows → Add workflow → `...` → Import from File** 导入 `workflows/03-index.json`，确认画布从左到右无重叠、3 张中文说明便签与功能节点齐全后，手动激活/发布。
- 未激活/未发布时，后端调用 Webhook 应明确失败并报 `503 N8N_UNREACHABLE`，不得伪装为 n8n 执行成功。

---

## 4. Webhook 请求、响应与节点流程

### 4.1 后端调用契约

请求：

```http
POST /webhook/researchflow-index
X-ResearchFlow-Token: <RESEARCHFLOW_WEBHOOK_TOKEN>
Content-Type: application/json

{
  "jobId": "<32位小写hex>",
  "projectId": "<32位小写hex>",
  "documentIds": ["<32位小写hex>", "..."],
  "workbenchUrl": "http://127.0.0.1:8765"
}
```

响应：

- 鉴权失败（`401`）：
  ```json
  { "accepted": false, "errorCode": "UNAUTHORIZED", "reason": "invalid_token" }
  ```
- 参数校验失败（`400`）：
  ```json
  { "accepted": false, "errorCode": "INVALID_REQUEST", "reason": "invalid_document_ids" }
  ```
- 通过校验（`202`，立即握手返回，不等整批索引完成）：
  ```json
  {
    "accepted": true,
    "jobId": "<32位小写hex>",
    "projectId": "<32位小写hex>",
    "documentCount": 3
  }
  ```

`reason` 仅返回固定原因码（如 `env_access_blocked`、`missing_server_token`、`missing_request_token`、`invalid_token`、`invalid_job_id`、`invalid_project_id`、`invalid_document_ids`、`invalid_workbench_url`），绝不回显请求令牌、期望令牌或请求体中的其他字段。

### 4.2 节点清单（画布从左到右）

| 顺序 | 节点（中文） | 类型（版本） | 关键配置与作用 |
| --- | --- | --- | --- |
| 0 | `说明：鉴权、SSRF 与隐私红线` / `说明：异步编排与逐篇容错` / `说明：汇总与状态回查` | `stickyNote` (v1) | 画布上方 3 张中文说明便签，不参与执行 |
| 1 | `Webhook 触发` | `webhook` (v2) | `POST /webhook/researchflow-index`，`responseMode: "responseNode"`，固定 `webhookId` |
| 2 | `校验令牌与索引参数` | `code` (v2) | 恒定时间校验 `x-researchflow-token`；校验 `jobId`/`projectId`/`documentIds`/`workbenchUrl`；输出仅白名单字段，`allowed` 与 `statusCode` 决定后续分支 |
| 3 | `是否通过鉴权与校验` | `if` (v2.2) | `allowed === true` 进入 202 应答与后续索引；False 进入错误响应后终止 |
| 4 | `返回鉴权或参数错误` | `respondToWebhook` (v1.5) | 按 `statusCode` 返回 401/400 JSON（仅 `accepted`/`errorCode`/`reason`） |
| 5 | `返回 202 已接收` | `respondToWebhook` (v1.5) | 立即返回 202（仅 `jobId`/`projectId`/`documentCount`），随后继续下游编排 |
| 6 | `拆分待索引文档ID` | `code` (v2) | 将去重后的 `documentIds` 拆为逐项 item，严格只含 `jobId`/`projectId`/`workbenchUrl`/`documentId` |
| 7 | `逐篇索引循环` | `splitInBatches` (v3) | `batchSize: 1`；`main[0]`（done）→ `汇总索引任务结果`，`main[1]`（loop）→ `调用单篇索引接口` |
| 8 | `调用单篇索引接口` | `httpRequest` (v4.2) | `POST {{ workbenchUrl }}/api/knowledge/jobs/{{ jobId }}/items/{{ documentId }}/process`，请求体 `{}`，请求头 `X-ResearchFlow-Token: {{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}`，`retryOnFail: false`，`onError: "continueRegularOutput"`，超时 `120000` ms |
| 9 | `异常与重试判断` | `code` (v2) | 逐篇分类 completed / skipped / failed；规范化 `errorCode`，临时错误码仅标记 `retryable`，剥离服务器错误原文；不建立无界重试回环 |
| 10 | `汇总索引任务结果` | `code` (v2) | 统计 `total`/`completed`/`skipped`/`failed`/`chunksIndexedTotal`/`failedDocs` 与任务 `status`；严格白名单输出，确认无正文/切片/凭据泄露 |
| 11 | `查询索引任务状态` | `httpRequest` (v4.2) | 可选回查 `GET {{ workbenchUrl }}/api/knowledge/jobs/{{ jobId }}?projectId={{ projectId }}`；`retryOnFail: false`，`onError: "continueRegularOutput"`，超时 `30000` ms |

### 4.3 逐篇容错与 n8n 2.50.18 注意事项

- **禁止对内部接口开启 `retryOnFail`**：n8n 2.50.18 的 HTTP Request v4.2 在开启自动重试时，会把响应 JSON 中出现顶层 `error` 字段（包括 HTTP 200 但业务体含 `error`）视为失败并再次请求，可能造成重复索引副作用。本工作流两个内部 HTTP 节点均明确设置 `retryOnFail: false`。
- **单篇失败继续批量**：两个 HTTP 节点均设置 `onError: "continueRegularOutput"`；单篇网络错误/业务失败不会中断其余文档，最终由汇总节点计入 `failed` 与 `failedDocs`。
- **有限容错、不设 n8n 回环重试**：`异常与重试判断` 对临时错误码（如 `TEMPORARY_ERROR`、`EMBEDDING_TIMEOUT`、`TIMEOUT`、`RATE_LIMITED`、`INDEX_REQUEST_FAILED` 等）仅标记 `retryable: true` 并计入 `failedDocs`，不创建可能死循环的 n8n 重试回环；后续可通过工作台再次发起 `incremental` 索引任务由后端按幂等逻辑重试。
- **跳过已完成未变更文档**：后端单篇接口可返回 `status: "skipped"`（`skipped: true`），分类节点计入 `skipped` 且不累加 `chunksIndexedTotal`。

---

## 5. 与工作台「通过 n8n 建索引」配合

1. 工作台前端在「全文证据 / 知识库」页面发起建索引或重建：
   - 请求 `POST /api/projects/{projectId}/knowledge/index`
   - 请求体示例：`{ "action": "incremental", "executionMode": "n8n", "requestId": "可选" }`
   - 重建等价于 `{ "action": "rebuild", "executionMode": "n8n" }`（也可调用 `POST /api/projects/{projectId}/knowledge/rebuild`）。
2. Python 后端先在 `knowledge_index_jobs` 中创建任务记录（`mode: "n8n"`，`action` 为 `incremental` 或 `rebuild`），再使用与 n8n 相同的 `RESEARCHFLOW_WEBHOOK_TOKEN` 向 `http://127.0.0.1:5678/webhook/researchflow-index` 发起本机 HTTP 调用，仅传 `jobId`、`projectId`、`documentIds`、`workbenchUrl`。
3. n8n 立即返回 `202 accepted`，随后在后台逐篇调用 `POST /api/knowledge/jobs/{jobId}/items/{documentId}/process`（请求头 `X-ResearchFlow-Token`，请求体 `{}`）。后端仅按 ID 查找受控 PDF 并索引，返回非敏感统计 `{ documentId, status, skipped, chunksIndexed, vectorMode, errorCode, error }`。
4. 前端通过 `GET /api/knowledge/jobs/{jobId}?projectId={projectId}` 轮询任务终态与逐文档结果；n8n 工作流可选地再次回查该接口核对服务端状态。
5. 若 n8n 未启动、未发布或 Webhook 不可达，后端必须明确返回 `503 N8N_UNREACHABLE`，任务状态不得伪装为 n8n 已完成；此时可改用本地路径重新发起。

### 如何区分 `python_local` 与 `n8n` 执行路径

| 判据 | `python_local`（本地执行） | `n8n`（工作流执行） |
| --- | --- | --- |
| 请求 `executionMode` | `"local"` | `"n8n"` |
| `POST /api/projects/{projectId}/knowledge/index` 响应 | 同步/快速执行完成，标注 `executionPath: "python_local"` | 创建任务后触发 Webhook，返回任务信息且不伪装为同步完成 |
| `knowledge_index_jobs.mode` | `"local"` | `"n8n"` |
| `GET /api/knowledge/jobs/{jobId}?projectId=...` | 由 Python 服务直接推进并更新统计 | 由工作流逐篇调用单篇接口推进，工作流日志可在 n8n 执行历史查看 |
| 故障排查位置 | 工作台后端进程日志 | n8n 执行记录 + 后端 `knowledge_index_jobs`/`knowledge_index_job_items` |
| n8n 不可达时 | 不受影响 | 必须返回 `503 N8N_UNREACHABLE`，不伪装成功 |

> 本地模式与 n8n 模式共享同一套受控存储、切片与向量索引逻辑；n8n 仅传递 ID 与非敏感计数，真实 PDF 读取、切片与向量写入始终在 Python 服务端按 `projectId` 隔离完成。

---

## 6. 静态校验、节点时序测试与真实导入验证

```bash
# 校验工作流 JSON、鉴权/SSRF/ID/分类/汇总逻辑（Node 离线执行 jsCode）与真实 n8n 导入
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_index_workflow.py -v
```

测试覆盖：

- JSON 合法、固定 id `rfP2IndexWf0003`、Webhook 路径/响应模式、节点全中文命名、唯一节点 id、无悬空连线、画布无重叠；
- 无硬编码令牌/API Key/私人绝对路径，全部 URL 仅为本机回环或表达式拼接；
- 内部 HTTP 节点均 `retryOnFail: false`、`onError: "continueRegularOutput"`；
- 用 Node 离线运行真实 `jsCode`：恒定时间令牌比较与 401 原因码、SSRF 白名单拦截、ID 校验与去重、拆分白名单字段、跳过已完成（skipped）分类、失败剥离敏感错误原文、汇总统计与 `failedDocs` 白名单；
- 本地存在 `.n8n-runtime` 时执行真实 `import:workflow` 导入验证（不存在时跳过）。

---

## 7. 常见排查

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `401` 且 `reason: "env_access_blocked"` | 启动 n8n 未设置 `N8N_BLOCK_ENV_ACCESS_IN_NODE=false` | 按第 2 节重新启动 n8n |
| `401` 且 `reason: "missing_server_token"` | `RESEARCHFLOW_WEBHOOK_TOKEN` 未注入 n8n 进程或为空 | 确认环境变量与 `.n8n-data/.webhook-token` 一致 |
| `401` 且 `reason: "invalid_token"` | 后端与 n8n 使用的令牌不一致 | 统一读取同一份权限 `600` 的令牌文件并重启 n8n |
| `400` 且 `reason: "invalid_workbench_url"` | 传入了 `https`、公网域名、`file://`、尾斜杠、路径、查询串或非回环地址 | 仅传 `http://127.0.0.1:<port>` 或 `http://localhost:<port>` |
| `400` 且 `reason: "invalid_document_ids"` | `documentIds` 为空、非数组或含非 32 位小写 hex 元素 | 由后端传入已生成的文档 ID 列表 |
| Webhook 返回 404 | 工作流尚未发布/激活，或发布后未重启路由 | 执行 `publish:workflow --id=rfP2IndexWf0003` 并重启 n8n，或 UI 激活 |
| 任务停在排队/部分失败 | 单篇索引失败或 n8n 未运行 | 查看汇总 `failedDocs[].errorCode` 与 `retryable`；确认 n8n 执行记录与 Python 服务日志；必要时重新发起 `incremental` |
| 执行日志怀疑含敏感内容 | 有人违规修改了 HTTP 请求体或后端接口 | 核对 `调用单篇索引接口` 请求体必须为 `{}`、响应只应含统计字段；后端接口不得返回 PDF 正文/切片文本/凭据 |
