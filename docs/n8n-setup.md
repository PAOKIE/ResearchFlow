# ResearchFlow n8n 本地部署与初筛工作流说明

本文件说明如何在项目隔离环境中运行本地 n8n、导入并执行 `workflows/01-screening.json`，以及各节点的契约边界、分流逻辑与容错机制。

> **安全边界**：本工作流仅通过本机 HTTP JSON API 与科研工作台通信。不直连 SQLite、不整包 `PUT /api/projects/{id}`、不调用人工复核接口 `POST /api/suggestions/{id}/review`、不含任何 API Key 或个人项目 ID，且默认 `active: false`。

---

## 1. 隔离安装方式（不污染全局环境）

在项目根目录下，使用独立目录隔离 n8n 运行时与用户数据：

- `.n8n-runtime/`：独立安装 n8n npm 包（避免污染系统全局 Node 环境）
- `.n8n-data/`：作为 `N8N_USER_FOLDER`，保存本地测试实例的 SQLite、配置与导入的工作流

如需在新机器复现隔离安装，可在项目根目录执行：

```bash
mkdir -p .n8n-runtime .n8n-data
npm --prefix .n8n-runtime install n8n
```

> 建议在 `.gitignore` 中忽略 `.n8n-runtime/` 与 `.n8n-data/`，切勿将本地运行数据打包或提交。

---

## 2. 启动本机 n8n 与工作台

### 2.1 先启动科研工作台（监听 `127.0.0.1:8765`）

在项目根目录执行：

```bash
python3 workbench/server.py --open
```

测试或验收场景请使用 `--data-dir` 指定临时目录并配合空闲端口，避免触碰正式数据。

### 2.2 启动隔离 n8n（监听 `127.0.0.1:5678`）

在另一个终端窗口、项目根目录执行：

```bash
N8N_USER_FOLDER="$PWD/.n8n-data" \
N8N_HOST="127.0.0.1" \
N8N_PORT="5678" \
N8N_LISTEN_ADDRESS="127.0.0.1" \
N8N_DIAGNOSTICS_ENABLED="false" \
N8N_PERSONALIZATION_ENABLED="false" \
./.n8n-runtime/node_modules/.bin/n8n start
```

启动后在浏览器访问 `http://127.0.0.1:5678`。仅监听本机回环地址，不要开放公网隧道或外网端口。

---

## 3. 导入 `workflows/01-screening.json`

1. 在 n8n 界面点击 **Workflows** → **Add workflow**（或右上角菜单）。
2. 打开右上角 **`...`** 菜单 → **Import from File**。
3. 选择项目根目录下的 `workflows/01-screening.json`。
4. 确认画布从左到右排列清晰、共包含 9 个执行节点与 2 张中文说明便签，且工作流保持 **Inactive**（手动触发，无需激活）。

---

## 4. 配置参数与运行步骤

1. 在科研工作台打开目标项目（演示/测试请使用纯合成项目），进入「筛选台账 → AI 初筛」面板，复制当前项目的 **项目 ID**（32 位小写十六进制）。
2. 回到 n8n 画布，双击 **`设置运行参数`** 节点，检查/填写以下字段：

| 参数名 | 默认值 | 说明 |
| --- | --- | --- |
| `baseUrl` | `http://127.0.0.1:8765` | 本机科研工作台地址（若测试使用其他端口请同步修改） |
| `projectId` | `REPLACE_WITH_PROJECT_ID` | 粘贴刚从工作台复制的 32 位项目 ID；模板中绝不写入真实/个人 ID |
| `requestId` | `={{ "req-" + $now.toFormat("yyyyMMdd-HHmmss-SSS") }}` | 每次运行自动生成新批次 ID（符合 `^[A-Za-z0-9._:-]{1,128}$`） |
| `mode` | `mock` | 默认确定性模拟模式（不发起外部模型请求）；仅在服务端已显式配置环境变量且获得授权后改为 `live` |

