# ResearchFlow P2.5 RAG 查询编排工作流（n8n 2.50.18）配置说明

本文件说明 `workflows/04-rag-query.json`（固定工作流 id：`rfP25RagQuery004`）的导入、发布、隔离启动、环境变量、接口契约、节点编排、隐私红线，以及「纯 Python 本地问答路径」与「n8n 编排路径」两条路径的对比。**所有核心 RAG 算法均由 Python 后端实现，n8n 只负责鉴权与流程编排。**

> **安全与隐私边界**
> - 仅监听本机回环 `127.0.0.1:5678`，Webhook 路径固定为 `POST /webhook/researchflow-rag-query`，默认 `active: false`。
> - 服务间鉴权沿用 `01b-screening-webhook.json` / `03-index.json`：请求头 `x-researchflow-token`（大小写不敏感）与 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 做纯 JS 恒定时间逐字符 XOR 比对；**工作流 JSON 不硬编码任何令牌、API Key、真实项目/任务 ID 或私人绝对路径**。
> - **SSRF 防护**：`workbenchUrl` 仅允许 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`（端口 `1..65535`），拒绝公网域名、`https`、`file://`、路径、查询串、片段、认证信息 `@` 与 IPv6 地址。
> - **`answerMode=live` 必须显式确认**：请求体必须同时携带 `confirmedLive: true`，否则在 n8n 入口直接返回 `400`，绝不调用 `/knowledge/ask`。
> - **隐私红线**：n8n 不保存、不输出 PDF 二进制、全文正文、页面文本、切片正文、原始引文长句、API Key 或环境变量。检索响应在「汇总候选ID与证据充分性判断」节点被压缩为 `evidenceCount` / `chunkIds` / `topScore` / `insufficientHint` 等非敏感统计；最终响应在「脱敏汇总与返回响应」节点按白名单重新构造。
> - **n8n 2.50.18 重试坑**：所有内部 HTTP Request 节点固定 `retryOnFail: false`、`onError: "continueRegularOutput"`，规避 HTTP 200 响应含顶层 `error` 字段时触发重复请求的副作用。

---

## 1. 与既有工作流（`01b` / `03`）的异同

| 对比项 | `03-index.json`（知识库索引） | `04-rag-query.json`（RAG 查询编排） |
| --- | --- | --- |
| 固定工作流 id | `rfP2IndexWf0003` | `rfP25RagQuery004` |
| Webhook 入口 | `POST /webhook/researchflow-index` | `POST /webhook/researchflow-rag-query` |
| 响应模式 | `responseMode: "responseNode"` | `responseMode: "responseNode"` |
| 鉴权方式 | 环境变量恒定时间 XOR 比对 | 同左，失败返回 `401` JSON |
| SSRF 白名单 | `workbenchUrl` 仅回环 http | 同左，并拒绝路径/查询串/认证信息/IPv6 |
| 业务参数校验 | `jobId`/`projectId`/`documentIds` | `projectId`/`requestId`/`query`/`topK`/`searchMode`/`rerankerMode`/`answerMode`/`confirmedLive`/`useExpansion`/`candidateK`/`responseStyle` |
| 后端调用链路 | 逐篇索引循环 + 汇总 + 状态回查 | `query-analyze` → `search` → 条件 `ask` → 脱敏汇总返回 |
| 核心算法位置 | Python 后端切片/向量索引 | **全部在 Python 后端**：查询理解、检索、重排序、回答生成、引用核验 |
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
| `N8N_BLOCK_ENV_ACCESS_IN_NODE` | **必须 `"false"`** | n8n 2.50.18 默认禁止节点读取 `$env`；不为 `false` 会导致鉴权节点 `env_access_blocked`、HTTP 节点令牌表达式失败 |
| `RESEARCHFLOW_WEBHOOK_TOKEN` | 32+ 字节随机令牌 | Python 后端与 n8n 必须使用同一值；推荐使用 `start_researchflow.py` 生成并写入权限 `600` 的 `.n8n-data/.webhook-token` |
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

