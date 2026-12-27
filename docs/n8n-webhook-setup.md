# ResearchFlow P0.6 Webhook 自动初筛工作流配置指南

本文件说明如何部署、导入、激活并排查 `workflows/01b-screening-webhook.json`（Webhook 异步自动初筛工作流）。既有的手动工作流 `workflows/01-screening.json` 保持原样不变，可继续用于人工调试与演示。

> **安全边界**：本工作流仅监听本机回环地址 `127.0.0.1:5678`，仅通过本机 HTTP JSON API 回调 `http://(127.0.0.1|localhost):<port>`。不直连 SQLite、不调用 `PUT /api/projects/{id}`、不调用 `POST /api/suggestions/{id}/review`，工作流 JSON 中**不含任何硬编码令牌、密钥、个人路径或真实项目 ID**，且默认 `active: false`。

---

## 1. 与手动工作流（`01-screening.json`）的区别

| 对比项 | `workflows/01-screening.json`（手动） | `workflows/01b-screening-webhook.json`（Webhook） |
| --- | --- | --- |
| 触发入口 | `Manual Trigger`（n8n 画布手动点击） | `Webhook`（`POST /webhook/researchflow-screen`） |
| 创建任务方式 | 由 n8n 调 `POST /api/workflows/screen` 创建 | 由工作台后端创建任务后触发 Webhook，仅传入 `taskId`/`projectId`/`callbackBaseUrl` |
| 鉴权机制 | 仅靠本机手动执行 | `x-researchflow-token` 请求头与 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 纯 JS 恒定时间 XOR 比对 |
| 回调地址校验 | 节点内静态设置 `baseUrl` | 严格正则白名单 `^http://(127\.0\.0\.1\|localhost):\d{2,5}$`（防 SSRF） |
| 条目过滤条件 | `route === 'screen' && status !== 'suggested'` | `route === 'screen' && status === 'queued'`（跳过 `needs_abstract`、`fulltext_review`、`suggested`、`failed`、`cancelled`） |
| 默认状态 | `active: false`（保持 Inactive 手动跑） | JSON 默认 `active: false`（需显式导入后激活/发布才对外监听 `/webhook/...`） |
| 适用场景 | 离线演示、单次画布排查 | 工作台「一键 AI 初筛」与「重试失败文献」异步编排 |

---

## 2. Webhook `onReceived` 异步握手原理

1. 工作台后端通过 `POST /api/workflows/screen/start`（或 `/retry-failed`）原子创建/重置任务后，立即向浏览器返回 `202 Accepted`。
2. 后端后台 daemon 线程携带请求头 `X-ResearchFlow-Token: <RESEARCHFLOW_WEBHOOK_TOKEN>`，向 `http://127.0.0.1:5678/webhook/researchflow-screen` 发送：
   ```json
   {
     "taskId": "<32位小写hex>",
     "projectId": "<32位小写hex>",
     "mode": "mock",
     "callbackBaseUrl": "http://127.0.0.1:8765"
   }
   ```
3. `Webhook 触发` 节点配置了 `"responseMode": "onReceived"`：n8n 收到请求后**立即返回 HTTP 200 JSON**（握手超时默认 `N8N_WORKFLOW_TIMEOUT=5` 秒），而不会阻塞等待整批文献完成。
4. 随后工作流在 n8n 后台异步完成：鉴权与参数校验 → `GET /api/tasks/{taskId}` → 过滤 `route === 'screen' && status === 'queued'` → `SplitInBatches v3` 逐篇调用 `POST /api/tasks/{taskId}/items/{itemId}/process`（body `{}`，`continueRegularOutput`，`retryOnFail: false`，超时 `120000` ms）→ `GET /api/tasks/{taskId}` 汇总查询一次（`executeOnce: true`）。
5. 进度与终态统一以 SQLite（通过 `GET /api/tasks/{taskId}` 查询）为准，取消操作由后端 `cancel_requested` 控制，模型重试由后端统一负责。

---

## 3. 环境变量与服务间鉴权

在 **n8n 2.50.18** 中，节点默认禁止访问环境变量（`workflow-data-proxy-env-provider.js` 检查 `process.env.N8N_BLOCK_ENV_ACCESS_IN_NODE !== 'false'`，未开启时会抛出 `ExpressionError: access to env vars denied`）。

因此启动 n8n 时必须显式传入以下环境变量：