3. 点击画布底部 **Test workflow** / **Execute workflow** 手动触发运行。
4. 运行完成后，查看 **`汇总查询任务`** 节点输出中的 `status`、`counts`（`total`、`screen`、`suggested`、`needsAbstract`、`fulltextReview`、`failed`、`skipped`）与 `items`，并在科研工作台「AI 初筛」面板核对建议及原文引句后人工复核。

### 断网、超时或部分失败后的续跑/重试

- **正常新批次**：保持 `requestId` 为动态表达式 `={{ "req-" + $now.toFormat("yyyyMMdd-HHmmss-SSS") }}`，每次手动触发都会创建新任务。
- **幂等重试 / 断点续跑**：
  1. 在失败那次执行记录的 **`创建初筛任务`** 节点输出中复制原 `requestId`（例如 `req-20261223-135012-345`）。
  2. 将 **`设置运行参数`** 节点中的 `requestId` 表达式临时改为该固定字符串（保持 `mode` 与原请求一致，否则服务端会按契约返回 `409 IDEMPOTENCY_CONFLICT`）。
  3. 重新执行工作流：
     - 服务端幂等返回同一个 `taskId`（HTTP `200`）。
     - 若全部 `screen` 条目已为 `suggested`，**`检查是否有待处理项`** 直接走 False 分支到 **`汇总查询任务`**，不会重复调用模型。
     - 若仍有 `queued` 或 `failed` 条目，**`仅保留需模型初筛项`** 会过滤掉已 `suggested`、`needs_abstract` 和 `fulltext_review` 条目，仅续跑未完成条目。
  4. 续跑成功后，将 `requestId` 恢复为动态表达式，以免下次新批次误复用旧任务。

---

## 5. 节点清单

| 顺序 | 节点名称（中文） | n8n 节点类型（版本） | 输入 / 输出 | 分支目的 | 容错与执行行为 |
| --- | --- | --- | --- | --- | --- |
| 1 | `手动触发` | `n8n-nodes-base.manualTrigger` (v1) | 无 → 1 条空触发项 | P0 采用手动触发入口 | 默认 |
| 2 | `设置运行参数` | `n8n-nodes-base.set` (v3.4) | 触发项 → `{ baseUrl, projectId, requestId, mode }` | 集中配置地址、占位 `projectId`、批次 `requestId` 与默认 `mock` 模式 | 默认 |
| 3 | `创建初筛任务` | `n8n-nodes-base.httpRequest` (v4.2) | 参数 → 服务端任务 JSON（`taskId`, `status`, `counts`, `items`） | `POST {baseUrl}/api/workflows/screen` 创建或幂等复用任务 | 失败时显式中止（超时 30s），避免无 `taskId` 继续执行 |
| 4 | `检查是否有待处理项` | `n8n-nodes-base.if` (v2.2) | 任务 JSON → True (port 0) / False (port 1) | 检查是否存在 `route === 'screen' && status !== 'suggested'` 的条目；无待处理项（0 条、全缺摘要、全全文复筛或已完成重试）走 False 直达汇总 | 布尔严格校验 |
| 5 | `拆分任务条目` | `n8n-nodes-base.code` (v2) | 任务 JSON → 每条待筛条目 `{ baseUrl, taskId, itemId, recordId, reportId, route, status }` | 将 `items` 拆分为单条 item 并透传 `baseUrl` / `taskId`，让后续过滤在画布可见 | 空数组安全兜底 |
| 6 | `仅保留需模型初筛项` | `n8n-nodes-base.filter` (v2.2) | 全部条目 → 仅 `route === 'screen'` 且 `status !== 'suggested'` 条目 | 明确排除 `needs_abstract`、`fulltext_review` 与已 `suggested` 条目，确保永不误调模型 | 严格字符串匹配（`and` 组合） |
| 7 | `逐篇循环` | `n8n-nodes-base.splitInBatches` (v3) | 过滤后的待处理项 → port 0 (`done`) / port 1 (`loop`) | `batchSize: 1` 逐篇迭代，循环结束仅输出一次到汇总节点 | `options.reset` 默认关闭，防止死循环 |
| 8 | `调用单篇初筛` | `n8n-nodes-base.httpRequest` (v4.2) | 单条待处理项 → 单篇处理结果（含 `status`, `suggestionId`, `errorCode`） | `POST {baseUrl}/api/tasks/{taskId}/items/{itemId}/process`，请求体 `{}`，不传摘要全文 | `onError: "continueRegularOutput"`、`retryOnFail: false`（模型重试统一由后端 `llm.py` 负责，避免对 HTTP 200 业务失败或 409 重复触发），超时 120s；单篇失败仍回环继续后续文献 |
| 9 | `汇总查询任务` | `n8n-nodes-base.httpRequest` (v4.2) | False 分支或 `done` 分支 → 完整任务详情与 `counts` | `GET {baseUrl}/api/tasks/{taskId}` 读取服务端最终统计与建议列表 | 开启 `executeOnce: true`，超时 30s，确保严格只汇总一次 |

