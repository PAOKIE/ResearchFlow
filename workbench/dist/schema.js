export const icons = {
  logo: '<path d="M12 2v20M2 12h20M5 5l14 14M19 5 5 19"/>',
  home: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  plan: '<path d="M8 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2h-3"/><rect x="8" y="2" width="8" height="5" rx="1"/><path d="M8 12h8M8 16h6"/>',
  book: '<path d="M12 6a7 7 0 0 0-5-2H3v15h4a7 7 0 0 1 5 2 7 7 0 0 1 5-2h4V4h-4a7 7 0 0 0-5 2v15"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  filter: '<path d="M3 4h18l-7 8v7l-4 2v-9z"/>',
  review: '<path d="M4 5h16M4 12h7M4 19h5m4-2 3 3 5-7"/>',
  extract: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18m-12 0v11m-6-5h18"/>',
  shield: '<path d="M12 21s7-3 7-9V5l-7-3-7 3v7c0 6 7 9 7 9Z"/><path d="m9 12 2 2 4-4"/>',
  chart: '<path d="M4 18h16M6 13v-3m4 3V6m4 7V8m4 5V4"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  chevron: '<path d="m6 9 6 6 6-6"/>',
  right: '<path d="m9 6 6 6-6 6"/>',
  export: '<path d="M12 3v12m-4-4 4 4 4-4M4 16v4h16v-4"/>',
  upload: '<path d="M12 16V4m-4 4 4-4 4 4M4 16v4h16v-4"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  edit: '<path d="m15 5 4 4M4 20l4-1 12-12-4-4L4 15z"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  panel: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
  help: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 0 1 5 .5c0 2-2.5 2-2.5 4m0 3h.01"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  flow: '<rect x="3" y="3" width="7" height="6" rx="1.5"/><rect x="14" y="3" width="7" height="6" rx="1.5"/><rect x="8.5" y="15" width="7" height="6" rx="1.5"/><path d="M6.5 9v3h11V9M12 12v3"/>',
  compare: '<path d="M4 5h7v14H4zM13 5h7v14h-7"/><path d="M7 9v6M17 9v6"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 13 9 5 9-5"/>',
  warn: '<path d="M12 4 2.5 20h19L12 4Z"/><path d="M12 10v4m0 3h.01"/>',
  sort: '<path d="M7 4v16m0 0-3-3m3 3 3-3M14 6h7M14 12h5M14 18h3"/>',
};