| 环境变量 | 说明 |
| --- | --- |
| `N8N_USER_FOLDER` | 隔离数据目录（推荐 `"$PWD/.n8n-data"`，避免污染 `~/.n8n`） |
| `N8N_HOST` / `N8N_LISTEN_ADDRESS` | 必须设为 `"127.0.0.1"`（仅监听本机回环） |
| `N8N_PORT` | 默认 `"5678"` |
| `N8N_BLOCK_ENV_ACCESS_IN_NODE` | 必须设为 `"false"`，否则 `校验令牌与本机参数` 无法读取 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` |
| `RESEARCHFLOW_WEBHOOK_TOKEN` | 32+ 字节随机令牌（推荐由 `start_researchflow.py` 生成并写入权限 `600` 的 `.n8n-data/.webhook-token`；Python 后端与 n8n 需使用同一值） |
| `N8N_DIAGNOSTICS_ENABLED` | 建议设为 `"false"` |
| `N8N_PERSONALIZATION_ENABLED` | 建议设为 `"false"` |

### 鉴权节点 fail-closed 行为

`校验令牌与本机参数` 节点在以下任一情况都会返回 `{ authorized: false, reason, taskId: "", projectId: "", callbackBaseUrl: "" }`，随后 `是否通过鉴权` 走未连接的 False 分支**直接终止，绝不调用 Python API**：

- `env_access_blocked`：未设置 `N8N_BLOCK_ENV_ACCESS_IN_NODE=false`，读取 `$env` 被 n8n 拦截。
- `missing_server_token`：`RESEARCHFLOW_WEBHOOK_TOKEN` 缺失或仅为空白字符。
- `missing_request_token`：请求头缺少 `x-researchflow-token`（大小写不敏感匹配）或该头为非字符串/数组。
- `invalid_token`：纯 JS 恒定时间逐字符 XOR 比对不一致（遍历 `max(len(a), len(b))`，不早退、不泄露期望值与长度）。
- `invalid_task_id` / `invalid_project_id`：`body.taskId` 或 `body.projectId` 未匹配 `/^[a-f0-9]{32}$/`。
- `invalid_callback_base_url`：`body.callbackBaseUrl` 未严格匹配 `/^http:\/\/(127\.0\.0\.1|localhost):\d{2,5}$/` 或端口不在 `1..65535`。

> **重要**：浏览器与前端 JS 永远不会接触 `RESEARCHFLOW_WEBHOOK_TOKEN` 或 `RESEARCH_LLM_API_KEY`。

---

## 4. 导入与激活方法（基于本机 `n8n 2.50.18` 实测 CLI 参数）

以下命令均须在项目根目录执行，并显式指定隔离的 `N8N_USER_FOLDER`。

### 4.1 导入工作流（CLI）

实测 `.n8n-runtime/node_modules/.bin/n8n import:workflow --help`（v2.50.18）支持参数：
- `-i, --input <value>`：输入 JSON 文件或目录（配合 `--separate`）
- `--separate`：从 `--input` 目录批量导入 `*.json`
- `--userId <value>` / `--projectId <value>`：指定归属用户或项目
- `--activeState`：是否遵循 JSON 中的 `active` 字段；默认 `false`（全部置为未激活），传 `fromJson` 时按 JSON 值激活/停用

导入命令（保持默认未激活，最安全）：

```bash
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n import:workflow \
  --input="$PWD/workflows/01b-screening-webhook.json"