画布上另附 2 张只读 `stickyNote` 说明便签（`说明：参数与重试`、`说明：分流与循环`），不参与连线执行。

---

## 6. `splitInBatches` v3 输出口顺序与单次汇总原理

在 n8n `SplitInBatches`（UI 名为 **Loop Over Items**）`typeVersion: 3` 中，内部定义的输出口顺序为：

- **`main[0]`（output index 0）：`done`** — 仅在所有批次迭代完成后触发一次。本工作流将其连向 **`汇总查询任务`**。
- **`main[1]`（output index 1）：`loop`** — 每次输出 `batchSize: 1` 条记录。本工作流将其连向 **`调用单篇初筛`**，并由 **`调用单篇初筛`** 的输出回连到 **`逐篇循环`** 的输入端。

### 为什么循环结束严格只汇总一次？

1. **拓扑保证**：`done`（port 0）在全部 `loop`（port 1）迭代完成前不会触发；**`调用单篇初筛`** 只回环到 **`逐篇循环`**，绝不直接连到 **`汇总查询任务`**。
2. **多条目防重复触发**：`SplitInBatches` v3 的 `done` 端口在结束时会把循环过程中累积的 N 条结果一次性传递给下游。若下游 HTTP 节点未限制次数，默认会对 N 条输入各发一次请求。因此 **`汇总查询任务`** 显式开启了 **`executeOnce: true`**，确保即使循环处理了 N 篇文献，`GET /api/tasks/{taskId}` 也严格只调用 **1 次**。
3. **无待处理项直达**：当任务为空批次、全部缺摘要、全部转全文复筛或重跑已全部完成的任务时，**`检查是否有待处理项`** 走 False 分支直接到达 **`汇总查询任务`**，同样严格汇总 **1 次**。

---

## 7. 验证状态与常见排查

- **静态校验与拓扑模拟**：可执行 `python3 -m unittest tests/test_workflow.py -v`，验证 JSON 合法性、安全红线、契约路径、`splitInBatches` v3 端口接线以及混合批次/全缺摘要/单条失败/重跑续跑模拟路径。
- **真实 n8n 导入与联调**：待 `.n8n-runtime/` 安装完成后，由主控使用隔离的 `.n8n-data/` 实例导入 `workflows/01-screening.json`，结合临时 `--data-dir` 工作台与合成项目完成端到端真实执行验证并记录实际 n8n 版本号。
- **常见问题**：
  - `404 NOT_FOUND`：检查 `projectId` 是否仍为 `REPLACE_WITH_PROJECT_ID` 或与当前工作台 `--data-dir` 数据库不匹配。
  - `409 IDEMPOTENCY_CONFLICT`：重试复用了原 `requestId`，但修改了 `mode`（例如 `mock` ↔ `live`）。
  - `422 PLAN_INCOMPLETE`：工作台研究方案缺少 `question`，或 `include`/`exclude` 均为空。
  - `503 LLM_NOT_CONFIGURED`：`mode` 设为 `live`，但工作台服务端未配置 `RESEARCH_LLM_BASE_URL` / `RESEARCH_LLM_MODEL` / `RESEARCH_LLM_API_KEY`。
  - 无法连接 `127.0.0.1:8765`：确认工作台正在运行，且 `baseUrl` 与实际监听端口一致。
