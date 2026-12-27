# ResearchFlow P3 系统架构说明

版本：`p3-v1` · 日期：`2026-12-23`

## 1. 总体架构图

```mermaid
flowchart LR
  subgraph UI["Web 科研工作台 (HTML/CSS/JS)"]
    P1["AI 初筛 / 智能检索 / 全文证据"]
    P2["AI 数据提取 (#ai-extraction)"]
    P3["多论文对比 (#paper-comparison)"]
    P4["研究证据分析 (#evidence-analysis)"]
  end

  subgraph N8N["本机 n8n 2.50.18 (ID-only 编排)"]
    W1["01 / 01b 初筛"]
    W2["02 检索"]
    W3["03 索引"]
    W4["04 RAG 问答"]
    W5["05 文献提取 (rfP3ExtractWf005)"]
    W6["06 多论文对比 (rfP3CompareWf006)"]
  end

  subgraph PY["Python 后端 (workbench/server.py)"]
    DOC["PyMuPDF 解析 & 切片"]
    RAG["MiniLM + BM25 + RRF + Reranker"]
    EXT["两阶段提取 (extraction.py)"]
    VAL["pint 单位换算 & 4 态可比性"]
    CMP["4 对比矩阵 & 3 层研究空白"]
    EXP["openpyxl / CSV BOM / Markdown"]
    LLM["DeepSeek-V4-Flash 适配器 (显式确认)"]
  end

  subgraph DB["本地持久化 (SQLite + 文件存储)"]
    T1["原有 projects / screening / extractions / meta"]
    T2["documents / pages / chunks / vectors"]
    T3["P3 增量 8 张表 (extraction_* / comparison_*)"]
  end

  UI --> PY
  PY -->|"X-ResearchFlow-Token"| N8N
  N8N -->|"ID-only 回调"| PY
  PY --> DB
  EXT -.->|"仅 Stage-1 召回片段"| LLM
  RAG -.->|"仅 Top-K 证据"| LLM
```

## 2. 关键模块边界

| 层 | 模块 | 核心职责 |
|---|---|---|
| 检索增强（P2.6） | `query_understanding.py`, `reranker.py`, `retrieval.py`, `knowledge.py` | 跨语言概念扩展、文档类型分类、多查询拆解、Target-Metric/Entity 拒答门禁、动态证据筛选、注入审计 |
| 提取模板与引擎（P3） | `extraction_schema.py`, `extraction.py`, `prompts/scientific_extraction_v1.txt` | `general_research_v1`（19 字段）+ `sensor_ml_v1`（35 字段），两阶段提取（绝不发送整篇 PDF），多实验拆分，五态缺失表达，提示词注入隔离 |
| 科学数值与可比性 | `unit_normalizer.py`, `scientific_values.py`, `comparability.py` | `pint 0.26.2` 单位换算，绝对温与温差严格区分，`%FS`/`%Reading`/`Pa` 安全防错规则，4 态可比性与 Meta 禁止项 |
| 对比、空白与导出 | `comparison.py`, `research_gap.py`, `export_utils.py` | `methods` / `performance` / `deployment` / `evidence` 4 矩阵、`rankingAllowed` 禁用不可比排名、A/B/C 三层研究局限/观察/假设、Excel/CSV/MD 导出与公式注入防护 |
| 存储与服务编排 | `extraction_store.py`, `server.py`, `start_researchflow.py` | 8 张 `project_id` 隔离 SQLite 表、文档哈希缓存、人工修改保护、过期标记、15 条 P3 路由、05/06 启动器注册 |
| 前端展示 | `workbench/dist/{schema.js,app.js,style.css}` | 3 个新页面、吸顶首列/表头矩阵、原页证据抽屉、纯 CSS/SVG 真实数据图表与热力图、420px 零横向溢出 |
| 自动化工作流 | `workflows/05-paper-extraction.json`, `workflows/06-paper-comparison.json` | 全中文节点、ID-only 载荷、恒定时间令牌鉴权、`retryOnFail: false`、局部失败恢复 |

## 3. 安全与数据治理红线

1. **项目隔离**：所有 SQLite 查询、缓存键、API、导出与 n8n 回调强制校验 `projectId`；跨项目访问返回 `404`/`403`。
2. **人工优先**：自动提取 `verificationStatus` 恒为 `pending`；重跑提取严禁覆盖 `accepted`/`modified`/`rejected`/`disputed` 记录；禁止模型直接修改 `project["extractions"]` 的 `verified` 字段。
3. **两阶段与隐私**：外部 `DeepSeek-V4-Flash` 仅在 `confirmedLive=true` 时接收 Stage-1 召回的精简证据块，绝不发送完整 PDF 或私人研究资料；n8n 日志只含 ID 与精简计数，不含全文或 API Key。
4. **统计严谨**：严禁将 `not_reported` 写成 `0`；严禁从 `RMSE` 推导标准误 `SE`；严禁将不可比指标直接排名或送入 Meta 分析。原有 `meta.py` / `fit_meta.R` 保持零改动。