所有命令均在项目根目录执行，并显式指定隔离的 `N8N_USER_FOLDER`：

```bash
# 导入工作流（JSON 内固定 id: rfP25RagQuery004；默认 active: false）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n import:workflow \
  --input="$PWD/workflows/04-rag-query.json"

# 确认固定 id 已导入
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n list:workflow --onlyId

# 发布当前版本（n8n 2.50.18 使用 publish:workflow；update:workflow 已弃用）
N8N_USER_FOLDER="$PWD/.n8n-data" \
./.n8n-runtime/node_modules/.bin/n8n publish:workflow \
  --id=rfP25RagQuery004
```

说明：

- `publish:workflow` 的 `--all` 在 2.50.18 已不受支持，请使用固定 `--id=rfP25RagQuery004`。
- CLI 发布后请重启 n8n 服务（或在 n8n Web UI 顶部切换发布/激活开关），确保 `/webhook/researchflow-rag-query` 注册到运行中的 HTTP 路由表。
- 也可在浏览器打开 `http://127.0.0.1:5678`，通过 **Workflows → Add workflow → `...` → Import from File** 导入 `workflows/04-rag-query.json`，确认画布从左到右无重叠、3 张中文说明便签与全部中文功能节点齐全后，手动激活/发布。
- 未激活/未发布时，本机调用 Webhook 应明确失败并报业务错误，不得伪装为 n8n 执行成功。

---

## 4. 接口契约

### 4.1 请求

```http
POST /webhook/researchflow-rag-query
X-ResearchFlow-Token: <RESEARCHFLOW_WEBHOOK_TOKEN>
Content-Type: application/json

{
  "projectId": "<32位小写hex>",
  "requestId": "req_abc-123",
  "query": "MEMS 压阻式压力传感器温度补偿方法有哪些？",
  "workbenchUrl": "http://127.0.0.1:8765",
  "topK": 5,
  "searchMode": "hybrid",
  "rerankerMode": "heuristic",
  "useExpansion": true,
  "candidateK": 20,
  "answerMode": "extractive",
  "confirmedLive": false,
  "responseStyle": "evidence"
}
```

参数校验规则（任一不合法返回 `400`，不调用任何内部接口）：