```

也可以在 n8n Web UI 中通过 **Workflows → Add workflow → `...` → Import from File** 手动导入 `workflows/01b-screening-webhook.json`。

### 4.2 激活 / 发布工作流（CLI 对比）

实测 `n8n 2.50.18` 对工作流发布与更新的 CLI 参数如下：

1. **推荐：`publish:workflow`**
   - 实测支持参数：
     - `--id <value>`：要发布的工作流 ID
     - `--versionId <value>`：要发布的版本 ID（省略时发布当前版本）
     - `--all`：已弃用且**不再受支持**（`(Deprecated) This flag is no longer supported`）
   - 示例：
     ```bash
     N8N_USER_FOLDER="$PWD/.n8n-data" \
     ./.n8n-runtime/node_modules/.bin/n8n publish:workflow \
       --id=<WORKFLOW_ID>
     ```
2. **已弃用：`update:workflow`**
   - `n8n 2.50.18` 输出明确提示：`[DEPRECATED] Update workflows - use publish:workflow or unpublish:workflow instead`。
   - 原参数为 `--id <value>`、`--active <value>`、`--all`，仅在旧版脚本兼容性排查时可见，**新部署请统一使用 `publish:workflow` / `unpublish:workflow`**。
3. **生效说明**：通过 CLI 执行 `publish:workflow` 后，请重启 n8n 服务（或直接在 n8n Web UI 顶部切换发布/激活开关），以便 `/webhook/researchflow-screen` 正式注册到运行中的 HTTP 路由表。

### 4.3 启动本机 n8n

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

> 生产/日常使用推荐通过统一启动器 `start_researchflow.py` 管理令牌生成、权限 `600` 与双服务启动。

---

## 5. 节点清单与接线说明

| 顺序 | 节点名称 | 类型（版本） | 关键配置与作用 |
| --- | --- | --- | --- |
| 1 | `Webhook 触发` | `n8n-nodes-base.webhook` (v2) | `POST /webhook/researchflow-screen`，`responseMode: "onReceived"`，固定 UUID `webhookId` |
| 2 | `校验令牌与本机参数` | `n8n-nodes-base.code` (v2) | `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 恒定时间 XOR 校验 + `taskId`/`projectId` + loopback `callbackBaseUrl` 白名单 |
| 3 | `是否通过鉴权` | `n8n-nodes-base.if` (v2.2) | `authorized === true` 进入任务读取；False 分支断路直接结束 |
| 4 | `读取任务条目` | `n8n-nodes-base.httpRequest` (v4.2) | `GET {{ $json.callbackBaseUrl }}/api/tasks/{{ $json.taskId }}`（超时 `30000` ms） |
| 5 | `检查是否有待初筛项` | `n8n-nodes-base.if` (v2.2) | 判断是否存在 `route === 'screen' && status === 'queued'`；False 直达 `汇总查询任务` |
| 6 | `拆分任务条目` | `n8n-nodes-base.code` (v2) | 从已校验的 `校验令牌与本机参数` 透传 `callbackBaseUrl`/`taskId` 与条目字段 |
| 7 | `仅保留排队中的初筛项` | `n8n-nodes-base.filter` (v2.2) | 严格保留 `route === 'screen' && status === 'queued'` |
| 8 | `逐篇循环` | `n8n-nodes-base.splitInBatches` (v3) | `batchSize: 1`；`main[0]` (`done`) → `汇总查询任务`；`main[1]` (`loop`) → `调用单篇初筛` |
| 9 | `调用单篇初筛` | `n8n-nodes-base.httpRequest` (v4.2) | `POST .../items/{itemId}/process`，body `{}`，`onError: "continueRegularOutput"`，`retryOnFail: false`，`timeout: 120000`，回环至 `逐篇循环` |
| 10 | `汇总查询任务` | `n8n-nodes-base.httpRequest` (v4.2) | `GET .../api/tasks/{taskId}`（取自 `校验令牌与本机参数`），`executeOnce: true` |

画布上方另附 2 张中文 `stickyNote` 说明便签（`说明：Webhook 鉴权与防护`、`说明：分流与循环`），节点从左至右排列无重叠。

---

## 6. SSRF 防护与脱敏规范

1. **SSRF 白名单**：`callbackBaseUrl` 仅允许 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`（端口整数 `1..65535`），拒绝 `https://`、尾斜杠、子路径、查询串、片段、认证信息 `@`、IPv6 外网地址与任意域名。
2. **禁止直连与越权接口**：工作流永不访问 SQLite、永不调用 `PUT /api/projects/{id}` 或 `POST /api/suggestions/{id}/review`。
3. **最小数据范围**：`调用单篇初筛` 仅向本机后端提交 `{}`，不传递摘要全文、作者、DOI、人工历史决定或任何密钥。
4. **模板脱敏**：`workflows/01b-screening-webhook.json` 严禁写入真实 `RESEARCHFLOW_WEBHOOK_TOKEN`、LLM API Key、个人绝对路径或真实项目/任务 ID。
5. **令牌日志保护**：鉴权失败仅输出固定错误原因码（如 `invalid_token`），绝不回显请求头令牌或期望令牌。

---

## 7. 验证与常见排查

- **静态校验、鉴权脚本实测与真实 n8n 导入验证**：
  ```bash
  PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_webhook_workflow.py -v
  ```
- **常见排查**：
  - Webhook 返回 404：确认工作流已通过 `publish:workflow --id=<ID>`（或 UI 激活开关）发布，并已重启/刷新路由。
  - 执行在 `是否通过鉴权` 终止且 `reason: "env_access_blocked"`：确认启动 n8n 时传入 `N8N_BLOCK_ENV_ACCESS_IN_NODE=false`。
  - 执行终止且 `reason: "missing_server_token"`：确认 `RESEARCHFLOW_WEBHOOK_TOKEN` 已注入 n8n 进程且非空。
  - 执行终止且 `reason: "invalid_token"`：确认 Python 后端与 n8n 读取同一份令牌值。
  - 执行终止且 `reason: "invalid_callback_base_url"`：确认 `callbackBaseUrl` 为无尾斜杠的 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`。