export function icon(name, size = 20) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons[name] || icons.folder}</svg>`;
}

const field = (key, label, type = "text", options = {}) => ({ key, label, type, ...options });
export const decision = ["纳入", "排除", "待定"];
const measures = ["MD", "SMD", "RD", "RR", "OR", "HR"];
export const stages = {
  plan: { title: "研究方案", icon: "plan", color: "purple", description: "明确研究问题、纳排标准与分析计划。", short: "问题与方案" },
  evidence: { title: "开题证据", icon: "book", color: "blue", description: "整理核心论文，记录关键发现与原文出处。", short: "领域与证据" },
  searches: { title: "检索追踪", icon: "search", color: "green", description: "记录可重复的检索式、来源批次和文献提醒。", short: "检索与追踪" },
  "smart-search": { title: "智能检索", icon: "search", color: "green", description: "从研究问题生成中英文检索策略，检索 OpenAlex、Crossref 与本地 RIS 并确认导入。", short: "策略与导入" },
  screening: { title: "筛选台账", icon: "filter", color: "orange", description: "从题名摘要走到全文复筛，保留纳排和分歧记录。", short: "初筛与复筛" },
  "ai-screening": { title: "AI 初筛", icon: "review", color: "purple", description: "一键触发本机 n8n 工作流完成首轮 AI 初筛，并在这里人工复核。", short: "一键初筛与复核" },
  knowledge: { title: "全文证据", icon: "book", color: "blue", description: "上传并解析 PDF 全文，构建项目独立向量知识库，执行带物理页码溯源的证据问答。", short: "PDF 与问答" },
  workflow: { title: "科研工作流", icon: "flow", color: "purple", description: "查看本机 n8n 工作流状态与真实执行节点。" },
  extractions: { title: "数据提取", icon: "extract", color: "purple", description: "按研究、结局与时间点核对数据，记录原文位置。", short: "提取与核对" },
  bias: { title: "偏倚评估", icon: "shield", color: "blue", description: "按研究设计记录独立评估的依据与共识。", short: "判断与依据" },
  meta: { title: "Meta 分析", icon: "chart", color: "green", description: "校验可合并的数据，运行模型并查看森林图。", short: "合并与结果" },
  "ai-extraction": { title: "AI 数据提取", icon: "extract", color: "purple", description: "按模板从已索引 PDF 提取结构化实验数据，所有字段默认待人工复核。", short: "自动提取与复核" },
  "paper-comparison": { title: "多论文对比", icon: "compare", color: "blue", description: "跨论文对比研究方法、实验性能与工程部署，显式标注不可比指标。", short: "横向对比" },
  "evidence-analysis": { title: "研究证据分析", icon: "layers", color: "green", description: "基于已提取与对比结果绘制分布图，并分层列出局限、观察与待验证假设。", short: "图表与证据分层" },
};

/* ---------- P3：AI 数据提取 / 多论文对比 / 研究证据分析 共享契约 ---------- */

/* 提取模板：仅作为请求参数发给后端，字段分组由后端按模板返回，前端不伪造任何字段。 */
export const extractionTemplates = [
  { key: "sensor_ml_v1", label: "传感器领域模板 sensor_ml_v1", note: "面向传感器与机器学习补偿实验，含器件、量程、标定与误差指标分组。" },
  { key: "general_research_v1", label: "通用科研模板 general_research_v1", note: "面向一般对照研究，含设计、人群、干预、结局与时间点分组。" },
];

/* 模式：rule 为本地规则（0 外部调用），mock 为离线模拟，live 必须显式确认发送范围。 */
export const extractionModes = [
  { key: "rule", label: "本地规则 rule（0 外部调用）", tone: "good" },
  { key: "mock", label: "离线模拟 mock（结果标注为模拟）", tone: "warn" },
  { key: "live", label: "真实模型 live（需确认数据范围）", tone: "info" },
];

/* 5 态缺失表达：禁止把未报告写成 0。 */
export const fieldStatusMeta = {
  reported: { label: "已报告", tone: "good" },
  not_reported: { label: "未报告", tone: "muted" },
  uncertain: { label: "不确定", tone: "warn" },
  conflicting: { label: "有冲突", tone: "bad" },
  not_applicable: { label: "不适用", tone: "info" },
};

/* 4 态可比性。 */
export const comparabilityMeta = {
  comparable: { label: "可比", tone: "good" },
  partially_comparable: { label: "部分可比", tone: "warn" },
  not_comparable: { label: "不可比", tone: "bad" },
  insufficient_information: { label: "信息不足", tone: "muted" },
};

export const reviewStatusMeta = {
  pending: { label: "待复核", tone: "warn" },
  accepted: { label: "已采纳", tone: "good" },
  modified: { label: "已修改", tone: "info" },
  rejected: { label: "已驳回", tone: "bad" },
  conflicted: { label: "有分歧", tone: "bad" },
};

/* 人工复核动作：与 POST /api/extraction/fields/{id}/review 的 action 枚举一一对应。 */
export const reviewActions = [
  { key: "accept", label: "采纳" },
  { key: "modify", label: "修改数值或单位" },
  { key: "reject", label: "驳回" },
  { key: "conflict", label: "标记有分歧" },
];

export const extractionSourceMeta = {
  rule: { label: "本地规则", tone: "good" },
  mock: { label: "模拟", tone: "warn" },
  live: { label: "真实模型", tone: "info" },
  manual: { label: "人工录入", tone: "info" },
  import: { label: "导入", tone: "info" },
};

export const jobStatusMeta = {
  queued: { label: "排队中", tone: "warn" },
  running: { label: "运行中", tone: "warn" },
  completed: { label: "已完成", tone: "good" },
  partial: { label: "部分成功", tone: "warn" },
  failed: { label: "已失败", tone: "bad" },
  cancelled: { label: "已取消", tone: "info" },
};

/* 多论文对比的 4 个矩阵标签页。 */
export const comparisonTabs = [
  { key: "methods", label: "研究方法" },
  { key: "performance", label: "实验性能" },
  { key: "deployment", label: "工程部署" },
  { key: "evidence", label: "研究证据" },
];

export const exportFormats = [
  { key: "xlsx", label: "Excel (.xlsx)", extension: "xlsx", mime: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" },
  { key: "csv", label: "CSV (.csv)", extension: "csv", mime: "text/csv;charset=utf-8" },
  { key: "markdown", label: "Markdown (.md)", extension: "md", mime: "text/markdown;charset=utf-8" },
];

/* 研究证据覆盖矩阵的固定维度（仅作为展示轴标签，是否覆盖完全由后端返回数据决定）。 */
export const evidenceCoverageAxes = [
  { key: "bench", label: "台架实验" },
  { key: "independentTest", label: "独立测试集" },
  { key: "crossDevice", label: "跨器件验证" },
  { key: "crossTime", label: "跨时间验证" },
  { key: "drift", label: "漂移评估" },
  { key: "referenceCost", label: "参考开销" },
];


/* ---------- P4：Zotero 联动与全文自动获取 共享契约 ---------- */

/* Zotero 三个独立状态：服务 / 读取权限 / 写入授权，绝不合并成一个「已连接」。 */
export const zoteroServiceMeta = {
  online: { label: "在线", tone: "good" },
  offline: { label: "离线", tone: "bad" },
  unknown: { label: "未检测", tone: "muted" },
};
export const zoteroReadMeta = {
  allowed: { label: "已允许", tone: "good" },
  forbidden: { label: "403 · 需在 Zotero 高级设置开启本地通信", tone: "bad" },
  unknown: { label: "未检测", tone: "muted" },
};
export const zoteroWriteMeta = {
  none: { label: "未授权", tone: "muted" },
  once: { label: "单次授权", tone: "info" },
  persistent: { label: "持久授权", tone: "good" },
  denied: { label: "已拒绝", tone: "bad" },
  expired: { label: "已过期", tone: "warn" },
};

/* 文档来源：只用于展示，后端返回什么就显示什么。 */
export const fulltextSourceMeta = {
  local_upload: { label: "本地上传", tone: "" },
  zotero_reuse: { label: "Zotero 复用", tone: "info" },
  oa_download: { label: "OA 下载", tone: "good" },
  manual: { label: "手工补传", tone: "info" },
};

/* 匹配依据：绑定键 / DOI / 题名年份 / 无可靠标识。 */
export const matchBasisMeta = {
  binding_key: { label: "绑定键", tone: "good" },
  doi: { label: "DOI", tone: "good" },
  title_year: { label: "题名年份", tone: "warn" },
  none: { label: "无可靠标识", tone: "bad" },
};

/* 批次任务的五个独立状态列：下载 / 入库 / 关联 / 索引 / 写回，分开显示，绝不合并。 */
export const fulltextStageColumns = [
  { key: "download", label: "下载状态" },
  { key: "ingest", label: "入库状态" },
  { key: "link", label: "关联状态" },
  { key: "index", label: "索引状态" },
  { key: "writeback", label: "写回状态" },
];
export const fulltextStageMeta = {
  pending: { label: "待处理", tone: "muted" },
  running: { label: "进行中", tone: "warn" },
  success: { label: "成功", tone: "good" },
  failed: { label: "失败", tone: "bad" },
  skipped: { label: "已跳过", tone: "info" },
  manual: { label: "待人工获取", tone: "warn" },
  not_applicable: { label: "不适用", tone: "muted" },
};

/* 定时同步周期：仅作为请求参数，具体调度由后端与 n8n 决定。 */
export const syncIntervalOptions = [
  { key: "hourly", label: "每小时" },
  { key: "daily", label: "每天" },
  { key: "weekly", label: "每周" },
];

export const planGroups = [
  { title: "研究问题", intro: "先从一句可回答的问题开始，再明确研究对象和比较范围。", fields: [
    field("title", "项目名称", "text", { required: true, maxlength: 120 }),
    field("registration", "方案版本与注册链接", "text", { placeholder: "例如 v1.0 · PROSPERO 或 OSF" }),
    field("question", "要回答的研究问题", "area", { wide: true, placeholder: "例如 在成年人中，干预 A 相较通常照护能否改善 12 周评分？" }),
    field("population", "人群或研究对象"), field("intervention", "干预、暴露或核心概念"),
    field("comparison", "比较组"), field("outcomes", "主要结局与时间点"),
  ] },
  { title: "检索与纳排", intro: "用种子文献验证检索式，并把纳排标准写成可独立判断的条目。", fields: [
    field("databases", "数据库与其他来源", "area"), field("terms", "主题词、同义词和缩写", "area"),
    field("seeds", "已知相关论文", "area"), field("alerts", "主题检索与被引提醒", "area"),
    field("include", "研究设计与纳入条件", "area"), field("exclude", "排除条件", "area"),
  ] },
  { title: "评审与分析", intro: "在正式筛选前约定复核方式，并预先确定分析组。", fields: [
    field("reviewers", "评审者、核对和分歧处理", "area"), field("biasTool", "偏倚风险评估工具", "area"),
    field("effects", "效应量、方向与合并条件", "area"), field("model", "模型、区间与敏感性分析", "area"),
    field("ai", "AI 工具及人工核验记录", "area"), field("changes", "方案变更与理由", "area"),
  ] },
];

export const tables = {
  evidence: {
    singular: "证据记录", add: "添加论文", empty: "还没有论文记录", lead: "从几篇核心论文开始，记录它们回答的问题和各自的结论。",
    fields: [field("title", "论文标题", "text", {required:true,wide:true}), field("identifier", "DOI、PMID 或链接"), field("year", "年份"), field("discovered", "发现入口"), field("design", "研究设计"), field("population", "研究对象"), field("comparison", "干预、暴露或比较"), field("outcome", "结局与随访"), field("findings", "主要发现", "area", {wide:true}), field("limits", "局限或分歧", "area"), field("source", "原文位置"), field("openQuestion", "待验证的问题", "area", {wide:true})],
    columns: [["title", "论文", "identifier"], ["year", "年份"], ["design", "研究设计"], ["findings", "主要发现"], ["source", "原文位置"]],
    prompt: "仅根据提供的全文，逐篇列出研究问题、人群、干预或暴露、比较组、研究设计、主要结局与随访、主要发现和作者承认的局限。每个关键发现附原文与页码或图表号。缺失信息标为『未报告』，无法辨认的全文标为『无法核实』。说明不同论文的结论是否一致，以及样本和方法能解释哪些分歧。",
    resources: [["打开 ResearchRabbit", "https://www.researchrabbit.ai/"], ["打开 Gemini Notebook", "https://notebook.google.com/"]],
  },
  searches: {
    singular: "检索记录", add: "记录检索", empty: "还没有检索批次", lead: "记下数据库、检索式和命中数，便于重跑和更新综述。",
    fields: [field("batchId", "检索批次 ID", "text", {required:true}), field("database", "数据库或来源", "text", {required:true}), field("platform", "检索平台"), field("date", "检索日期", "date"), field("query", "完整检索式", "area", {wide:true}), field("limits", "限制与筛选器"), field("hits", "命中数", "count"), field("export", "原始导出文件名"), field("operator", "操作者"), field("alert", "追踪提醒链接或说明", "area", {wide:true})],
    columns: [["database", "数据库或来源", "batchId"], ["date", "检索日期"], ["query", "检索式"], ["hits", "命中数"], ["export", "原始导出"]],
    resources: [["Google Scholar 提醒指南", "https://scholar.google.com/intl/en/scholar/help.html"], ["PRISMA-S 检索报告", "https://doi.org/10.1186/s13643-020-01542-z"]],
  },
  screening: {
    singular: "筛选记录", add: "添加筛选记录", empty: "还没有待筛文献", lead: "导入数据库或 Zotero 导出的 RIS 文件，也可以手动添加。",
    fields: [field("title", "报告标题", "text", {required:true,wide:true}), field("reportId", "报告 ID", "text", {required:true}), field("studyId", "研究 ID", "text", {help:"同一研究的多篇报告使用相同研究 ID。"}), field("identifier", "DOI 或链接"), field("year", "年份"), field("batch", "来源批次 ID"), field("retrieval", "全文获取", "select", {choices:["已获取", "未获取", "待获取"]}), field("abstractText", "标题摘要", "area", {wide:true}), field("abstract1", "摘要评审 1", "select", {choices:decision}), field("abstract2", "摘要评审 2", "select", {choices:decision}), field("abstractDecision", "摘要决定", "select", {choices:decision,help:"摘要纳入表示进入全文复筛。"}), field("full1", "全文评审 1", "select", {choices:decision}), field("full2", "全文评审 2", "select", {choices:decision}), field("fullDecision", "全文决定", "select", {choices:decision}), field("reason", "全文排除理由"), field("notes", "仲裁者或说明", "area", {wide:true})],
    columns: [["title", "报告", "reportId"], ["studyId", "研究 ID"], ["batch", "来源批次"], ["abstractDecision", "摘要决定"], ["fullDecision", "全文决定"], ["reason", "排除理由"]],
    resources: [["ASReview", "https://github.com/asreview/asreview"], ["Covidence", "https://www.covidence.org/"], ["Cochrane 筛选规范", "https://www.cochrane.org/authors/handbooks-and-manuals/handbook/current/chapter-04"]],
  },
  extractions: {
    singular: "提取记录", add: "添加提取记录", empty: "还没有结局数据", lead: "可以从已纳入的报告带入研究 ID，再录入原值和出处。",
    fields: [field("studyId", "研究 ID", "text", {required:true}), field("reportId", "报告 ID", "text", {required:true}), field("comparison", "比较", "text", {required:true}), field("outcome", "结局", "text", {required:true}), field("timepoint", "时间点", "text", {required:true}), field("source", "原文页码、表号或图号"), field("raw", "原始数值、单位及原文片段", "area", {wide:true,placeholder:"例如 比较组 n=42，干预组 n=41，见表 2。"}), field("measure", "合并效应量", "select", {choices:measures}), field("yi", "模型尺度上的效应估计", "number"), field("sei", "同一尺度上的标准误", "number"), field("verified", "复核状态", "select", {choices:["待复核", "已复核", "有分歧"]}), field("reviewer", "复核者"), field("notes", "换算方法、效应方向或备注", "area", {wide:true})],
    columns: [["outcome", "结局", "studyId"], ["comparison", "比较"], ["timepoint", "时间点"], ["source", "原文位置"], ["verified", "复核状态"], ["reviewer", "复核者"]],
    prompt: "针对指定结局、比较和时间点提取每组实际分析人数、原值、单位和不确定性。区分调整估计与未调整估计，记录效应方向、原文引句及页码或表号。缺失标为『未报告』，保持原尺度与原精度供人工核对。",
    resources: [["Elicit 提取说明", "https://support.elicit.com/en/articles/14759154-systematic-reviews-in-elicit"]],
  },
  bias: {
    singular: "偏倚记录", add: "添加偏倚记录", empty: "还没有偏倚评估", lead: "按研究设计选择工具，保留域级判断、出处和评审者。",
    fields: [field("studyId", "研究 ID", "text", {required:true}), field("reportId", "报告 ID"), field("outcome", "结局和时间点"), field("tool", "工具与版本", "text", {required:true}), field("domain", "偏倚域", "text", {required:true}), field("judgement", "判断", "text", {required:true}), field("source", "依据与原文位置", "area", {wide:true}), field("reviewer", "评估者"), field("consensus", "共识或仲裁")],
    columns: [["studyId", "研究 ID", "outcome"], ["tool", "工具"], ["domain", "偏倚域"], ["judgement", "判断"], ["reviewer", "评估者"]],
    resources: [["Cochrane 偏倚评估", "https://www.cochrane.org/authors/handbooks-and-manuals/handbook/current/chapter-07"]],
  },
  meta: {
    singular: "效应量", add: "添加效应量", empty: "还没有分析输入", lead: "从已复核的提取记录带入效应量，也可录入或导入 CSV。",
    fields: [field("analysis_id", "分析组 ID", "text", {required:true,placeholder:"例如 primary"}), field("study_id", "研究 ID", "text", {required:true}), field("study_label", "研究简称"), field("comparison", "比较", "text", {required:true}), field("outcome", "结局", "text", {required:true}), field("timepoint", "时间点或窗口", "text", {required:true}), field("measure", "效应量", "select", {choices:measures,required:true}), field("yi", "效应估计 yi", "number", {required:true,help:"RR、OR、HR 填自然对数。"}), field("sei", "标准误 sei", "number", {required:true,help:"与 yi 同尺度且大于零。"}), field("source", "报告 ID 与原文位置", "text", {required:true}), field("verified", "人工复核", "select", {choices:[["yes","已复核"],["no","待复核"]],required:true}), field("notes", "换算及方向说明", "area", {wide:true})],
    columns: [["study_id", "研究", "study_label"], ["analysis_id", "分析组"], ["outcome", "结局"], ["measure", "效应量"], ["yi", "效应估计"], ["sei", "标准误"], ["verified", "复核"]],
  },
};

export const metaColumns = tables.meta.fields.map(({key}) => key);

export function demoProject() {
  const rows = ["甲", "乙", "丙"].map((label, index) => ({ label, study: `S00${index + 1}`, report: `R000${index + 1}`, yi: ["0", "0.2", "0.4"][index] }));
  const comparison = "干预 A vs 通常照护";
  const outcome = "模拟评分";
  const timepoint = "12 周";
  return {
    title: "成年人干预效果综述", demo: true,
    plan: { question:"成年人接受干预 A 后，12 周评分是否改善？", population:"成年人", intervention:"干预 A", comparison:"通常照护", outcomes:"12 周模拟评分", include:"平行组随机试验。", databases:"示例数据库，所有记录均为模拟。", model:"共同效应模型用于演示，正式分析按研究方案选择。" },
    evidence: rows.map(({label}, index) => ({ id:`e${index}`, title:`干预 A 对成年人评分的影响 · 模拟研究${label}`, year:String(2023 + index), design:"随机试验", findings:"记录样本和量表差异。", source:"模拟报告表 1" })),
    searches: [{ id:"search1", batchId:"B001", database:"示例数据库", platform:"演示", date:"2026-11-25", query:"干预 A AND 成年人", hits:"3" }],
    screening: rows.map(({label,study,report}, index) => ({ id:`s${index}`, title:`干预 A 对成年人评分的影响 · 模拟研究${label}`, studyId:study, reportId:report, batch:"B001", retrieval:"已获取", abstract1:"纳入", abstract2:"纳入", abstractDecision:"纳入", full1:"纳入", full2:"纳入", fullDecision:"纳入" })),
    extractions: rows.map(({study,report,yi}, index) => ({ id:`x${index}`, studyId:study, reportId:report, comparison, outcome, timepoint, source:"表 1", measure:"MD", yi, sei:"0.2", verified:"已复核", reviewer:"模拟评审" })),
    bias: [{id:"b1", studyId:"S001", outcome:"12 周模拟评分", tool:"RoB 2", domain:"随机化过程", judgement:"低风险", source:"模拟数据"}],
    meta: rows.map(({label,study,report,yi}, index) => ({ id:`m${index}`, analysis_id:"demo-md", study_id:study, study_label:`模拟研究${label}`, comparison, outcome, timepoint, measure:"MD", yi, sei:"0.2", source:`${report} 表 1`, verified:"yes", notes:"模拟数据" })),
  };
}