| 字段 | 必填 | 校验规则 / 默认值 | 失败 `reason` |
| --- | --- | --- | --- |
| `projectId` | 是 | 32 位小写十六进制 `/^[a-f0-9]{32}$/` | `invalid_project_id` |
| `requestId` | 是 | 安全字符集 `/^[A-Za-z0-9_-]{1,64}$/` | `invalid_request_id` |
| `query` | 是 | 非空字符串，去首尾空白后非空，原始长度 ≤ 1000 字符 | `invalid_query` |
| `workbenchUrl` | 是 | 仅 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`，端口 `1..65535` | `invalid_workbench_url` |
| `topK` | 否 | 整数 `1..20`，默认 `5` | `invalid_top_k` |
| `searchMode` | 否 | `hybrid` / `vector` / `keyword`，默认 `hybrid` | `invalid_search_mode` |
| `rerankerMode` | 否 | `heuristic` / `none` / `cross_encoder`，默认 `heuristic`（实际是否可用由 Python 后端判定并返回 `rerankFallbackReason`） | `invalid_reranker_mode` |
| `useExpansion` | 否 | 布尔，默认 `true` | `invalid_use_expansion` |
| `candidateK` | 否 | 整数 `5..50`，默认 `20` | `invalid_candidate_k` |
| `answerMode` | 否 | `extractive` / `mock` / `live`，默认 `extractive` | `invalid_answer_mode` |
| `confirmedLive` | 条件必填 | `answerMode=live` 时必须为布尔 `true`，否则 `400`；非 `live` 时会被归一化为 `false` | `live_confirmation_required` |
| `responseStyle` | 否 | `quick` / `evidence` / `synthesis`，默认 `evidence` | `invalid_response_style` |

鉴权失败（`401`）原因码：`env_access_blocked`、`missing_server_token`、`missing_request_token`、`invalid_token`。

### 4.2 响应

- 鉴权失败（`401`）：
  ```json
  { "accepted": false, "errorCode": "UNAUTHORIZED", "reason": "invalid_token" }
  ```
- 参数校验失败（`400`，含 `live` 未确认）：
  ```json
  { "accepted": false, "errorCode": "INVALID_REQUEST", "reason": "live_confirmation_required" }
  ```
- 成功（`200`，正常回答或本地拒答）：
  ```json
  {
    "ok": true,
    "status": "ok",
    "errorCode": "",
    "requestId": "req_abc-123",
    "projectId": "<32位小写hex>",
    "insufficientEvidence": false,
    "answer": "综合回答或原文摘录",
    "claims": [
      {
        "text": "可验证的科研结论",
        "evidenceIds": ["E01"],
        "supported": true,
        "numericVerified": true,
        "unverifiedValues": []
      }
    ],
    "citations": [
      {
        "evidenceId": "E01",
        "chunkId": "<32位小写hex>",
        "documentId": "<32位小写hex>",
        "reportId": "<32位小写hex>",
        "title": "Paper A",
        "filename": "paper_a.pdf",
        "pageNumber": 3,
        "doi": "10.1000/test",
        "openUrl": "https://example.org/paper-a",
        "supported": true,
        "quoteLocatable": true,
        "claimSupported": true,
        "numericVerified": true,
        "unverifiedValues": []
      }
    ],
    "comparisonTable": [],
    "limitations": [],
    "missingEvidence": [],
    "citationCount": 1,
    "rejectedCitations": 0,
    "cacheHit": false,
    "stages": [
      { "stage": "query_understanding", "durationMs": 3 },
      { "stage": "retrieval", "durationMs": 12 },
      { "stage": "reranking", "durationMs": 5 },
      { "stage": "generation", "durationMs": 180 },
      { "stage": "citation_verification", "durationMs": 4 }
    ],
    "timingsMs": {
      "query_understanding": 3,
      "retrieval": 12,
      "reranking": 5,
      "sufficiency_check": 1,
      "generation": 180,
      "citation_verification": 4,
      "total": 205
    },
    "queryAnalysis": {
      "available": true,
      "language": "zh",
      "intents": ["factual"],
      "abbreviationCount": 1,
      "numericTokenCount": 0,
      "expandedTermCount": 2,
      "mentionedFileCount": 0
    },
    "searchModeRequested": "hybrid",
    "searchModeActual": "vector+keyword",
    "rerankerModeActual": "heuristic",
    "rerankFallbackReason": "",
    "answerModeActual": "extractive",
    "responseStyle": "evidence",
    "promptVersion": "rag_answer_v1"
  }
  ```
  - **本地拒答分支**：检索成功但无可用候选切片时，不调用 `/knowledge/ask`，直接返回 `200`、`insufficientEvidence: true`、固定中文拒答 `answer`、`citationCount: 0`。
  - **下游失败（`502`）**：检索接口或回答接口不可用/返回错误时返回：
    ```json
    {
      "ok": false,
      "status": "error",
      "errorCode": "SEARCH_REQUEST_FAILED",
      "requestId": "req_abc-123",
      "projectId": "<32位小写hex>",
      "insufficientEvidence": false,
      "answer": "",
      "claims": [],
      "citations": [],
      "citationCount": 0,
      "rejectedCitations": 0,
      "cacheHit": false,
      "stages": [],
      "timingsMs": {},
      "queryAnalysis": { "...": "仅非敏感摘要" }
    }
    ```
    `errorCode` 为白名单正则 `/^[A-Z0-9_]{1,64}$/` 归一化后的固定错误码（如 `SEARCH_REQUEST_FAILED`、`ASK_REQUEST_FAILED`、`INVALID_ASK_RESPONSE` 或后端返回的 `LIVE_CONFIRMATION_REQUIRED`），绝不回显原始异常文本。
  - **注意**：为控制执行日志中的原文暴露面，n8n 路径的 `citations` 只返回引用元数据与核验标记（`evidenceId` / `chunkId` / `reportId` / 标题 / 文件名 / 页码 / DOI / `openUrl` / `supported` / `quoteLocatable` / `claimSupported` / `numericVerified`），**不返回原始 `quote` 长句与切片 `textContent`**；需要完整引文原文展示时使用纯 Python 本地问答路径。

---

## 5. 节点清单与画布流程

画布从左到右：`Webhook 触发 → 鉴权与参数校验 → 是否通过校验 → (失败) 返回鉴权或参数错误`；通过后 `→ 调用查询分析 → 调用检索与重排序 → 汇总候选ID与证据充分性判断 → 是否调用回答生成 → (是) 调用 RAG 回答与引用核验 → 脱敏汇总与返回响应 → 返回 RAG 查询响应`，`(否) 脱敏汇总与返回响应` 直接构造拒答响应。上方另有 3 张中文说明便签（只读，不参与执行）。

| 顺序 | 节点（中文） | 类型（版本） | 关键配置与作用 |
| --- | --- | --- | --- |
| 0 | `说明：鉴权、SSRF 与隐私红线` / `说明：编排链路与后端委派` / `说明：条件分支与脱敏汇总` | `stickyNote` (v1) | 画布上方 3 张中文说明便签，不参与执行 |
| 1 | `Webhook 触发` | `webhook` (v2) | `POST /webhook/researchflow-rag-query`，`responseMode: "responseNode"`，固定 `webhookId` |
| 2 | `鉴权与参数校验` | `code` (v2) | 恒定时间校验 `x-researchflow-token`；SSRF loopback 白名单；校验全部参数与 `live` 必须 `confirmedLive===true`；输出白名单字段 |
| 3 | `是否通过校验` | `if` (v2.2) | `allowed === true` 进入编排；False 进入错误响应 |
| 4 | `返回鉴权或参数错误` | `respondToWebhook` (v1.5) | 按 `statusCode` 返回 401/400 JSON（仅 `accepted`/`errorCode`/`reason`） |
| 5 | `调用查询分析` | `httpRequest` (v4.2) | `POST {{ workbenchUrl }}/api/projects/{{ projectId }}/knowledge/query-analyze`，请求体 `query`/`requestId`/`useExpansion`，`retryOnFail: false`、`onError: continueRegularOutput`，超时 `30000` ms |
| 6 | `调用检索与重排序` | `httpRequest` (v4.2) | `POST {{ workbenchUrl }}/api/projects/{{ projectId }}/knowledge/search`，请求体 `query`/`topK`/`searchMode`/`rerankerMode`/`useExpansion`/`candidateK`，`retryOnFail: false`、`onError: continueRegularOutput`，超时 `60000` ms |
| 7 | `汇总候选ID与证据充分性判断` | `code` (v2) | 只抽取 `evidenceCount`/`chunkIds`/`topScore`/`insufficientHint`、固定错误码与非敏感阶段耗时；丢弃检索原文正文与未知字段；生成 `shouldAsk` |
| 8 | `是否调用回答生成` | `if` (v2.2) | `shouldAsk === true`（检索成功、有合法候选 chunkId、参数合法）进入回答调用；否则直达脱敏汇总构造拒答 |
| 9 | `调用 RAG 回答与引用核验` | `httpRequest` (v4.2) | `POST {{ workbenchUrl }}/api/projects/{{ projectId }}/knowledge/ask`，请求体 `query`/`topK`/`searchMode`/`rerankerMode`/`useExpansion`/`candidateK`/`answerMode`/`confirmedLive`/`responseStyle`，`retryOnFail: false`、`onError: continueRegularOutput`，超时 `120000` ms |
| 10 | `脱敏汇总与返回响应` | `code` (v2) | 处理回答/拒答/下游失败三种情况；白名单重建响应；输出 `httpStatus` 与 `response`；剥离原始引文长句、切片正文、未知字段、API Key 与环境变量 |
| 11 | `返回 RAG 查询响应` | `respondToWebhook` (v1.5) | 按 `$json.httpStatus` 返回最终脱敏 JSON（`$json.response`） |

所有 HTTP Request 节点统一携带请求头 `X-ResearchFlow-Token: ={{ $env.RESEARCHFLOW_WEBHOOK_TOKEN }}`，**不硬编码任何密钥**。

---

## 6. 为什么 n8n 不重复实现 RAG 算法

1. **单一事实来源**：查询理解（`query_understanding.py`）、检索与重排序（`retrieval.py` / `reranker.py`）、结构化回答与引用核验（`knowledge.py`）都在 Python 后端维护；若在 n8n Code 节点重写一份，任何阈值、术语库、切片/引句规则或提示词升级都会导致两套实现结果漂移。
2. **结果一致性**：纯 Python 路径与 n8n 编排路径最终调用同一组后端接口，因此 `insufficientEvidence`、`claims.supported`、数值核验、`rerankFallbackReason` 等判定口径完全一致。
3. **安全与隐私**：模型提示词、API Key、完整检索上下文和原文切片只在 Python 进程内流转；n8n 只传递 `projectId`/`requestId`/`chunkIds`/统计指标，降低凭据与私有全文进入 n8n 执行日志、导出历史的风险。
4. **可测试与可演进**：RAG 算法由 Python 单元测试、评测集与引用核验测试覆盖；n8n 工作流只负责鉴权、参数校验、调用顺序、分支与脱敏汇总，可用离线 Node 测试与真实导入测试验证。
5. **跨语言与评测闭环**：查询扩展术语库、可插拔重排序、跨语言证据充分性判断需要读取本地数据库与配置，放在 Python 侧才能复用同一套事务/缓存/模型调用与评测逻辑；n8n 节点不直连 SQLite、不调用模型。

---

## 7. 两条路径对比：纯 Python 本地问答路径 vs n8n 编排路径

| 维度 | 纯 Python 本地问答路径 | n8n 编排路径（`04-rag-query.json`） |
| --- | --- | --- |
| 调用方式 | 前端直接调用 `POST /api/projects/{id}/knowledge/ask`（或 `/knowledge/search`），由 `server.py` 同步执行 | 调用 `POST /webhook/researchflow-rag-query`，n8n 依次调用 `query-analyze` → `search` → 条件 `ask` 并脱敏返回 |
| 响应耗时 | **更低**：无 n8n 进程跳转、无多次 Webhook/HTTP 往返，直接进入 Python 检索与生成；`extractive` 模式通常最快 | **更高**：增加 n8n 调度与 1–3 次本机 HTTP 往返（典型多出数十至数百毫秒），`live` 模式主要耗时仍由模型生成决定 |
| 执行可靠性 | **更高**：单进程内同步异常直接映射为对应 HTTP 状态码；无外部中间件依赖 | **中**：依赖 n8n 已启动、工作流已发布且 `RESEARCHFLOW_WEBHOOK_TOKEN` 一致；n8n 未就绪时调用失败。内部 HTTP 已固定 `retryOnFail: false`，避免重复副作用，但单点不可用会返回明确错误 |
| 结果一致性 | 基准实现：直接返回后端完整字段（含 `quote` 原文引句、完整 citations、`stages`、`timingsMs`、`cacheHit` 等） | 与 Python 路径调用同一后端接口与参数，`insufficientEvidence`/`claims`/核验结果口径一致；但 n8n 汇总节点会白名单裁剪（不返回 `quote` 原文长句与 `textContent`），并新增 `200` 本地拒答与 `502` 错误包装 |
| 异常恢复能力 | **更高**：同步重试/降级/回退（如重排序降级 `fallbackReason`）全部由 Python 统一处理并经测试覆盖；失败可立即在请求响应中暴露 | **较弱**：n8n 不建立重试回环，后端失败时仅 `continueRegularOutput` 透传并由汇总节点返回固定 `errorCode`；n8n 崩溃/未发布需人工恢复后重新调用，排障需同时查看 n8n 执行记录与后端日志 |
| 日志与隐私暴露面 | 仅后端日志与响应；可控制原文引句仅在响应中返回 | 多一层 n8n 执行历史；节点输入输出经白名单裁剪后仍包含用户 `query` 与最终 `answer`/`claims`，但**不包含**切片正文、原始引文长句、API Key 与环境变量 |
| 适用场景 | 工作台日常问答、需要完整引用原文与最低延迟、或需要严格同步错误语义 | 需要独立编排、可观测的阶段拆分、与外部自动化/审计流程集成，或复用 n8n 的鉴权与执行记录能力 |

> **选型建议**：默认优先使用纯 Python 本地问答路径以保证最低延迟、最高可靠性与完整引用信息；仅在需要 n8n 流程编排、阶段耗时观测或跨系统自动化时使用本工作流。两条路径共享同一套 RAG 算法与阈值，不会因路径不同产生判定口径差异。

---

## 8. 隐私红线说明

- **禁止原文进入 n8n 执行日志**：
  - `汇总候选ID与证据充分性判断` 节点只新建白名单对象（`evidenceCount`/`chunkIds`/`topScore`/`insufficientHint`/固定错误码/阶段耗时/查询分析摘要），绝不透传 `chunks`、`textContent`、`quote` 或任何未知字段。
  - `脱敏汇总与返回响应` 节点同样新建白名单响应对象：`citations` 只保留引用元数据与核验布尔标记，丢弃 `quote` 原文长句、`textContent`、`snippet` 等；未知字段（包括 `apiKey`、`token`、`env` 等）一律不进入输出。
- **禁止密钥进入工作流**：工作流 JSON 只出现 `$env.RESEARCHFLOW_WEBHOOK_TOKEN` 表达式，不包含任何真实令牌、API Key、模型密钥、真实项目 ID 或 32 位 hex 默认值。
- **禁止模型密钥进入 n8n**：`live` 模式的模型调用由 Python 后端完成，n8n 只传 `answerMode: "live"` 与 `confirmedLive: true`，不接触 `DEEPSEEK_API_KEY` 等凭据。
- **SSRF 防护**：`workbenchUrl` 严格限定 `http://127.0.0.1:<port>` / `http://localhost:<port>`，端口范围 `1..65535`，拒绝 `https`、公网域名、`file://`、路径、查询串、片段、认证信息与 IPv6；HTTP 节点的 URL 只由已校验字段拼接。
- **最小输出**：鉴权/参数错误响应只包含 `accepted`/`errorCode`/`reason`，不回显期望令牌、提供令牌或请求正文；下游失败只返回固定 `errorCode`，不返回服务器原始异常文本。
- **日志留存**：`.n8n-runtime/` 与 `.n8n-data/` 应保持在 `.gitignore` 中；执行历史仅保留在隔离数据目录，不提交到版本库、不导出到公网。

---

## 9. 静态校验、离线逻辑测试与真实导入验证

```bash
# 校验工作流 JSON、鉴权/参数/SSRF/脱敏抽取与汇总逻辑（Node 离线执行真实 jsCode）及真实 n8n 导入
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_rag_workflow.py -v
```

测试覆盖：

- JSON 合法、固定 id `rfP25RagQuery004`、`active: false`、Webhook 路径/响应模式、全部中文节点命名、唯一节点 id、无悬空连线、全部功能节点可达、画布无重叠；
- 无硬编码令牌/API Key/私人路径/32 位 hex 字面量；所有 HTTP 节点 URL 仅由已校验表达式拼接，请求头令牌只读取 `$env.RESEARCHFLOW_WEBHOOK_TOKEN`；
- 三个 HTTP Request 节点均 `retryOnFail: false`、`onError: "continueRegularOutput"`，请求体包含契约要求的参数，不含 PDF/正文；
- 用 Node 离线运行真实 `jsCode`：
  - 鉴权恒定时间 XOR 比较与 401 原因码（含 `env_access_blocked`）、大小写不敏感请求头；
  - SSRF 白名单拦截（公网、https、file://、路径/查询串/认证信息/IPv6/非法端口）；
  - `projectId`/`requestId`/`query`/`topK`/`searchMode`/`rerankerMode`/`answerMode`/`useExpansion`/`candidateK`/`responseStyle` 校验与默认值；
  - `answerMode=live` 缺少或非 `true` 的 `confirmedLive` 返回 400；
  - 汇总节点只抽取 `evidenceCount`/`chunkIds`/`topScore`/`insufficientHint`，丢弃检索原文正文与未知敏感字段；
  - 脱敏汇总节点输出 `insufficientEvidence`/`citationCount`/`rejectedCitations`/`cacheHit`/`stages`/`timingsMs`，处理回答、本地拒答、检索失败、回答失败与畸形响应，且不泄露原文长句、API Key、令牌或环境变量；
- 本地存在 `.n8n-runtime/node_modules/.bin/n8n` 时，在临时隔离 `N8N_USER_FOLDER` 中执行真实 `import:workflow` 导入验证（不存在时跳过）。

---

## 10. 常见排查

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| `401` 且 `reason: "env_access_blocked"` | 启动 n8n 未设置 `N8N_BLOCK_ENV_ACCESS_IN_NODE=false` | 按第 2 节重新启动 n8n |
| `401` 且 `reason: "missing_server_token"` | `RESEARCHFLOW_WEBHOOK_TOKEN` 未注入 n8n 或为空 | 确认环境变量与 `.n8n-data/.webhook-token` 一致 |
| `401` 且 `reason: "invalid_token"` | 后端与 n8n 令牌不一致 | 统一读取同一份权限 `600` 的令牌文件并重启 n8n |
| `400` 且 `reason: "invalid_workbench_url"` | 传入了 https、公网域名、`file://`、尾斜杠、路径、查询串或非回环地址 | 仅传 `http://127.0.0.1:<port>` 或 `http://localhost:<port>` |
| `400` 且 `reason: "live_confirmation_required"` | `answerMode: "live"` 但未传 `confirmedLive: true` | 补充 `"confirmedLive": true`，或改用 `extractive` |
| `400` 且 `reason: "invalid_request_id"` | 缺失或包含不安全字符/超长 | 使用 `/^[A-Za-z0-9_-]{1,64}$/` 范围内的请求 ID |
| `400` 且 `reason: "invalid_query"` | query 缺失、空白或超过 1000 字符 | 传入非空且 ≤1000 字符的问题文本 |
| `502` 且 `errorCode: "SEARCH_REQUEST_FAILED"` | Python 工作台未启动/不可达、项目不存在或检索接口报错 | 确认本机工作台端口与 n8n 注入的 `workbenchUrl` 一致；查看后端日志 |
| `502` 且 `errorCode: "ASK_REQUEST_FAILED"` / `"INVALID_ASK_RESPONSE"` | 回答接口不可达、`live` 模型调用失败或返回非预期结构 | 查看后端日志与模型配置；n8n 不做自动重试，由调用方决定是否重试 |
| `200` 但 `insufficientEvidence: true` | 检索无候选切片（本地拒答），或后端证据判定不足 | 等待/重新建立知识库索引，或调整 `searchMode`/`rerankerMode`/问题表述 |
| Webhook 返回 404 | 工作流尚未发布/激活，或发布后未重启路由 | 执行 `publish:workflow --id=rfP25RagQuery004` 并重启 n8n，或 UI 激活 |
| 执行日志怀疑含敏感内容 | 有人违规修改了白名单输出或后端接口 | 核对 `汇总候选ID与证据充分性判断` 与 `脱敏汇总与返回响应` 的 jsCode 必须严格白名单构造输出；后端接口不得返回原始切片正文或凭据 |
