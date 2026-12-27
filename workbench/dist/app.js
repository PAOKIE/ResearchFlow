import { comparabilityMeta, comparisonTabs, decision, demoProject, evidenceCoverageAxes, exportFormats, extractionModes, extractionSourceMeta, extractionTemplates, fieldStatusMeta, fulltextSourceMeta, fulltextStageColumns, fulltextStageMeta, icon, jobStatusMeta, matchBasisMeta, metaColumns, planGroups, reviewActions, reviewStatusMeta, stages, syncIntervalOptions, tables, zoteroReadMeta, zoteroServiceMeta, zoteroWriteMeta } from "./schema.js";

const app = document.getElementById("app");
const dialog = document.getElementById("dialog");
const toast = document.getElementById("toast");
const storageKey = "research-workbench-project";
const sections = Object.keys(tables);
const pageSize = 30;
const state = { project: null, projects: [], view: "overview", search: "", filter: "", page: 0, planDirty: false, saving: false, runtime: null, running: false, analysis: null, message: null };
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const btn = (label, action, glyph = "", variant = "", extra = "") => `<button type="button" class="btn ${variant}" data-action="${action}" ${extra}>${glyph ? icon(glyph, 17) : ""}${esc(label)}</button>`;
const tile = (glyph, color) => `<span class="icon-tile ${color}">${icon(glyph, 19)}</span>`;
const emptyProject = (title) => ({ title, plan: {}, ...Object.fromEntries(sections.map(key => [key, []])) });

async function request(url, method = "GET", data, signal) {
  let response;
  try {
    response = await fetch(url, { method, signal, ...(data ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) } : {}) });
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    const failure = new Error("无法连接本机服务，请确认工作台仍在运行后重试。");
    failure.status = 0;
    throw failure;
  }
  if (!response.ok) {
    const result = await response.json().catch(() => null);
    const error = new Error(result?.error || "本地服务请求失败。");
    error.status = response.status;
    error.code = result?.code;
    throw error;
  }
  const result = await response.json();
  return result;
}

let toastTimer;
function notify(message, error = false) {
  toast.hidden = false;
  toast.className = error ? "error" : "";
  toast.textContent = message;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, error ? 7200 : 3500);
}

function formattedDate(date) {
  if (!date || Number.isNaN(Date.parse(date))) return "";
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(date));
}

function currentRoute() {
  const route = location.hash.slice(1);
  return Object.hasOwn(stages, route) ? route : "overview";
}

function allowNavigation() {
  if (state.saving) { notify("正在保存，请稍等。"); return false; }
  return !state.planDirty || window.confirm("研究方案有未保存的更改。离开此页？");
}

function setView(view) {
  if (view === state.view) return;
  if (!allowNavigation()) return;
  state.planDirty = false;
  location.hash = view;
}

async function updateRuntime() {
  try {
    state.runtime = await request("/api/meta/runtime");
  } catch (error) {
    state.runtime = { ready: false, message: error.message };
  }
  if (state.view === "meta") updateRunnerStatus();
}

let projectSwitch = 0;
async function switchProject(target, show = "overview") {
  const token = ++projectSwitch;
  unmountScreening();
  /* 立即清空知识库状态并作废全部在途请求令牌，绝不让上一项目的文档/答案写入新项目。 */
  resetKnowledge();
  /* P3 三个页面同样按项目隔离：切项目时立刻作废全部在途请求与已选状态。 */
  resetExtraction();
  resetComparison();
  resetEvidenceAnalysis();
  /* P4 同样按项目隔离：Zotero 绑定、预览、勾选、批次与轮询令牌全部立即作废。 */
  resetP4();
  const main = app.querySelector(".main");
  main.inert = true;
  try {
    const [project, projects] = await Promise.all([
      typeof target === "string" ? request(`/api/projects/${encodeURIComponent(target)}`) : target,
      request("/api/projects"),
    ]);
    if (token !== projectSwitch) return;
    if (typeof target === "string" && project.id !== target) throw new Error("项目 ID 不匹配，请重新选择。");
    Object.assign(state, { project, projects, planDirty: false, search: "", filter: "", page: 0, analysis: null, message: null });
    resetScreening();
    resetSmartSearch();
    resetKnowledge();
    resetP4();
    localStorage.setItem(storageKey, project.id);
    if (state.view !== show) setView(show);
    else render();
  } catch (error) {
    if (token !== projectSwitch) return;
    if (state.view === "ai-screening" || state.view === "knowledge") render();
    throw error;
  } finally {
    if (token === projectSwitch) main.inert = false;
  }
}

async function save(changes, feedback = "已保存到本机", expectedRevision = state.project.revision, expectedProjectId = state.project.id) {
  if (state.saving) throw new Error("项目正在保存，请稍等。");
  if (state.project.id !== expectedProjectId) throw new Error("当前项目已切换，请重新打开该记录后再保存。");
  state.saving = true;
  try {
    const project = { ...state.project, ...changes, revision: expectedRevision };
    state.project = await request(`/api/projects/${project.id}`, "PUT", project);
    const index = state.projects.findIndex(entry => entry.id === project.id);
    if (index >= 0) state.projects[index] = { id: project.id, title: state.project.title, updated: state.project.updated };
    state.planDirty = false;
    /* 台账变化后旧勾选与旧预检不再可信：勾选必须重新确认，匹配与批次预检必须重新拉取。 */
    if (changes && Array.isArray(changes.screening)) {
      p4PruneSelection();
      p4InvalidatePreviews();
      p4.importPreview = null;
      p4.importSelection = new Set();
      p4RenderAll();
    }
    if (feedback) notify(feedback);
  } finally {
    state.saving = false;
  }
}

function sidebar() {
  const nav = (key, title, glyph) => `<a href="#${key}" data-view="${key}" ${state.view === key ? 'aria-current="page"' : ""}>${icon(glyph, 18)}${esc(title)}</a>`;
  const items = (keys) => keys.map(key => nav(key, stages[key].title, stages[key].icon)).join("");
  const options = state.projects.map(({id, title}) => `<option value="${esc(id)}" ${id === state.project.id ? "selected" : ""}>${esc(title)}</option>`).join("");
  return `<aside class="sidebar" id="sidebar">
    <a class="brand" href="#overview" data-view="overview"><span class="brand-mark">${icon("logo", 20)}</span><span class="brand-name">科研工作台</span></a>
    ${btn("", "close-menu", "close", "square sidebar-close", 'aria-label="关闭导航"')}
    <div class="project-picker"><label for="project-choice">当前项目</label><select id="project-choice">${options}<option value="new">＋ 新建项目</option><option value="restore">导入项目备份</option></select>${icon("chevron", 15)}</div>
    <nav class="nav" aria-label="研究流程">
      ${nav("overview", "项目总览", "home")}
      <div class="nav-label">开题与文献</div>${items(["plan", "evidence", "searches", "smart-search"])}
      <div class="nav-label">系统综述</div>${items(["screening", "ai-screening", "knowledge", "workflow", "extractions", "bias", "meta"])}
      <div class="nav-label">证据提取与对比</div>${items(["ai-extraction", "paper-comparison", "evidence-analysis"])}
    </nav>
    <div class="sidebar-bottom"><button type="button" class="side-help" data-action="help">${icon("help", 18)}使用指南</button><p class="local-state"><span></span>项目保存在本机</p></div>
  </aside>`;
}

function topbar() {
  const title = stages[state.view]?.title || "项目总览";
  return `<header class="topbar">
    <div class="breadcrumb">${btn("", "toggle-menu", "panel", "square mobile-menu", 'aria-label="展开导航" aria-controls="sidebar" aria-expanded="false"')}<span>我的项目</span>${icon("right", 15)}<span class="current">${esc(title)}</span></div>
    <div class="top-actions">${btn("备份项目", "backup", "export", "optional")}${btn("新建项目", "new-project", "plus", "primary")}</div>
  </header>`;
}

function stageRow(key, count) {
  const stage = stages[key];
  let text = count ? `${count} 条记录` : "待添加";
  if (key === "plan") text = count ? "问题已填写" : "待填写";
  if (key === "smart-search") text = smartSearch.activeRun ? `${smartSearch.activeRun.candidates.length} 条候选` : "策略与导入";
  if (key === "knowledge") text = knowledge.docsLoaded ? `PDF ${knowledge.documents.length} 篇` : "PDF 与问答";
  if (key === "meta" && state.project.runs.length) text = `${state.project.runs.length} 次运行`;
  return `<button class="stage-row" type="button" data-view="${key}">${tile(stage.icon, stage.color)}<span class="stage-text"><strong>${stage.title}</strong><span class="detail">${stage.description}</span></span><span class="tag ${count ? "good" : ""}">${esc(text)}</span>${icon("right", 15)}</button>`;
}

function overview() {
  const p = state.project;
  const pending = p.screening.filter(isPending).length;
  const included = new Set(p.screening.filter(row => row.fullDecision === "纳入" && row.studyId).map(row => row.studyId)).size;
  const verified = p.extractions.filter(row => row.verified === "已复核").length;
  const metrics = [["evidence", p.evidence.length, "开题论文"], ["screening", pending, "待筛报告"], ["screening", included, "已纳入研究"], ["extractions", verified, "已复核结局"]];
  return `<section class="hero">
    <div class="hero-content"><div class="hero-kicker">${icon("folder", 16)}研究项目 ${p.demo ? '<span class="tag demo">模拟数据</span>' : ""}</div><h1>${esc(p.title)}</h1>
    <p class="deck">${p.plan.question ? esc(p.plan.question) : "先写下要回答的问题，再收集核心论文和记录检索。"}</p>
    <div class="actions"><button type="button" class="btn primary" data-view="${p.plan.question ? "evidence" : "plan"}">${icon(p.plan.question ? "book" : "edit", 17)}${p.plan.question ? "查看开题证据" : "填写研究方案"}</button>${p.demo ? "" : btn("打开示例", "demo", "", "soft")}</div></div>
    <div class="hero-art" aria-hidden="true"><div class="hero-orbit"></div><div class="hero-sheets"><div class="hero-paper back"></div><div class="hero-paper"><span class="paper-icon">${icon("book", 18)}</span><i></i><i></i><i></i></div></div><span class="hero-accent">${icon("check", 23)}</span><span class="hero-star">${icon("logo", 20)}</span><span class="hero-star small">${icon("logo", 13)}</span></div>
  </section>
  <div class="section-title"><h2>项目概览</h2>${formattedDate(p.updated) ? `<p>更新于 ${esc(formattedDate(p.updated))}</p>` : ""}</div>
  <div class="metrics">${metrics.map(([key, count, label], index) => `<button type="button" class="metric" data-view="${key}" ${index === 1 ? 'data-filter="pending"' : index === 2 ? 'data-filter="included"' : index === 3 ? 'data-filter="verified"' : ""}>${tile(index === 2 ? "check" : stages[key].icon, ["purple", "orange", "green", "blue"][index])}<span><strong>${count}</strong><span>${label}</span></span></button>`).join("")}</div>
  <div class="section-title"><h2>研究流程</h2></div>
  <div class="stage-grid"><section class="stage-card"><h3>开题与文献</h3><div class="stage-list">${stageRow("plan", Boolean(p.plan.question))}${stageRow("evidence", p.evidence.length)}${stageRow("searches", p.searches.length)}${stageRow("smart-search", Boolean(smartSearch.activeRun))}</div></section>
  <section class="stage-card"><h3>系统综述与 Meta 分析</h3><div class="stage-list">${["screening", "knowledge", "extractions", "bias", "meta"].map(key => stageRow(key, key === "knowledge" ? knowledge.documents.length : p[key].length)).join("")}</div></section></div>`;
}

function fieldHtml(field, value = "") {
  const {key,label,type,required,wide,placeholder,choices,help,maxlength} = field;
  const attrs = `name="${esc(key)}" ${required ? "required" : ""} ${placeholder ? `placeholder="${esc(placeholder)}"` : ""}`;
  let control;
  if (type === "area") control = `<textarea ${attrs} rows="3">${esc(value)}</textarea>`;
  else if (type === "select") control = `<select ${attrs}><option value="">请选择</option>${choices.map(choice => {
    const [option, name] = Array.isArray(choice) ? choice : [choice, choice];
    return `<option value="${esc(option)}" ${option === value ? "selected" : ""}>${esc(name)}</option>`;
  }).join("")}</select>`;
  else {
    const isNumber = type === "number" || type === "count";
    control = `<input ${attrs} type="${isNumber ? "number" : type}" ${type === "number" ? 'step="any"' : type === "count" ? 'step="1" min="0"' : ""} ${maxlength ? `maxlength="${maxlength}"` : ""} value="${esc(value)}">`;
  }
  return `<label class="field ${wide ? "wide" : ""}"><span>${esc(label)}${required ? ' <span class="required">*</span>' : ""}</span>${control}${help ? `<small>${esc(help)}</small>` : ""}</label>`;
}

function heading(key, actions = "") {
  const stage = stages[key];
  return `<div class="page-heading"><div><h1>${stage.title}</h1><p>${stage.description}</p></div>${actions ? `<div class="actions">${actions}</div>` : ""}</div>`;
}

function planPage() {
  const values = { ...state.project.plan, title: state.project.title };
  const saveButton = `<button type="submit" form="plan-form" class="btn primary">${icon("check", 17)}保存方案</button>`;
  return `${heading("plan", saveButton)}<form id="plan-form">${planGroups.map(group => `<section class="panel"><h2>${group.title}</h2><p>${group.intro}</p><div class="form-grid">${group.fields.map(field => fieldHtml(field, values[field.key])).join("")}</div></section>`).join("")}
    <div class="form-actions"><span class="save-hint" id="plan-hint">上次保存 ${esc(formattedDate(state.project.updated))}</span><button type="submit" class="btn primary">${icon("check", 17)}保存方案</button></div></form>`;
}

const statusKeys = new Set(["abstractDecision", "fullDecision", "verified"]);
function cellValue(value, key, first, row) {
  if (value === undefined || value === null || value === "") return "<span>—</span>";
  if (first) return `<button type="button" class="cell-action" data-action="edit" data-id="${esc(row.id)}"><span>${esc(value)}</span></button>`;
  if (statusKeys.has(key)) {
    const texts = { yes: "已复核", no: "待复核" };
    return `<span class="tag ${["纳入", "已复核", "yes"].includes(value) ? "good" : ["待定", "待复核", "no", "有分歧"].includes(value) ? "warn" : ""}">${esc(texts[value] || value)}</span>`;
  }
  return `<span>${esc(value)}</span>`;
}

function isPending(row) {
  return !["纳入", "排除"].includes(row.fullDecision) && row.abstractDecision !== "排除";
}

function filteredRows(key) {
  const term = state.search.trim().toLowerCase();
  return state.project[key].filter(row => {
    const textMatches = !term || Object.values(row).some(value => value.toLowerCase().includes(term));
    const filterMatches = !state.filter || (key === "screening" && (
      (state.filter === "pending" && isPending(row)) ||
      (state.filter === "included" && row.fullDecision === "纳入") ||
      (state.filter === "excluded" && (row.fullDecision === "排除" || row.abstractDecision === "排除"))
    )) || (key === "extractions" && row.verified === "已复核") || (key === "meta" && row.analysis_id === state.filter);
    return textMatches && filterMatches;
  });
}

function rowAction(key, row) {
  const actions = { evidence: ["送入筛选", "to-screening"], screening: ["提取数据", "to-extractions"], extractions: ["送入 Meta", "to-meta"] };
  const linked = key === "screening" ? (knowledge.docsLoaded ? docsLinkedToRow(row.id).length : null) : 0;
  const pdfButton = key === "screening"
    ? btn(linked == null ? "关联 PDF" : `PDF ${linked}`, "kn-open-link", "", "minimal", `data-id="${esc(row.id)}" aria-label="关联或查看该报告的 PDF 全文（已关联 ${linked == null ? "未知" : linked} 篇）"`)
    : "";
  if (!actions[key] || (key === "screening" && row.fullDecision !== "纳入") || (key === "extractions" && row.verified !== "已复核")) return pdfButton;
  const [label, action] = actions[key];
  return `${pdfButton}${btn(label, action, "", "minimal", `data-id="${esc(row.id)}"`)}`;
}

function tableBody(key) {
  const config = tables[key];
  const rows = filteredRows(key);
  if (!rows.length) {
    const filtering = Boolean(state.search || state.filter);
    return `<div class="empty">${tile(stages[key].icon, stages[key].color)}<h2>${filtering ? "没有匹配的记录" : config.empty}</h2><p>${filtering ? "调整关键词或筛选条件。" : config.lead}</p>${filtering ? btn("清除筛选", "clear-filter", "", "soft") : btn(config.add, "add", "plus", "soft")}</div>`;
  }
  const pages = Math.ceil(rows.length / pageSize);
  state.page = Math.min(state.page, pages - 1);
  const visible = rows.slice(state.page * pageSize, (state.page + 1) * pageSize);
  /* 筛选台账额外提供行级勾选列；勾选只影响 P4 全文获取范围，绝不改动人工纳排决定。 */
  const withPick = key === "screening";
  return `<div class="table-scroll"><table><thead><tr>${withPick ? '<th scope="col" class="p4-col-check"><span class="ai-label">选择</span></th>' : ""}${config.columns.map(([,title]) => `<th scope="col">${title}</th>`).join("")}<th scope="col" aria-label="编辑和交接"></th></tr></thead><tbody>${visible.map(row => `<tr class="${withPick && p4.selectedRowIds.has(row.id) ? "p4-row-selected" : ""}">${withPick ? `<td class="p4-col-check"><input type="checkbox" data-p4-row="${esc(row.id)}" data-focus="p4-row-${esc(row.id)}" ${p4.selectedRowIds.has(row.id) ? "checked" : ""} aria-label="选择报告 ${esc(row.reportId || row.id)} 用于全文获取"></td>` : ""}${config.columns.map(([field,, secondary], index) => `<td>${key === "screening" && index === 0 ? `<div class="screening-report-wrap">${cellValue(row[field], field, true, row)}${row.reportId ? `<span class="report-id-tag">${esc(row.reportId)}</span>` : ""}</div>` : `${cellValue(row[field], field, index === 0, row)}${secondary && row[secondary] ? `<span class="subline">${esc(row[secondary])}</span>` : ""}`}</td>`).join("")}<td class="td-actions">${rowAction(key, row)}${btn("", "edit", "edit", "square", `data-id="${esc(row.id)}" aria-label="编辑${config.singular}"`)}</td></tr>`).join("")}</tbody></table></div>
    ${pages > 1 ? `<div class="pagination">${btn("上一页", "previous-page", "", "", state.page === 0 ? "disabled" : "")}<span>第 ${state.page + 1} / ${pages} 页</span>${btn("下一页", "next-page", "", "", state.page + 1 === pages ? "disabled" : "")}</div>` : ""}`;
}

function analysisGroups() {
  return [...new Set(state.project.meta.map(row => row.analysis_id).filter(Boolean))];
}

function filterOptions(key) {
  if (key === "screening") return [["", "全部状态"], ["pending", "待筛"], ["included", "已纳入"], ["excluded", "已排除"]];
  if (key === "extractions") return [["", "全部状态"], ["verified", "已复核"]];
  if (key === "meta") return [["", "全部分析组"], ...analysisGroups().map(group => [group, group])];
  return [];
}

function recordPage(key) {
  const config = tables[key];
  if (!config) return `${heading(key, "")}<section class="panel"><p class="notice error">该视图不是记录表，请从左侧导航重新选择。</p></section>`;
  const opts = filterOptions(key);
  const alternative = key === "screening" ? btn("导入 RIS", "import-ris", "upload") : key === "meta" ? btn("导入 CSV", "import-meta", "upload") : "";
  const exportable = key === "meta" || key === "screening";
  return `${heading(key, `${key === "screening" ? knPdfButton() : ""}${alternative}${btn(config.add, "add", "plus", "primary")}`)}
    ${key === "screening" ? screeningTabs() : ""}
    ${key === "screening" ? '<div id="p4-root"></div>' : ""}
    <section class="panel"><div class="tools"><div class="search-box">${icon("search", 17)}<input type="search" id="record-search" aria-label="搜索记录" placeholder="搜索记录" value="${esc(state.search)}"></div>
    ${opts.length ? `<div><select id="record-filter" aria-label="筛选记录">${opts.map(([id,label]) => `<option value="${esc(id)}" ${id === state.filter ? "selected" : ""}>${esc(label)}</option>`).join("")}</select></div>` : ""}
    <span class="count" id="record-count">${filteredRows(key).length} 条记录</span>${exportable ? btn("导出 CSV", "export-csv", "export") : ""}</div><div id="record-body">${tableBody(key)}</div></section>
    ${config.prompt || config.resources ? `<div class="resource-bar">${config.prompt ? btn("AI 阅读提示词", "prompt", "copy", "soft") : ""}${(config.resources || []).map(([label,href]) => `<a class="resource-link" href="${href}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`).join("")}</div>` : ""}${key === "meta" ? analysisPanel() : ""}`;
}

function updateRecords() {
  const body = document.getElementById("record-body");
  if (!body) return;
  body.innerHTML = tableBody(state.view);
  const count = document.getElementById("record-count");
  if (count) count.textContent = `${filteredRows(state.view).length} 条记录`;
  /* 台账行的勾选范围随筛选结果变化：P4 面板需要同步刷新可用范围与按钮状态。 */
  if (state.view === "screening") renderP4Screening();
}

const fileLabels = { "forest_plot.pdf": "查看森林图", "effect_summary.csv": "效应汇总", "leave_one_out.csv": "敏感性分析", "plot_labels.csv": "图例对照", "analysis_input.csv": "输入快照", "session_info.txt": "运行环境" };
function numberLabel(value) {
  return value != null && value !== "" && Number.isFinite(Number(value)) ? Number(value).toLocaleString("zh-CN", { maximumSignificantDigits: 5 }) : "—";
}

function analysisPanel() {
  const choices = analysisGroups();
  const settings = state.analysis || { group: choices[0], method: "", inference: "", level: "95" };
  const runs = state.project.runs;
  return `<section class="panel"><h2>模型与输入校验</h2><p>同组应使用同一比较、结局、时间点和效应量。每项研究保留一个独立效应。</p>
    <div class="runtime" id="runtime-status"></div>
    <form id="analysis-form"><div class="form-grid analysis-grid">${fieldHtml({key:"group",label:"分析组",type:"select",choices}, settings.group)}${fieldHtml({key:"method",label:"模型",type:"select",choices:[["REML","REML 随机效应"],["EE","EE 共同效应"]]}, settings.method)}${fieldHtml({key:"inference",label:"区间方法",type:"select",choices:[["knha","Knapp–Hartung"],["z","正态近似"]]}, settings.inference)}${fieldHtml({key:"level",label:"置信水平（%）",type:"number"}, settings.level)}</div>
    <div class="form-actions"><div class="actions">${btn("校验输入", "check-meta", "check", "", !choices.length || state.running ? "disabled" : "")}<button type="submit" class="btn primary" id="run-meta" disabled>${icon("chart", 17)}${state.running ? "正在运行" : "运行分析"}</button></div></div></form><p id="analysis-notice" class="notice ${state.message?.kind || ""}" ${state.message ? "" : "hidden"}>${esc(state.message?.text)}</p></section>
    ${runs.length ? `<section class="panel"><h2>分析结果</h2><div class="run-list">${runs.map((run,index) => {
      const item = run.summary || {};
      const labels = (run.files || []).filter(name => fileLabels[name]);
      return `<details class="run" ${index === 0 ? "open" : ""}><summary>${esc(item.analysis_id)} · ${esc(item.measure)} · ${esc(formattedDate(run.created))}</summary><p class="result-values">${esc(item.method)}，${esc(item.studies)} 项研究，合并效应 ${numberLabel(item.estimate)}，${esc(item.confidence_level)}% CI [${numberLabel(item.ci_lower)}, ${numberLabel(item.ci_upper)}]，I² ${numberLabel(item.i2_percent)}%</p><div class="actions">${labels.map(name => `<a class="btn ${name === "forest_plot.pdf" ? "soft" : ""}" href="/api/results/${state.project.id}/${encodeURIComponent(run.id)}/${name}" ${name === "forest_plot.pdf" ? 'target="_blank" rel="noopener"' : "download"}>${icon(name === "forest_plot.pdf" ? "chart" : "export", 16)}${fileLabels[name]}</a>`).join("")}</div></details>`;
    }).join("")}</div></section>` : ""}`;
}

function updateRunnerStatus() {
  const element = document.getElementById("runtime-status");
  const submit = document.getElementById("run-meta");
  if (!element || !submit) return;
  const ready = state.runtime?.ready;
  element.classList.toggle("ready", Boolean(ready));
  element.textContent = ready ? `分析环境已就绪 · metafor ${state.runtime.version}` : state.runtime?.message || "正在检查本机分析环境…";
  submit.disabled = !ready || !analysisGroups().length || state.running;
}

/* ---------- AI 初筛：任务进度与人工复核 ---------- */

const POLL_INTERVAL = 2500;
const itemStatusLabels = { queued: "排队中", running: "运行中", suggested: "已生成建议", needs_abstract: "需补摘要", fulltext_review: "全文复筛", failed: "失败", cancelled: "已取消" };
const taskStatusLabels = { queued: "排队中", running: "运行中", completed: "已完成", partial: "部分成功", failed: "已失败", cancelled: "已取消" };
const reviewStatusLabels = { pending: "待复核", accepted: "已采纳", modified: "已改判", dismissed: "已驳回" };
const stepStatusLabels = { pending: "待执行", queued: "排队中", running: "运行中", completed: "已完成", partial: "部分成功", failed: "已失败", cancelled: "已取消", skipped: "已跳过" };
const n8nStatusLabels = { none: "未触发", triggering: "触发中", triggered: "已触发", failed: "触发失败", skipped: "未触发（无初筛条目）" };
const itemFilters = [["", "全部"], ["suggested", "已生成建议"], ["pending", "待复核"], ["needs_abstract", "需补摘要"], ["fulltext_review", "全文复筛"], ["failed", "失败"], ["cancelled", "已取消"], ["queued", "排队中"], ["running", "运行中"]];

const ai = {
  tasks: [], taskId: null, detail: null, itemId: null, filter: "",
  listSeq: 0, detailSeq: 0, timer: null,
  listError: null, detailError: null, loadingList: false, loadingDetail: false,
  drafts: new Map(), errors: new Map(), conflicts: new Set(),
  busy: null, reviewer: "", actionBusy: null,
};
/* 模型连接状态：仅在用户显式点击「测试连接」时才会发起 POST /api/llm/test。 */
const llm = { status: null, loading: false, error: null, testing: false, seq: 0 };
/* n8n 工作流状态：只读 GET /api/workflow/status，绝不触发任何模型调用。 */
const wf = { status: null, loading: false, error: null, seq: 0 };
/* 一键初筛预检与启动状态（弹窗内）。 */
const preflight = { open: false, mode: "mock", loading: false, error: null, data: null, confirmed: false, starting: false };
let lastAiMarkup = null;
let lastWorkflowMarkup = null;

const num = (value) => (Number.isFinite(Number(value)) ? Number(value) : 0);
const isActiveStatus = (status) => status === "queued" || status === "running";
const isScreeningView = () => state.view === "ai-screening" || state.view === "workflow";

function stopPolling() {
  if (ai.timer) { clearTimeout(ai.timer); ai.timer = null; }
}

function schedulePolling() {
  stopPolling();
  if (!isScreeningView() || document.hidden || !state.project) return;
  const active = ai.tasks.some(task => isActiveStatus(task.status)) || (ai.detail && isActiveStatus(ai.detail.status));
  if (!active) return;
  ai.timer = setTimeout(() => { ai.timer = null; loadTasks({ silent: true }); }, POLL_INTERVAL);
}

function unmountScreening() {
  stopPolling();
  lastAiMarkup = null;
  lastWorkflowMarkup = null;
}

function resetScreening() {
  stopPolling();
  if (preflight.open) closePreflight();
  ai.listSeq++;
  ai.detailSeq++;
  Object.assign(ai, {
    tasks: [], taskId: null, detail: null, itemId: null, filter: "",
    listError: null, detailError: null, loadingList: false, loadingDetail: false, busy: null, reviewer: "", actionBusy: null,
  });
  ai.drafts.clear();
  ai.errors.clear();
  ai.conflicts.clear();
  llm.seq++;
  wf.seq++;
  Object.assign(llm, { status: null, loading: false, error: null, testing: false });
  Object.assign(wf, { status: null, loading: false, error: null });
  Object.assign(preflight, { open: false, mode: "mock", loading: false, error: null, data: null, confirmed: false, starting: false });
}

function mountScreening() {
  loadLlmStatus();
  loadWorkflowStatus();
  loadTasks();
}

function defaultItemId(detail) {
  const items = Array.isArray(detail.items) ? detail.items : [];
  const pending = items.find(item => item.suggestion?.reviewStatus === "pending");
  return (pending || items.find(item => item.suggestion) || items[0])?.itemId || null;
}

async function loadTasks({ silent = false } = {}) {
  const projectId = state.project?.id;
  if (!projectId || !isScreeningView()) return;
  const seq = ++ai.listSeq;
  if (!silent) { ai.loadingList = true; renderActive(); }
  try {
    const result = await request(`/api/tasks?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== ai.listSeq || projectId !== state.project?.id || !isScreeningView()) return;
    ai.tasks = Array.isArray(result?.tasks) ? result.tasks : [];
    ai.listError = null;
    if (!ai.tasks.some(task => task.taskId === ai.taskId)) {
      ai.taskId = ai.tasks[0]?.taskId || null;
      ai.detail = null;
      ai.itemId = null;
      ai.detailError = null;
    }
  } catch (error) {
    if (seq !== ai.listSeq || projectId !== state.project?.id || !isScreeningView()) return;
    ai.listError = error.message;
  }
  if (seq !== ai.listSeq || projectId !== state.project?.id || !isScreeningView()) return;
  ai.loadingList = false;
  if (ai.taskId) await loadDetail(ai.taskId, { silent: ai.detail?.taskId === ai.taskId });
  else { renderActive(); schedulePolling(); }
}

async function loadDetail(taskId, { silent = false } = {}) {
  const projectId = state.project?.id;
  if (!taskId || !projectId || !isScreeningView()) return;
  const seq = ++ai.detailSeq;
  if (!silent) { ai.loadingDetail = true; renderActive(); }
  try {
    const detail = await request(`/api/tasks/${encodeURIComponent(taskId)}`);
    if (seq !== ai.detailSeq || taskId !== ai.taskId || projectId !== state.project?.id || !isScreeningView()) return;
    if (detail.projectId !== projectId) {
      ai.detail = null;
      ai.detailError = "该任务不属于当前项目，已忽略。";
    } else {
      ai.detail = detail;
      ai.detailError = null;
      syncSelectedItem();
    }
  } catch (error) {
    if (seq !== ai.detailSeq || taskId !== ai.taskId || projectId !== state.project?.id || !isScreeningView()) return;
    ai.detailError = error.message;
    if (ai.detail?.taskId !== taskId) { ai.detail = null; ai.itemId = null; }
  }
  if (seq !== ai.detailSeq || taskId !== ai.taskId || !isScreeningView()) return;
  ai.loadingDetail = false;
  renderActive();
  schedulePolling();
}

function selectTask(taskId) {
  if (taskId === ai.taskId && ai.detail) return;
  stopPolling();
  ai.taskId = taskId;
  ai.detail = null;
  ai.itemId = null;
  ai.detailError = null;
  loadDetail(taskId);
}

function draftOf(suggestionId) {
  let draft = ai.drafts.get(suggestionId);
  if (!draft) {
    draft = { reviewer: ai.reviewer, decision: "", comment: "" };
    ai.drafts.set(suggestionId, draft);
  }
  return draft;
}

function filteredItems() {
  const items = Array.isArray(ai.detail?.items) ? ai.detail.items : [];
  return items.filter(item => {
    if (!ai.filter) return true;
    if (ai.filter === "suggested") return item.status === "suggested";
    if (ai.filter === "pending") return item.status === "suggested" && item.suggestion?.reviewStatus === "pending";
    return item.status === ai.filter;
  });
}

function syncSelectedItem() {
  const visible = filteredItems();
  if (!visible.some(item => item.itemId === ai.itemId)) {
    const pending = visible.find(item => item.suggestion?.reviewStatus === "pending");
    ai.itemId = (pending || visible.find(item => item.suggestion) || visible[0])?.itemId || null;
  }
}

function selectedItem() {
  const visible = filteredItems();
  return visible.find(item => item.itemId === ai.itemId) || null;
}

/* 精确匹配优先，其次按空白折叠映射回原文索引；任何片段都经 esc() 转义。 */
function locateQuote(text, quote) {
  const source = String(text ?? "");
  const needle = String(quote ?? "");
  if (!needle.trim()) return { html: esc(source), located: false, hasQuote: false };
  const direct = source.indexOf(needle);
  if (direct >= 0) {
    return { html: `${esc(source.slice(0, direct))}<mark>${esc(source.slice(direct, direct + needle.length))}</mark>${esc(source.slice(direct + needle.length))}`, located: true, hasQuote: true };
  }
  const collapsed = [];
  const index = [];
  let gap = false;
  for (let position = 0; position < source.length; position++) {
    const character = source[position];
    if (/\s/.test(character)) { gap = collapsed.length > 0; continue; }
    if (gap) { collapsed.push(" "); index.push(position); gap = false; }
    collapsed.push(character);
    index.push(position);
  }
  const target = needle.split(/\s+/).filter(Boolean).join(" ");
  const at = target ? collapsed.join("").indexOf(target) : -1;
  if (at < 0) return { html: esc(source), located: false, hasQuote: true };
  const start = index[at];
  const end = index[at + target.length - 1] + 1;
  return { html: `${esc(source.slice(0, start))}<mark>${esc(source.slice(start, end))}</mark>${esc(source.slice(end))}`, located: true, hasQuote: true };
}

function modeBadge(mode) {
  return mode === "mock"
    ? '<span class="tag warn">模拟模式 (mock)</span>'
    : '<span class="tag good">真实模型 (live)</span>';
}

function toneOfStatus(status) {
  if (["completed", "suggested", "accepted", "triggered"].includes(status)) return "good";
  if (["failed", "dismissed"].includes(status)) return "bad";
  if (["partial", "queued", "running", "needs_abstract", "fulltext_review", "modified", "pending", "triggering"].includes(status)) return "warn";
  if (["cancelled", "skipped"].includes(status)) return "info";
  return "";
}

const tag = (text, tone = "") => `<span class="tag ${tone}">${esc(text)}</span>`;

/* ---------- 模型连接状态（只读检查，绝不自动发起测试） ---------- */

async function loadLlmStatus() {
  if (!isScreeningView()) return;
  const seq = ++llm.seq;
  if (!llm.status && !llm.testing) llm.loading = true;
  renderActive();
  try {
    const status = await request("/api/llm/status");
    if (seq !== llm.seq || !isScreeningView()) return;
    llm.status = status;
    llm.error = null;
  } catch (error) {
    if (seq !== llm.seq || !isScreeningView()) return;
    llm.error = error.message;
  }
  llm.loading = false;
  renderActive();
}

async function loadWorkflowStatus() {
  if (!isScreeningView()) return;
  const seq = ++wf.seq;
  if (!wf.status) wf.loading = true;
  renderActive();
  try {
    const status = await request("/api/workflow/status");
    if (seq !== wf.seq || !isScreeningView()) return;
    wf.status = status;
    wf.error = null;
  } catch (error) {
    if (seq !== wf.seq || !isScreeningView()) return;
    wf.error = error.message;
  }
  wf.loading = false;
  renderActive();
}

function usageText(usage) {
  if (!usage || typeof usage !== "object") return "未提供";
  const has = ["promptTokens", "completionTokens", "totalTokens"].some(key => usage[key] != null);
  if (!has) return "未提供";
  return `输入 ${num(usage.promptTokens)} / 输出 ${num(usage.completionTokens)} / 总计 ${num(usage.totalTokens)} tokens`;
}

function llmStateOf(status) {
  if (!status) return { tone: "", label: "正在读取模型配置…" };
  if (!status.configured) return { tone: "warn", label: "未配置（仅可使用 mock 模拟模式）" };
  const tested = status.lastTest?.status;
  if (tested === "ok") return { tone: "good", label: "真实模型 · 连接正常" };
  if (tested === "failed") return { tone: "bad", label: "连接失败" };
  return { tone: "info", label: "真实模型 · 待测试" };
}

function llmCard() {
  const status = llm.status;
  const badge = llmStateOf(status);
  const lastTest = status?.lastTest || null;
  const failed = lastTest?.status === "failed";
  const errorReason = failed ? (lastTest.error || lastTest.errorCode || "供应商未返回可读错误原因。") : "";
  return `<section class="panel ai-panel ai-llm-card" id="ai-llm-card">
    <div class="ai-llm-head">
      <h2>模型连接状态</h2>
      <div class="ai-badges"><span class="tag ${badge.tone}" id="ai-llm-badge">${esc(badge.label)}</span>${status ? tag(status.mode === "live" ? "真实模型 (live)" : status.mode === "mock" ? "模拟模式 (mock)" : "未配置模式", status.mode === "live" ? "good" : status.mode === "mock" ? "warn" : "") : ""}</div>
    </div>
    ${llm.loading && !status ? '<p class="ai-muted">正在读取模型配置…</p>' : ""}
    ${llm.error ? `<p class="notice error">读取模型状态失败：${esc(llm.error)}</p>` : ""}
    ${status ? `<dl class="ai-meta ai-llm-meta">
      <dt>当前模型</dt><dd>${esc(status.model || "未配置")}</dd>
      <dt>网关域名</dt><dd>${esc(status.endpointHost || "未配置")}</dd>
      <dt>提示词版本</dt><dd>${esc(status.promptVersion || "—")}</dd>
      <dt>温度</dt><dd>${status.temperature != null ? esc(status.temperature) : "—"}</dd>
      <dt>最近测试</dt><dd>${lastTest ? `${esc(formattedDate(lastTest.testedAt) || "—")} · ${lastTest.status === "ok" ? "成功" : lastTest.status === "failed" ? "失败" : esc(lastTest.status || "未知")}` : "尚未测试"}</dd>
      <dt>响应耗时</dt><dd>${lastTest?.latencyMs != null ? `${num(lastTest.latencyMs)} ms` : "未提供"}</dd>
      <dt>Token 用量</dt><dd>${esc(usageText(lastTest?.usage))}</dd>
      ${failed ? `<dt>失败原因</dt><dd class="ai-llm-error">${esc(lastTest.errorCode ? `${lastTest.errorCode} · ` : "")}${esc(errorReason)}</dd>` : ""}
    </dl>` : ""}
    <div class="actions ai-llm-actions">
      <button type="button" class="btn primary" data-action="llm-test" data-focus="llm-test" ${llm.testing ? "disabled" : ""}>${icon("check", 17)}${llm.testing ? "测试中…" : "测试连接"}</button>
      ${btn("刷新状态", "llm-status-refresh", "", "", `data-focus="llm-status-refresh" ${llm.testing || llm.loading ? "disabled" : ""}`)}
    </div>
    <p class="ai-note">进入本视图仅读取配置（GET /api/llm/status），不会发起任何模型请求；只有点击「测试连接」才会发送 1 次最小探测请求，失败时绝不回退为模拟成功。</p>
  </section>`;
}

/* ---------- n8n 工作流状态（只读） ---------- */

const LAUNCH_COMMANDS = "python3 start_researchflow.py，或双击「启动ResearchFlow.command」（旧脚本 ./start_researchflow.command）";

function workflowBadge() {
  if (wf.loading && !wf.status) return { tone: "", label: "正在检查 n8n…" };
  if (wf.error) return { tone: "bad", label: "读取 n8n 状态失败" };
  const status = wf.status;
  if (!status) return { tone: "", label: "尚未读取 n8n 状态" };
  if (!status.n8nReachable) return { tone: "bad", label: "n8n 未启动" };
  if (status.webhookConfigured) return { tone: "good", label: "n8n 已启动 · Webhook 就绪" };
  if (status.errorCode === "INVALID_WEBHOOK_HOST") return { tone: "warn", label: "n8n 已启动 · Webhook 主机非法" };
  return { tone: "warn", label: "n8n 已启动 · 缺少鉴权令牌" };
}

function webhookHost(status) {
  if (!status) return "";
  return `${status.webhookHost || ""}${status.webhookPath || ""}` || "";
}

function n8nHint() {
  const status = wf.status;
  if (!status) return "";
  if (!status.n8nReachable) {
    return `<div class="notice error ai-launch-hint"><p><strong>n8n 未启动，无法开始初筛。</strong></p><p>请在项目目录运行 <code>${esc(LAUNCH_COMMANDS)}</code>，启动后点击「刷新」重新检查。</p></div>`;
  }
  if (!status.webhookConfigured) {
    return `<div class="notice error ai-launch-hint"><p><strong>Webhook 未就绪，无法开始初筛。</strong></p><p>${esc(status.errorCode || "WEBHOOK_NOT_CONFIGURED")}${status.error ? ` · ${esc(status.error)}` : ""}。令牌由启动脚本在本机生成并只保存在后端，浏览器不会接触它。</p></div>`;
  }
  return "";
}

function workflowStatusLine() {
  const status = wf.status;
  if (!status) return "";
  const parts = [];
  const host = webhookHost(status);
  if (host) parts.push(`Webhook：<code>${esc(host)}</code>`);
  if (status.triggerMode) parts.push(`触发方式：${esc(status.triggerMode)}`);
  if (status.checkedAt) parts.push(`检查于 ${esc(formattedDate(status.checkedAt) || status.checkedAt)}`);
  if (status.errorCode) parts.push(`错误码：${esc(status.errorCode)}`);
  if (status.error) parts.push(esc(status.error));
  return parts.length ? `<p class="ai-note ai-workflow-line">${parts.join(" · ")}</p>` : "";
}

/* ---------- 一键初筛：操作栏 ---------- */

function aiToolbar() {
  const detail = ai.detail;
  const counts = detail?.counts || {};
  const taskId = detail?.taskId || "";
  const busy = Boolean(ai.actionBusy);
  const canRetry = Boolean(detail) && num(counts.failed) > 0;
  const canCancel = Boolean(detail) && isActiveStatus(detail.status);
  const badge = workflowBadge();
  const exportHref = (format) => `/api/tasks/${encodeURIComponent(taskId)}/export?format=${format}`;
  return `<section class="panel ai-panel ai-launch" id="ai-launch">
    <div class="ai-llm-head">
      <h2>一键 AI 初筛</h2>
      <div class="ai-badges"><span class="tag ${badge.tone}" id="ai-workflow-badge">${esc(badge.label)}</span></div>
    </div>
    <p class="ai-note">点击「开始 AI 初筛」会先执行数据预检（只读，0 次模型调用），确认发送范围与 n8n 状态后才真正启动；任务随后在本机 n8n 工作流中异步执行。</p>
    <div class="ai-launch-row">
      <label class="field ai-mode"><span>运行模式</span><select id="ai-run-mode" data-focus="run-mode" aria-label="运行模式">
        <option value="mock" ${preflight.mode === "mock" ? "selected" : ""}>模拟模式 mock（不调用真实模型）</option>
        <option value="live" ${preflight.mode === "live" ? "selected" : ""}>真实模型 live</option>
      </select></label>
      <div class="actions ai-launch-actions">
        <button type="button" class="btn primary" data-action="ai-start-preflight" data-focus="ai-start" ${preflight.loading || preflight.starting ? "disabled" : ""}>${icon("review", 17)}开始 AI 初筛</button>
        ${btn("测试模型连接", "llm-test", "check", "", llm.testing ? "disabled" : "")}
        ${btn("刷新状态", "wf-refresh", "", "", wf.loading || llm.loading ? "disabled" : "")}
        ${btn("查看工作流状态", "goto-workflow", "flow", "")}
      </div>
    </div>
    ${wf.error ? `<p class="notice error">读取 n8n 状态失败：${esc(wf.error)}</p>` : ""}
    ${n8nHint()}
    ${workflowStatusLine()}
    <p class="ai-note">工作台只负责触发与查询：真正的逐篇初筛由本机 n8n 工作流执行。浏览器不会接触 Webhook 令牌或模型密钥。</p>
    <div class="ai-task-actions">
      <span class="ai-label">选中任务操作</span>
      <div class="actions">
        ${btn("重试失败文献", "ai-retry-failed", "clock", "", `${canRetry && !busy ? "" : "disabled"} data-task="${esc(taskId)}"`)}
        ${btn("取消任务", "ai-cancel-task", "close", "danger", `${canCancel && !busy ? "" : "disabled"} data-task="${esc(taskId)}"`)}
      </div>
      <span class="ai-label ai-export-label">导出筛选结果</span>
      <div class="actions">
        ${taskId
          ? `<a class="btn" href="${exportHref("csv")}" download>${icon("export", 17)}导出筛选结果 CSV</a><a class="btn" href="${exportHref("json")}" download>${icon("export", 17)}导出筛选结果 JSON</a>`
          : '<p class="ai-note ai-export-empty">选中任务后可导出 CSV（后端已做公式注入防护）或 JSON。</p>'}
      </div>
      <p class="ai-note">${taskId ? "重试失败文献仅重跑失败条目；取消任务会阻止尚未开始的模型请求。" : "请先在下方任务列表中选中一个任务，才能重试、取消或导出。"}</p>
    </div>
  </section>`;
}

/* ---------- 数据预检确认弹窗 ---------- */

function modeLabel(mode) {
  return mode === "live" ? "真实模型 live" : "模拟模式 mock";
}

function preflightBody() {
  if (preflight.loading && !preflight.data) return `<p class="ai-muted">正在执行数据预检（只读，不发起任何模型调用）…</p>`;
  const data = preflight.data;
  if (!data) return `<p class="notice error">${esc(preflight.error || "预检失败，请重试。")}</p>`;
  const plan = data.plan || {};
  const counts = data.counts || {};
  const scope = data.dataScope || {};
  const status = data.workflowStatus || wf.status;
  const blockers = Array.isArray(data.blockers) ? data.blockers : [];
  const mode = data.mode || preflight.mode;
  const willSend = Array.isArray(scope.willSend) ? scope.willSend : [];
  const willNotSend = Array.isArray(scope.willNotSend) ? scope.willNotSend : [];
  const planField = (label, value) => `<dt>${esc(label)}</dt><dd>${value ? esc(value) : '<span class="ai-plan-empty">未填写</span>'}</dd>`;
  const n8nText = !status ? "尚未读取" : status.n8nReachable ? (status.webhookConfigured ? "已启动，Webhook 就绪" : (status.errorCode === "INVALID_WEBHOOK_HOST" ? "已启动，Webhook 主机非法" : "已启动，但缺少鉴权令牌")) : "未启动";
  const n8nTone = !status ? "" : status.n8nReachable && status.webhookConfigured ? "good" : status.n8nReachable ? "warn" : "bad";
  return `${preflight.loading ? '<p class="ai-muted">正在刷新预检结果…</p>' : ""}
    ${preflight.error ? `<p class="notice error">${esc(preflight.error)}</p>` : ""}
    ${blockers.length ? `<div class="notice error ai-blockers"><p><strong>存在 ${blockers.length} 项阻塞，无法启动：</strong></p><ul>${blockers.map(item => `<li>${esc(item)}</li>`).join("")}</ul></div>` : ""}
    <dl class="ai-meta">
      <dt>科研项目</dt><dd>${esc(data.projectTitle || "（未命名项目）")}${data.revision != null ? ` · 版本 ${num(data.revision)}` : ""}</dd>
      <dt>运行模式</dt><dd>${tag(modeLabel(mode), mode === "live" ? "good" : "warn")}</dd>
      <dt>模型</dt><dd>${esc(data.model || "—")}</dd>
      <dt>提示词版本</dt><dd>${esc(data.promptVersion || "—")}</dd>
      <dt>预计 API 请求</dt><dd>${num(data.estimatedApiCalls)} 次${num(data.cachedCount) ? `（另有 ${num(data.cachedCount)} 条命中缓存，不会重复请求）` : ""}</dd>
      <dt>n8n 工作流</dt><dd>${tag(n8nText, n8nTone)}${status && !status.n8nReachable ? `<p class="ai-note">请在项目目录运行 <code>${esc(LAUNCH_COMMANDS)}</code>，启动后重新预检。</p>` : ""}${status && status.n8nReachable && !status.webhookConfigured ? `<p class="ai-note">${esc(status.errorCode || "WEBHOOK_NOT_CONFIGURED")}${status.error ? ` · ${esc(status.error)}` : ""}</p>` : ""}</dd>
    </dl>
    <h3 class="ai-subhead">研究方案${data.planReady === false ? ' <span class="tag bad">不完整</span>' : ""}</h3>
    <dl class="ai-meta">${planField("研究问题", plan.question)}${planField("纳入条件", plan.include)}${planField("排除条件", plan.exclude)}</dl>
    <h3 class="ai-subhead">文献统计</h3>
    <div class="ai-counts">
      <div class="ai-count"><strong>${num(counts.totalRecords)}</strong><span>文献总数</span></div>
      <div class="ai-count"><strong>${num(counts.screenable)}</strong><span>可分析数量</span></div>
      <div class="ai-count"><strong>${num(counts.needsAbstract)}</strong><span>缺少摘要</span></div>
      <div class="ai-count"><strong>${num(counts.fulltextReview)}</strong><span>已进全文复筛</span></div>
      <div class="ai-count"><strong>${num(counts.skipped)}</strong><span>已跳过</span></div>
      <div class="ai-count"><strong>${num(counts.pending)}</strong><span>待处理</span></div>
    </div>
    <h3 class="ai-subhead">数据发送范围</h3>
    <div class="ai-scope">
      <div><span class="ai-label">将发送</span>${willSend.length ? `<ul class="ai-scope-list">${willSend.map(item => `<li>${esc(item)}</li>`).join("")}</ul>` : '<p class="ai-muted">后端未返回发送范围。</p>'}</div>
      <div><span class="ai-label">不会发送</span>${willNotSend.length ? `<ul class="ai-scope-list">${willNotSend.map(item => `<li>${esc(item)}</li>`).join("")}</ul>` : '<p class="ai-muted">后端未返回排除范围。</p>'}</div>
    </div>
    ${mode === "live" ? `<label class="ai-confirm-check"><input type="checkbox" id="preflight-confirm" data-focus="preflight-confirm" ${preflight.confirmed ? "checked" : ""}><span>我已知晓将把上述摘要与研究方案发送至已配置的模型服务</span></label>` : ""}`;
}

function showPreflight() {
  if (!preflight.open) return;
  const data = preflight.data;
  const mode = data?.mode || preflight.mode;
  const blockers = Array.isArray(data?.blockers) ? data.blockers : [];
  const ready = Boolean(data) && !preflight.loading && !blockers.length && data.canStart !== false && (mode !== "live" || preflight.confirmed);
  const wasOpen = dialog.open;
  const active = document.activeElement;
  const focusKey = wasOpen && active && dialog.contains(active) ? active.dataset.focus : null;
  const scrollTop = dialog.scrollTop;
  dialog.innerHTML = `<div class="dialog-inner"><header class="dialog-top"><h2 id="dialog-title">数据预检确认</h2>${btn("", "ai-close-preflight", "close", "square", 'aria-label="关闭"')}</header>
    <div class="dialog-body">${preflightBody()}<p class="notice error" id="dialog-error" hidden></p></div>
    <footer class="dialog-bottom"><div class="actions">${btn("取消", "ai-close-preflight")}<button type="button" class="btn primary" data-action="ai-confirm-start" data-focus="preflight-start" ${ready && !preflight.starting ? "" : "disabled"}>${icon("check", 17)}${preflight.starting ? "启动中…" : "确认开始初筛"}</button></div></footer></div>`;
  if (!wasOpen) { dialog.showModal(); dialog.scrollTop = 0; }
  else dialog.scrollTop = scrollTop;
  if (focusKey) dialog.querySelector(`[data-focus="${focusKey}"]`)?.focus({ preventScroll: true });
}

function closePreflight() {
  preflight.open = false;
  preflight.starting = false;
  preflight.loading = false;
  modalSubmit = null;
  if (dialog.open) dialog.close();
}

async function openPreflight() {
  if (preflight.loading || preflight.starting) return;
  const projectId = state.project?.id;
  if (!projectId) return;
  preflight.open = true;
  preflight.loading = true;
  preflight.error = null;
  preflight.data = null;
  preflight.confirmed = false;
  showPreflight();
  try {
    const data = await request("/api/workflows/screen/preflight", "POST", { projectId, mode: preflight.mode });
    if (!preflight.open || state.project?.id !== projectId) return;
    preflight.data = data;
    preflight.error = null;
  } catch (error) {
    if (!preflight.open) return;
    preflight.error = error.message;
  }
  preflight.loading = false;
  showPreflight();
}

async function startScreening() {
  if (preflight.starting || !preflight.data) return;
  const projectId = state.project?.id;
  if (!projectId) return;
  preflight.starting = true;
  preflight.error = null;
  showPreflight();
  let result;
  try {
    result = await request("/api/workflows/screen/start", "POST", {
      projectId,
      requestId: `ui-${crypto.randomUUID()}`,
      mode: preflight.mode,
      confirmedDataScope: true,
    });
  } catch (error) {
    if (!preflight.open) return;
    preflight.starting = false;
    preflight.error = error.message;
    showPreflight();
    return;
  }
  closePreflight();
  if (state.project?.id !== projectId) return;
  ai.taskId = result.taskId || ai.taskId;
  ai.detail = null;
  ai.itemId = null;
  ai.detailError = null;
  notify(result.reused ? "已复用进行中的初筛任务，未重复创建。" : "初筛任务已启动，正在本机 n8n 工作流中异步执行。");
  await loadTasks();
}

async function cancelTask(taskId) {
  if (!taskId || ai.actionBusy) return;
  if (!window.confirm("取消该任务？尚未开始的文献将标记为已取消，不会再发起模型请求。")) return;
  ai.actionBusy = "cancel";
  renderActive();
  try {
    await request(`/api/tasks/${encodeURIComponent(taskId)}/cancel`, "POST", {});
    notify("已请求取消任务。");
  } catch (error) {
    notify(error.message, true);
  } finally {
    ai.actionBusy = null;
  }
  if (isScreeningView()) await loadTasks({ silent: true });
}

async function retryFailed(taskId) {
  if (!taskId || ai.actionBusy) return;
  ai.actionBusy = "retry";
  renderActive();
  try {
    await request(`/api/tasks/${encodeURIComponent(taskId)}/retry-failed`, "POST", {});
    notify("已重新触发本机 n8n 工作流重试失败文献。");
  } catch (error) {
    notify(error.message, true);
  } finally {
    ai.actionBusy = null;
  }
  if (isScreeningView()) await loadTasks({ silent: true });
}

async function refreshWorkflow() {
  stopPolling();
  await Promise.all([loadWorkflowStatus(), loadLlmStatus()]);
  await loadTasks();
}

async function testLlmConnection() {
  if (llm.testing) return;
  if (!isScreeningView()) return;
  llm.testing = true;
  renderActive();
  let payload = null;
  let error = null;
  try {
    payload = await request("/api/llm/test", "POST", {});
  } catch (failure) {
    error = failure;
  }
  llm.testing = false;
  if (!isScreeningView()) return;
  /* 无论成功失败都以后端快照为准，绝不在前端伪造成功：先合并 lastTest，再用只读 GET 校准整卡。 */
  if (payload?.lastTest) {
    llm.status = { ...(llm.status || {}), lastTest: payload.lastTest };
    llm.error = null;
  }
  await loadLlmStatus();
  if (error) {
    const reason = error.message || "模型连接测试失败。";
    const suffix = error.status === 503 ? "（未回退为模拟模式）" : "";
    notify(`连接测试失败：${reason}${suffix}`, true);
    return;
  }
  if (!payload?.ok) {
    notify(`连接测试失败：${payload?.error || "供应商未返回成功结果。"}（未回退为模拟模式）`, true);
    return;
  }
  const latency = payload.latencyMs != null ? `，耗时 ${num(payload.latencyMs)} ms` : "";
  notify(`连接测试成功：${payload.model || llm.status?.model || "模型"}${latency}。`);
}

function countsBar(counts = {}) {
  const pending = num(counts.queued) + num(counts.running);
  const cells = [["初筛总数", counts.screen], ["待处理", pending], ["建议已生成", counts.suggested], ["需补摘要", counts.needsAbstract], ["全文复筛", counts.fulltextReview], ["失败", counts.failed], ["已取消", counts.cancelled], ["已跳过", counts.skipped], ["总数", counts.total]];
  /* 旧任务没有这两个字段：诚实显示「—」，绝不把缺失当作 0 伪造。 */
  const optional = [["模型调用", counts.modelCalls], ["缓存命中", counts.cacheHits]];
  const cellHtml = ([label, value]) => `<div class="ai-count"><strong>${value == null ? "—" : num(value)}</strong><span>${esc(label)}</span></div>`;
  return `<div class="ai-counts">${cells.map(cellHtml).join("")}${optional.map(cellHtml).join("")}</div>`;
}

function progressBar(counts = {}) {
  const base = num(counts.screen);
  if (!base) {
    return `<div class="ai-progress-wrap"><p class="ai-muted">当前批次无可调用模型的初筛条目（已直接完成分流汇总）。</p></div>`;
  }
  const suggested = num(counts.suggested);
  const failed = num(counts.failed);
  const cancelled = num(counts.cancelled);
  const done = suggested + failed + cancelled;
  const pending = num(counts.queued) + num(counts.running);
  const raw = Math.round((done / base) * 100);
  const percent = pending > 0 ? Math.min(99, raw) : Math.min(100, raw);
  const parts = [`成功 ${suggested}`, `失败 ${failed}`];
  if (cancelled) parts.push(`已取消 ${cancelled}`);
  return `<div class="ai-progress-wrap"><div class="ai-progress" role="progressbar" aria-label="初筛进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><span style="width:${percent}%"></span></div><p class="ai-muted">已处理 ${done} / ${base}（${percent}%，${parts.join("，")}）</p></div>`;
}

function screeningTabs() {
  const current = state.view;
  const tab = (key, label) => `<a class="tab ${current === key ? "active" : ""}" href="#${key}" data-view="${key}" ${current === key ? 'aria-current="page"' : ""}>${esc(label)}</a>`;
  return `<div class="tabs" role="navigation" aria-label="筛选视图">${tab("screening", "筛选台账")}${tab("ai-screening", "AI 初筛")}${tab("workflow", "科研工作流")}</div>${current === "screening" ? '\n    <p class="tabs-hint">点击「AI 初筛」可一键触发本机 n8n 工作流完成首轮初筛。</p>' : ""}`;
}

function taskRow(task) {
  const selected = task.taskId === ai.taskId;
  const counts = task.counts || {};
  const optionalCounts = ` · 模型调用 ${counts.modelCalls == null ? "—" : num(counts.modelCalls)} · 缓存命中 ${counts.cacheHits == null ? "—" : num(counts.cacheHits)}`;
  const n8n = task.n8nStatus && task.n8nStatus !== "none" ? tag(`n8n：${n8nStatusLabels[task.n8nStatus] || task.n8nStatus}`, toneOfStatus(task.n8nStatus)) : "";
  return `<button type="button" class="ai-task ${selected ? "selected" : ""}" data-action="ai-select-task" data-task="${esc(task.taskId)}" data-focus="task-${esc(task.taskId)}" aria-pressed="${selected}">
    <span class="ai-task-top">${modeBadge(task.mode)}${tag(taskStatusLabels[task.status] || task.status, toneOfStatus(task.status))}${n8n}<span class="ai-task-id">${esc(task.requestId || "")}</span><span class="ai-task-time">${esc(formattedDate(task.createdAt))}</span></span>
    <span class="ai-task-counts">共 ${num(counts.total)} 条 · 已生成建议 ${num(counts.suggested)} · 失败 ${num(counts.failed)}${counts.cancelled == null ? "" : ` · 已取消 ${num(counts.cancelled)}`} · 需补摘要 ${num(counts.needsAbstract)} · 全文复筛 ${num(counts.fulltextReview)}${optionalCounts}</span>
    ${progressBar(counts)}
    ${task.workflowError ? `<span class="ai-item-error">${esc(task.workflowErrorCode || "N8N_UNAVAILABLE")} · ${esc(task.workflowError)}</span>` : ""}
  </button>`;
}

function itemRow(item) {
  const selected = item.itemId === ai.itemId;
  const suggestion = item.suggestion;
  const metaTags = [];
  if (item.cacheHit === true) metaTags.push(tag("缓存命中", "good"));
  if (item.latencyMs != null) metaTags.push(tag(`耗时 ${num(item.latencyMs)} ms`));
  if (item.usage) metaTags.push(tag(`Token：${usageText(item.usage)}`));
  else if (item.usage === null) metaTags.push(tag("Token：未提供"));
  return `<button type="button" class="ai-item ${selected ? "selected" : ""}" data-action="ai-select-item" data-item="${esc(item.itemId)}" data-focus="item-${esc(item.itemId)}" aria-pressed="${selected}">
    <span class="ai-item-main"><strong>${esc(item.reportId || "（无报告 ID）")}</strong><span class="ai-item-title">${esc(item.title || "（无题名）")}</span></span>
    <span class="ai-item-tags">${tag(itemStatusLabels[item.status] || item.status, toneOfStatus(item.status))}${suggestion ? tag(`建议：${suggestion.decision}`, suggestion.decision === "纳入" ? "good" : suggestion.decision === "排除" ? "bad" : "warn") : ""}${suggestion ? tag(reviewStatusLabels[suggestion.reviewStatus] || suggestion.reviewStatus, toneOfStatus(suggestion.reviewStatus)) : ""}${metaTags.join("")}</span>
    ${item.status === "failed" ? `<span class="ai-item-error">${esc(item.errorCode || "INTERNAL_ERROR")} · ${esc(item.error || "初筛处理失败。")}</span>` : ""}
  </button>`;
}

function sourcePanel(item) {
  const quote = item.suggestion?.quote || "";
  const located = locateQuote(item.abstractText, quote);
  return `<div class="ai-source">
    <h3>原文核对</h3>
    <dl class="ai-meta"><dt>报告 ID</dt><dd>${esc(item.reportId || "—")}</dd><dt>条目状态</dt><dd>${tag(itemStatusLabels[item.status] || item.status, toneOfStatus(item.status))}</dd><dt>尝试次数</dt><dd>${num(item.attemptCount)} / ${num(item.maxAttempts)}</dd><dt>调用来源</dt><dd>${item.cacheHit === true ? tag("缓存命中", "good") : item.cacheHit === false ? "实时调用" : "—"}</dd><dt>响应耗时</dt><dd>${item.latencyMs != null ? `${num(item.latencyMs)} ms` : "未提供"}</dd><dt>Token 用量</dt><dd>${esc(usageText(item.usage))}</dd></dl>
    <p class="ai-title">${esc(item.title || "（无题名）")}</p>
    <div class="ai-abstract" data-scroll="abstract" tabindex="0" aria-label="摘要原文">${item.abstractText ? located.html : '<p class="ai-muted">该条目没有摘要文本。</p>'}</div>
    <div class="ai-quote">
      <span class="ai-label">模型引文</span>
      ${located.hasQuote
        ? `<blockquote>${esc(quote)}</blockquote>${located.located ? tag("已在原文中定位", "good") : tag("未能在原文中定位该引文", "bad")}`
        : '<p class="ai-muted">模型未提供可定位的引文。</p>'}
    </div>
  </div>`;
}

function auditPanel(suggestion) {
  const review = suggestion.review || {};
  return `<div class="ai-audit">
    <h4>复核记录（只读）</h4>
    <dl class="ai-meta">
      <dt>复核状态</dt><dd>${tag(reviewStatusLabels[suggestion.reviewStatus] || suggestion.reviewStatus, toneOfStatus(suggestion.reviewStatus))}</dd>
      <dt>决定变更</dt><dd>原「${esc(review.previousDecision || "未填写")}」→ 新「${esc(review.newDecision || "未填写")}」</dd>
      <dt>复核者</dt><dd>${esc(review.reviewer || "—")}</dd>
      <dt>备注</dt><dd>${esc(review.comment || "—")}</dd>
      <dt>时间</dt><dd>${esc(formattedDate(review.createdAt) || "—")}</dd>
    </dl>
  </div>`;
}

function reviewForm(suggestion) {
  const id = suggestion.suggestionId;
  const draft = draftOf(id);
  const busy = ai.busy === id;
  const ready = Boolean(String(draft.reviewer || "").trim()) && !busy;
  const error = ai.errors.get(id);
  const conflict = ai.conflicts.has(id);
  const conflictCode = conflict && typeof conflict === "string" ? conflict : "";
  const recoverableConflict = !conflictCode || conflictCode === "REVISION_CONFLICT";
  const conflictMsg = conflictCode === "INPUT_CHANGED"
    ? "研究方案或文献题名/摘要已变化（409），此建议已失效，请重新运行初筛。草稿已保留供复制。"
    : conflictCode === "RECORD_CHANGED"
      ? "原文献记录已不存在（409），无法提交复核。草稿已保留供复制。"
      : conflictCode === "ALREADY_REVIEWED"
        ? "该建议已被复核（409），不可重复提交。"
        : conflictCode === "ALREADY_DECIDED"
          ? "该文献已有摘要或全文结论（409），不可覆盖。"
          : conflictCode === "PROJECT_MISMATCH"
            ? "该建议不属于当前项目（409）。"
            : "项目版本已变化（409），请点击重新载入后再确认提交。";
  return `<div class="ai-review-form" data-review-form="${esc(id)}">
    <label class="field"><span>研究者姓名 <span class="required">*</span></span><input type="text" data-field="reviewer" data-focus="reviewer-${esc(id)}" value="${esc(draft.reviewer)}" maxlength="60" placeholder="例如 研究员甲"></label>
    <label class="field"><span>改判决定（改判时必填）</span><select data-field="decision" data-focus="decision-${esc(id)}"><option value="">请选择</option>${decision.map(option => `<option value="${esc(option)}" ${option === draft.decision ? "selected" : ""}>${esc(option)}</option>`).join("")}</select></label>
    <label class="field wide"><span>备注（可选）</span><textarea data-field="comment" data-focus="comment-${esc(id)}" rows="2">${esc(draft.comment)}</textarea></label>
    <p class="ai-review-hint" data-review-hint ${ready ? "hidden" : ""}>请先填写研究者姓名，才能采纳、改判或驳回。</p>
    ${conflict ? `<div class="notice error ai-conflict"><p>${esc(conflictMsg)}</p>${error ? `<p class="ai-muted">${esc(error)}</p>` : ""}<button type="button" class="btn soft" data-action="ai-reload" data-id="${esc(id)}">重新载入</button></div>` : (error ? `<p class="notice error" data-review-error>${esc(error)}</p>` : "")}
    <div class="actions">
      <button type="button" class="btn primary" data-action="ai-review" data-review-action="accept" data-id="${esc(id)}" ${ready && recoverableConflict ? "" : "disabled"}>采纳建议</button>
      <button type="button" class="btn" data-action="ai-review" data-review-action="modify" data-id="${esc(id)}" ${ready && recoverableConflict ? "" : "disabled"}>改判并保存</button>
      <button type="button" class="btn danger" data-action="ai-review" data-review-action="dismiss" data-id="${esc(id)}" ${ready && recoverableConflict ? "" : "disabled"}>驳回建议</button>
    </div>
  </div>`;
}

function suggestionPanel(item) {
  const suggestion = item.suggestion;
  if (!suggestion) {
    const hints = {
      needs_abstract: "缺少摘要，未调用模型，请先补充摘要。",
      fulltext_review: "摘要已纳入，已转全文复筛，未调用模型。",
      failed: "该条目模型调用失败，未生成建议。",
      cancelled: "该条目已取消，未发起模型请求。",
      queued: "等待本机 n8n 工作流处理。",
      running: "正在由本机 n8n 工作流处理。",
    };
    return `<div class="ai-suggestion">
      <h3>AI 建议（仅供辅助，不自动写入）</h3>
      <p class="notice">${esc(hints[item.status] || "该条目没有 AI 建议。")}</p>
      ${item.status === "failed" ? `<p class="notice error"><strong>${esc(item.errorCode || "INTERNAL_ERROR")}</strong>：${esc(item.error || "初筛处理失败，请稍后重试。")}</p>` : ""}
    </div>`;
  }
  const missing = Array.isArray(suggestion.missingInfo) ? suggestion.missingInfo : [];
  return `<div class="ai-suggestion">
    <h3>AI 建议（仅供辅助，不自动写入）</h3>
    <div class="ai-badges">${modeBadge(suggestion.mode || ai.detail?.mode)}<span class="tag">模型：${esc(suggestion.model || "—")}</span><span class="tag">提示词：${esc(suggestion.promptVersion || "—")}</span>${item.cacheHit === true ? tag("缓存命中", "good") : ""}</div>
    <dl class="ai-meta">
      <dt>建议结论</dt><dd>${tag(suggestion.decision, suggestion.decision === "纳入" ? "good" : suggestion.decision === "排除" ? "bad" : "warn")}</dd>
      <dt>判断理由</dt><dd>${esc(suggestion.reason || "—")}</dd>
      <dt>缺失信息</dt><dd>${missing.length ? `<ul class="ai-missing">${missing.map(entry => `<li>${esc(entry)}</li>`).join("")}</ul>` : "无"}</dd>
      <dt>响应耗时</dt><dd>${item.latencyMs != null ? `${num(item.latencyMs)} ms` : "未提供"}</dd>
      <dt>Token 用量</dt><dd>${esc(usageText(item.usage))}</dd>
    </dl>
    <p class="notice">摘要纳入仅代表进入全文复筛，不等同于全文最终纳入。</p>
    ${suggestion.reviewStatus === "pending" ? reviewForm(suggestion) : auditPanel(suggestion)}
  </div>`;
}

function aiMarkup() {
  const detail = ai.detail;
  const items = filteredItems();
  const item = selectedItem();
  const loading = ai.loadingList && !ai.tasks.length;
  const usage = detail?.usage || null;
  const projectId = state.project.id;
  return `${aiToolbar()}
    ${llmCard()}
    <section class="panel ai-panel ai-idbar">
      <div class="ai-idbar-main">
        <div><span class="ai-label">当前项目 ID</span><code class="ai-project-id" id="ai-project-id">${esc(projectId)}</code></div>
        <div class="actions">${btn("复制项目 ID", "copy-project-id", "copy", "soft")}${btn("刷新", "ai-refresh", "", "")}</div>
      </div>
      <p class="ai-note">把上面的项目 ID 填入 n8n 参数节点后，也可以在 n8n 中手动执行 <code>workflows/01-screening.json</code> 工作流；结果同样会出现在下方任务列表中。</p>
      <p class="ai-note">项目 JSON 备份不含 AI 初筛任务与复核历史。</p>
    </section>
    <section class="panel ai-panel">
      <h2>任务列表</h2>
      <p class="ai-note">按创建时间倒序显示当前项目的初筛任务；存在排队或运行中的任务时自动轮询。</p>
      ${ai.listError ? `<p class="notice error">${esc(ai.listError)}</p>` : ""}
      ${loading ? '<p class="ai-muted">正在加载任务…</p>' : ""}
      ${ai.tasks.length ? `<div class="ai-task-list" data-scroll="tasks">${ai.tasks.map(taskRow).join("")}</div>` : (loading ? "" : '<div class="empty ai-empty"><h2>还没有初筛任务</h2><p>点击上方「开始 AI 初筛」完成数据预检并启动，或在 n8n 中手动执行工作流；执行后在此刷新即可看到任务与进度。</p></div>')}
    </section>
    ${ai.taskId && !detail ? `<section class="panel ai-panel"><h2>任务详情</h2>${ai.loadingDetail ? '<p class="ai-muted">正在加载任务详情…</p>' : ""}${ai.detailError ? `<p class="notice error">${esc(ai.detailError)}</p><div class="actions">${btn("重试加载", "ai-refresh", "", "soft")}</div>` : ""}</section>` : ""}
    ${detail ? `<section class="panel ai-panel">
      <div class="ai-detail-head"><h2>任务详情</h2><div class="ai-badges">${modeBadge(detail.mode)}${tag(taskStatusLabels[detail.status] || detail.status, toneOfStatus(detail.status))}${detail.n8nStatus ? tag(`n8n：${n8nStatusLabels[detail.n8nStatus] || detail.n8nStatus}`, toneOfStatus(detail.n8nStatus)) : ""}${detail.triggerSource ? tag(`来源：${esc(detail.triggerSource)}`) : ""}<span class="tag">模型：${esc(detail.model || "—")}</span><span class="tag">提示词：${esc(detail.promptVersion || "—")}</span><span class="tag">请求：${esc(detail.requestId || "—")}</span></div></div>
      ${detail.workflowError ? `<p class="notice error"><strong>${esc(detail.workflowErrorCode || "N8N_UNAVAILABLE")}</strong>：${esc(detail.workflowError)}</p>` : ""}
      ${countsBar(detail.counts)}
      <p class="ai-usage-line">${usage ? `实际 Token 用量：${esc(usageText(usage))}（${num(usage.reportedItems)} / ${num((detail.items || []).length)} 条已返回用量）` : "Token 用量：供应商未提供"}</p>
      ${progressBar(detail.counts)}
      ${ai.detailError ? `<p class="notice error">${esc(ai.detailError)}</p>` : ""}
      <div class="ai-tools">
        <label class="ai-filter"><span>状态筛选</span><select id="ai-item-filter" data-focus="filter">${itemFilters.map(([value, label]) => `<option value="${esc(value)}" ${value === ai.filter ? "selected" : ""}>${esc(label)}</option>`).join("")}</select></label>
        <span class="count">${items.length} / ${(detail.items || []).length} 条</span>
      </div>
      ${items.length ? `<div class="ai-item-list" data-scroll="items">${items.map(itemRow).join("")}</div>` : '<p class="ai-muted">当前筛选条件下没有条目。</p>'}
    </section>
    ${item ? `<section class="panel ai-panel ai-review"><div class="ai-review-grid">${sourcePanel(item)}${suggestionPanel(item)}</div></section>` : ""}` : ""}`;
}

function screeningPage() {
  return `${heading("ai-screening", "")}${screeningTabs()}<div id="ai-root">${aiMarkup()}</div>`;
}

function renderScreening() {
  const root = document.getElementById("ai-root");
  if (!root) return;
  const markup = aiMarkup();
  if (markup === lastAiMarkup) return;
  lastAiMarkup = markup;
  const active = document.activeElement;
  const focusKey = active && root.contains(active) ? active.dataset.focus : null;
  const caret = focusKey && typeof active.selectionStart === "number" ? [active.selectionStart, active.selectionEnd] : null;
  const scrolls = {};
  root.querySelectorAll("[data-scroll]").forEach(node => { scrolls[node.dataset.scroll] = node.scrollTop; });
  root.innerHTML = markup;
  root.querySelectorAll("[data-scroll]").forEach(node => { if (scrolls[node.dataset.scroll] != null) node.scrollTop = scrolls[node.dataset.scroll]; });
  if (focusKey) {
    const next = root.querySelector(`[data-focus="${focusKey}"]`);
    if (next) {
      next.focus({ preventScroll: true });
      if (caret && typeof next.setSelectionRange === "function") {
        try { next.setSelectionRange(caret[0], caret[1]); } catch { /* 非文本控件不支持选区 */ }
      }
    }
  }
}

/* ---------- 科研工作流（#workflow）：真实环境健康 + 真实节点流水线 ---------- */

function healthRow(label, tone, value, note = "") {
  return `<div class="wf-health-item"><span class="ai-label">${esc(label)}</span><span class="tag ${tone}">${esc(value)}</span>${note ? `<p class="ai-note">${note}</p>` : ""}</div>`;
}

function healthPanel() {
  const status = wf.status;
  const llmStatus = llm.status;
  const n8nTone = !status ? "" : status.n8nReachable ? "good" : "bad";
  const n8nValue = !status ? (wf.loading ? "正在检查…" : "尚未读取") : status.n8nReachable ? "已启动" : "未启动";
  const n8nNote = status && !status.n8nReachable
    ? `请在项目目录运行 <code>${esc(LAUNCH_COMMANDS)}</code>，启动后点击「刷新状态」。`
    : (status ? `Webhook：<code>${esc(webhookHost(status))}</code>` : "");
  const tokenTone = !status ? "" : status.webhookConfigured ? "good" : "bad";
  const tokenValue = !status ? (wf.loading ? "正在检查…" : "尚未读取") : status.webhookConfigured ? "已配置" : (status.errorCode === "INVALID_WEBHOOK_HOST" ? "Webhook 主机非法" : "缺少鉴权令牌");
  const tokenNote = status && !status.webhookConfigured
    ? `${esc(status.errorCode || "WEBHOOK_NOT_CONFIGURED")}${status.error ? ` · ${esc(status.error)}` : ""}。令牌由启动脚本在本机生成并只保存在后端，绝不会发送到浏览器。`
    : "";
  const llmTone = !llmStatus ? "" : llmStatus.configured ? "good" : "warn";
  const llmValue = !llmStatus ? (llm.loading ? "正在检查…" : "尚未读取") : llmStatus.configured ? `已配置（${llmStatus.model || "未命名模型"}）` : "未配置（仅模拟模式）";
  const llmNote = llmStatus ? `模式：${esc(modeLabel(llmStatus.mode))} · 网关：${esc(llmStatus.endpointHost || "—")}` : "";
  return `<section class="panel ai-panel wf-health">
    <div class="ai-llm-head"><h2>本机环境健康</h2><div class="actions">${btn("刷新状态", "wf-refresh", "", "", wf.loading || llm.loading ? "disabled" : "")}</div></div>
    <div class="wf-health-grid">
      ${healthRow("n8n 服务", n8nTone, n8nValue, n8nNote)}
      ${healthRow("Webhook 鉴权", tokenTone, tokenValue, tokenNote)}
      ${healthRow("真实模型配置", llmTone, llmValue, llmNote)}
    </div>
    ${wf.error ? `<p class="notice error">读取 n8n 状态失败：${esc(wf.error)}</p>` : ""}
    ${llm.error ? `<p class="notice error">读取模型状态失败：${esc(llm.error)}</p>` : ""}
    ${workflowStatusLine()}
  </section>`;
}

function stepCard(step, index, total) {
  const status = step.status || "pending";
  const processed = num(step.processed);
  const stepTotal = num(step.total);
  const arrow = index < total - 1 ? `<span class="wf-arrow" aria-hidden="true">${icon("right", 18)}</span>` : "";
  return `<li class="wf-step" data-step="${esc(step.id || "")}">
    <article class="wf-node ${esc(status)}">
      <header class="wf-node-head"><span class="wf-node-index">${index + 1}</span><h3>${esc(step.label || step.id || "节点")}</h3>${tag(stepStatusLabels[status] || status, toneOfStatus(status))}</header>
      <dl class="ai-meta">
        <dt>处理数量</dt><dd>${processed} / ${stepTotal}</dd>
        <dt>完成时间</dt><dd>${esc(formattedDate(step.completedAt) || "—")}</dd>
        <dt>详情</dt><dd>${esc(step.detail || "—")}</dd>
      </dl>
      ${step.error ? `<p class="wf-node-error">${esc(step.error)}</p>` : ""}
    </article>${arrow}
  </li>`;
}

function workflowMarkup() {
  const detail = ai.detail;
  const steps = Array.isArray(detail?.workflowSteps) ? detail.workflowSteps : [];
  const counts = detail?.counts || {};
  const busy = Boolean(ai.actionBusy);
  const taskId = detail?.taskId || "";
  const pendingReview = (detail?.items || []).filter(item => item.suggestion?.reviewStatus === "pending").length;
  const options = ai.tasks.map(task => `<option value="${esc(task.taskId)}" ${task.taskId === ai.taskId ? "selected" : ""}>${esc(formattedDate(task.createdAt) || task.taskId)} · ${esc(taskStatusLabels[task.status] || task.status)} · ${esc(task.requestId || task.taskId)}</option>`).join("");
  const exportHref = (format) => `/api/tasks/${encodeURIComponent(taskId)}/export?format=${format}`;
  return `${healthPanel()}
    <section class="panel ai-panel">
      <div class="ai-llm-head"><h2>任务选择</h2><div class="actions">${btn("刷新", "ai-refresh", "", "")}</div></div>
      ${ai.listError ? `<p class="notice error">${esc(ai.listError)}</p>` : ""}
      ${ai.tasks.length
        ? `<label class="field wf-task-picker"><span>当前项目的初筛任务（默认最新）</span><select id="wf-task-select" data-focus="wf-task">${options}</select></label>`
        : `<div class="empty ai-empty"><h2>还没有初筛任务</h2><p>回到「AI 初筛」点击「开始 AI 初筛」完成预检并启动，或在 n8n 中手动执行工作流。</p>${btn("前往 AI 初筛", "goto-screening", "review", "soft")}</div>`}
      ${ai.loadingList && !ai.tasks.length ? '<p class="ai-muted">正在加载任务…</p>' : ""}
    </section>
    ${detail ? `<section class="panel ai-panel">
      <div class="ai-detail-head"><h2>执行流水线</h2><div class="ai-badges">${modeBadge(detail.mode)}${tag(taskStatusLabels[detail.status] || detail.status, toneOfStatus(detail.status))}${detail.n8nStatus ? tag(`n8n：${n8nStatusLabels[detail.n8nStatus] || detail.n8nStatus}`, toneOfStatus(detail.n8nStatus)) : ""}${detail.triggerSource ? tag(`来源：${esc(detail.triggerSource)}`) : ""}${detail.cancelRequested ? tag("已请求取消", "info") : ""}<span class="tag">请求：${esc(detail.requestId || "—")}</span></div></div>
      ${detail.workflowError ? `<p class="notice error"><strong>${esc(detail.workflowErrorCode || "N8N_UNAVAILABLE")}</strong>：${esc(detail.workflowError)}</p>` : ""}
      ${progressBar(counts)}
      ${steps.length
        ? `<ol class="wf-pipeline">${steps.map((step, index) => stepCard(step, index, steps.length)).join("")}</ol>`
        : '<p class="notice">后端未返回 workflowSteps，无法展示节点流水线；请刷新任务详情。</p>'}
      <p class="ai-note">节点状态、数量与完成时间全部来自后端真实记录，没有动画或硬编码进度。</p>
    </section>
    <section class="panel ai-panel">
      <h2>快捷操作</h2>
      <div class="actions wf-shortcuts">
        ${btn(`前往人工复核${pendingReview ? `（${pendingReview} 条待复核）` : ""}`, "goto-screening", "review", "primary")}
        ${btn("重试失败文献", "ai-retry-failed", "clock", "", `${num(counts.failed) > 0 && !busy ? "" : "disabled"} data-task="${esc(taskId)}"`)}
        ${btn("取消任务", "ai-cancel-task", "close", "danger", `${isActiveStatus(detail.status) && !busy ? "" : "disabled"} data-task="${esc(taskId)}"`)}
        <a class="btn" href="${exportHref("csv")}" download>${icon("export", 17)}导出 CSV</a>
        <a class="btn" href="${exportHref("json")}" download>${icon("export", 17)}导出 JSON</a>
      </div>
      <p class="ai-note">初筛由本机 n8n 工作流执行；工作台只负责触发、查询与人工复核。</p>
    </section>`
    : (ai.taskId ? `<section class="panel ai-panel"><h2>执行流水线</h2>${ai.loadingDetail ? '<p class="ai-muted">正在加载任务详情…</p>' : ""}${ai.detailError ? `<p class="notice error">${esc(ai.detailError)}</p><div class="actions">${btn("重试加载", "ai-refresh", "", "soft")}</div>` : ""}</section>` : "")}`;
}

function workflowPage() {
  return `${heading("workflow", "")}${screeningTabs()}<div id="ai-root">${workflowMarkup()}</div>`;
}

function renderWorkflow() {
  const root = document.getElementById("ai-root");
  if (!root) return;
  const markup = workflowMarkup();
  if (markup === lastWorkflowMarkup) return;
  lastWorkflowMarkup = markup;
  const active = document.activeElement;
  const focusKey = active && root.contains(active) ? active.dataset.focus : null;
  root.innerHTML = markup;
  if (focusKey) root.querySelector(`[data-focus="${focusKey}"]`)?.focus({ preventScroll: true });
}

/* ---------- P1：智能检索（#smart-search） ---------- */

const strategyFields = [
  ["objects", "研究对象"], ["methods", "研究方法"], ["scenarios", "研究场景"], ["metrics", "核心指标"],
  ["include", "纳入条件"], ["exclude", "排除条件"], ["keywordsZh", "中文关键词"], ["keywordsEn", "英文关键词"],
  ["synonyms", "同义词及相关术语"], ["queryEn", "英文检索式"], ["queryZh", "中文检索式"],
];
const sourceLabels = { openalex: "OpenAlex", crossref: "Crossref", ris: "Zotero / 本地 RIS 文件" };
const runStatusLabels = { completed: "已完成", partial: "部分成功", failed: "已失败" };
const abstractStatusLabels = { available: "已有摘要", enriched: "已补全", needs_abstract: "待补摘要" };
const abstractStatusTones = { available: "good", enriched: "info", needs_abstract: "warn" };
const dedupeStatusLabels = { new: "新增", merged_in_batch: "批次合并", existing_project_match: "已有项目记录", doi_conflict_kept: "DOI 冲突保留" };
const dedupeStatusTones = { new: "good", merged_in_batch: "info", existing_project_match: "warn", doi_conflict_kept: "bad" };

/* 页面首次渲染需要读取 smartSearch，因此必须在 render() 之前初始化。 */
const smartSearch = {
  question: "", strategyMode: "mock", confirmedLive: false,
  strategy: null, strategyTypes: {}, strategyId: null, strategyConfirmed: false, confirmedQueryEn: "", confirmedQueryZh: "", strategyBusy: false, strategyError: null,
  queryEn: "", queryZh: "", yearFrom: "", yearTo: "", limitPerSource: 10,
  sources: { openalex: true, crossref: true, ris: false },
  enrichMissingAbstracts: false, risText: "", risFileName: "",
  runBusy: false, runError: null, activeRun: null, runsHistory: [], historyLoading: false, historyError: null, historyLoaded: false,
  selectedIds: new Set(),
  importBusy: false, importMessage: null, importError: null,
  strategySeq: 0, runSeq: 0, historySeq: 0, importSeq: 0, risSeq: 0,
};

/* 全文证据（#knowledge）状态：切项目时由 resetKnowledge() 整体作废，避免跨项目串数据。 */
const knowledge = {
  status: null, statusLoading: false, statusError: null,
  documents: [], docsLoading: false, docsError: null, docsLoaded: false,
  lastJob: null, jobLoading: false, jobError: null,
  indexBusy: null, indexError: null, indexNotice: null,
  uploadBusy: false, uploadError: null, uploadResult: null,
  linkReportId: "", linkBusy: null, linkError: null,
  linkRowId: null, linkReportIdForRow: "", linkDocs: [], linkDocsLoading: false, linkDocsError: null, linkUploadBusy: false, linkUploadError: null, linkUploadResult: null,
  query: "", topK: 5, searchMode: "hybrid", answerMode: "extractive",
  rerankerMode: "heuristic", responseStyle: "evidence", useExpansion: true, optionsOpen: false,
  sourceFilter: "", yearFrom: "", yearTo: "",
  confirmedLive: false, preview: null, previewBusy: false, previewError: null,
  askBusy: false, askError: null, answer: null, answerId: null, activeEvidence: null, history: [],
  selectedDocIds: new Set(),
  statusSeq: 0, docsSeq: 0, jobSeq: 0, searchSeq: 0, askSeq: 0, pageSeq: 0, uploadSeq: 0,
  timer: null,
};
const pagePreview = { open: false, loading: false, error: null, documentId: null, pageNumber: null, quote: "", filename: "", evidenceIndex: null, page: null, pageCount: null, seq: 0 };
let lastKnowledgeMarkup = null;

/* ---------- P4：Zotero 联动 / 定时同步 / 筛选台账批量获取全文 ---------- */
/* 全部状态挂在 p4 上；切项目时由 resetP4() 整体作废并在途请求令牌全部失效，绝不串项目。 */
const p4 = {
  /* 连接 Zotero */
  status: null, statusLoading: false, statusError: null, statusLoaded: false,
  collections: [], collectionsLoading: false, collectionsError: null, collectionsLoaded: false,
  collectionKey: "",
  items: [], itemsLoading: false, itemsError: null, itemsTotal: 0, itemsStart: 0, itemsLoaded: false, itemsCollectionKey: "",
  bindBusy: false, bindError: null, bindNotice: null,
  authBusy: false, authError: null, authNotice: null,
  /* 获取后自动建索引（项目级增量） */
  autoIndex: false, autoIndexBusy: false, autoIndexError: null, autoIndexNotice: null,
  /* 定时同步（默认关闭） */
  schedules: [], schedulesLoading: false, schedulesError: null, schedulesLoaded: false,
  scheduleOpen: false,
  scheduleDraft: { scheduleId: "", collectionKey: "", intervalPreset: "daily", intervalMinutes: 1440, checkLocal: true, localOnly: false, allowOaDownload: true, allowWriteback: false, autoIndex: true, mode: "local", enabled: false },
  scheduleBusy: false, scheduleError: null, scheduleNotice: null,
  /* 筛选台账：行级勾选与搜索 */
  selectedRowIds: new Set(),
  ledgerQuery: "", ledgerExcludeExcluded: true,
  /* 预览匹配 / 映射确认 */
  matchPreview: null, matchLoading: false, matchError: null,
  mappingBusy: null, mappingError: null, mappingNotice: null,
  /* 从收藏夹补入台账 */
  importPreview: null, importLoading: false, importError: null,
  importBusy: false, importNotice: null, importSelection: new Set(),
  /* 批量获取全文 */
  jobPreview: null, jobPreviewLoading: false, jobPreviewError: null,
  writebackPreview: null, writebackPreviewLoading: false, writebackPreviewError: null,
  jobDialogOpen: false, jobWriteback: false, jobWritebackConfirmed: false, jobPath: "local", jobStartBusy: false, jobStartError: null,
  jobCheckLocal: true, jobLocalOnly: false, jobAllowOa: true, jobAutoIndex: true, jobIncludeExcluded: false, jobOptionsDirty: false,
  jobPreviewKey: "", jobPreviewSnapshot: null, lastJobStartResult: null,
  jobs: [], jobsLoading: false, jobsError: null, jobsLoaded: false,
  jobId: null, jobDetail: null, jobDetailLoading: false, jobDetailError: null,
  jobActionBusy: null, jobActionError: null, jobActionNotice: null,
  timer: null,
  statusSeq: 0, collectionsSeq: 0, itemsSeq: 0, bindSeq: 0, authSeq: 0, autoIndexSeq: 0,
  schedulesSeq: 0, scheduleSaveSeq: 0,
  matchSeq: 0, mappingSeq: 0, importPreviewSeq: 0, importSeq: 0,
  jobPreviewSeq: 0, writebackPreviewSeq: 0, jobStartSeq: 0, jobsSeq: 0, jobDetailSeq: 0, jobActionSeq: 0,
};
const P4_ITEM_PAGE = 50;
let lastP4ScreeningMarkup = null;

const isScreeningLedgerView = () => state.view === "screening";
const p4ProjectId = () => state.project?.id || "";

function stopP4Polling() {
  if (p4.timer) { clearTimeout(p4.timer); p4.timer = null; }
}

function closeP4JobDialog() {
  /* 只有当前确实是 P4 预检弹窗时才关闭，避免误关正在显示的其他对话框。 */
  const isP4Dialog = Boolean(dialog.open && dialog.querySelector('[data-action="p4-close-job"]'));
  p4.jobDialogOpen = false;
  p4.jobStartBusy = false;
  if (isP4Dialog) { modalSubmit = null; dialog.close(); }
}

function unmountP4() {
  stopP4Polling();
  lastP4ScreeningMarkup = null;
  if (p4.jobDialogOpen) closeP4JobDialog();
}

/* 切项目时立即清空全部 P4 状态：Zotero 绑定、预览、批次、勾选与轮询令牌全部作废。 */
function resetP4() {
  unmountP4();
  p4.statusSeq++;
  p4.collectionsSeq++;
  p4.itemsSeq++;
  p4.bindSeq++;
  p4.authSeq++;
  p4.autoIndexSeq++;
  p4.schedulesSeq++;
  p4.scheduleSaveSeq++;
  p4.matchSeq++;
  p4.mappingSeq++;
  p4.importPreviewSeq++;
  p4.importSeq++;
  p4.jobPreviewSeq++;
  p4.writebackPreviewSeq++;
  p4.jobStartSeq++;
  p4.jobsSeq++;
  p4.jobDetailSeq++;
  p4.jobActionSeq++;
  Object.assign(p4, {
    status: null, statusLoading: false, statusError: null, statusLoaded: false,
    collections: [], collectionsLoading: false, collectionsError: null, collectionsLoaded: false,
    collectionKey: "",
    items: [], itemsLoading: false, itemsError: null, itemsTotal: 0, itemsStart: 0, itemsLoaded: false, itemsCollectionKey: "",
    bindBusy: false, bindError: null, bindNotice: null,
    authBusy: false, authError: null, authNotice: null,
    autoIndex: false, autoIndexBusy: false, autoIndexError: null, autoIndexNotice: null,
    schedules: [], schedulesLoading: false, schedulesError: null, schedulesLoaded: false,
    scheduleOpen: false,
    scheduleBusy: false, scheduleError: null, scheduleNotice: null,
    ledgerQuery: "", ledgerExcludeExcluded: true,
    matchPreview: null, matchLoading: false, matchError: null,
    mappingBusy: null, mappingError: null, mappingNotice: null,
    importPreview: null, importLoading: false, importError: null,
    importBusy: false, importNotice: null,
    jobPreview: null, jobPreviewLoading: false, jobPreviewError: null,
    writebackPreview: null, writebackPreviewLoading: false, writebackPreviewError: null,
    jobDialogOpen: false, jobWriteback: false, jobWritebackConfirmed: false, jobPath: "local", jobStartBusy: false, jobStartError: null,
    jobCheckLocal: true, jobLocalOnly: false, jobAllowOa: true, jobAutoIndex: false, jobIncludeExcluded: false, jobOptionsDirty: false,
    jobs: [], jobsLoading: false, jobsError: null, jobsLoaded: false,
    jobId: null, jobDetail: null, jobDetailLoading: false, jobDetailError: null,
    jobActionBusy: null, jobActionError: null, jobActionNotice: null,
  });
  p4.scheduleDraft = { scheduleId: "", collectionKey: "", intervalPreset: "daily", intervalMinutes: 1440, checkLocal: true, localOnly: false, allowOaDownload: true, allowWriteback: false, autoIndex: true, mode: "local", enabled: false };
  p4.jobOptionsDirty = false;
  p4.jobPreviewKey = "";
  p4.jobPreviewSnapshot = null;
  p4.lastJobStartResult = null;
  p4.selectedRowIds = new Set();
  p4.importSelection = new Set();
}

/* ---------- P4.7 请求适配函数：只输出 §8 契约字段，绝不发送旧别名 ---------- */

/* localOnly 优先于一切：仅本地开启时强制不联网 OA 下载，并显式传递 autoIndex。 */
function p4EffectiveOptions(options = {}) {
  const checkLocal = options.checkLocal !== false;
  const localOnly = Boolean(options.localOnly);
  const allowOaDownload = !localOnly && Boolean(options.allowOaDownload);
  return {
    checkLocal,
    localOnly,
    allowOaDownload,
    autoIndex: Boolean(options.autoIndex),
  };
}

function p4SelectedRowIds(options = {}) {
  const ids = Array.isArray(options.rowIds) ? [...options.rowIds] : [...p4.selectedRowIds];
  return [...new Set(ids.map(id => String(id || "")).filter(Boolean))];
}

function p4MatchPreviewPayload(options = {}) {
  const body = { projectId: p4ProjectId(), includeExcluded: Boolean(options.includeExcluded) };
  if (Array.isArray(options.documentIds) && options.documentIds.length) body.documentIds = options.documentIds.map(String);
  else {
    body.rowIds = p4SelectedRowIds(options);
    if (options.scope === "all") body.scope = "all";
    if (options.collectionKey) body.collectionKey = options.collectionKey;
  }
  return body;
}

function p4JobPreviewPayload(options = {}) {
  const effective = p4EffectiveOptions(options);
  return {
    projectId: p4ProjectId(),
    rowIds: p4SelectedRowIds(options),
    ...effective,
    writebackEnabled: Boolean(options.writebackEnabled),
    includeExcluded: Boolean(options.includeExcluded),
    ...(options.writebackTargetSubpath ? { writebackTargetSubpath: options.writebackTargetSubpath } : {}),
  };
}

function p4JobStartPayload(options = {}, requestId = "") {
  return {
    ...p4JobPreviewPayload(options),
    mode: options.mode === "n8n" ? "n8n" : "local",
    writebackConfirmed: Boolean(options.writebackEnabled && options.writebackConfirmed),
    requestId: requestId || `ui-${crypto.randomUUID()}`,
  };
}

function p4WritebackPreviewPayload(options = {}) {
  const body = { projectId: p4ProjectId(), rowIds: p4SelectedRowIds(options) };
  if (options.targetSubpath) body.targetSubpath = options.targetSubpath;
  return body;
}

function p4JobOptionsSnapshot() {
  return p4JobPreviewPayload({
    checkLocal: p4.jobCheckLocal,
    localOnly: p4.jobLocalOnly,
    allowOaDownload: p4.jobAllowOa,
    autoIndex: p4.jobAutoIndex,
    writebackEnabled: p4.jobWriteback,
    includeExcluded: p4.jobIncludeExcluded,
  });
}

function p4JobSnapshotKey(snapshot = p4JobOptionsSnapshot()) {
  return JSON.stringify(snapshot);
}

/* 任一选择、筛选或选项变更：立即作废全部陈旧预览与写回确认，并停止在途旧请求写回。 */
function p4InvalidatePreviews({ clearMatch = true } = {}) {
  p4.matchSeq++;
  p4.jobPreviewSeq++;
  p4.writebackPreviewSeq++;
  if (clearMatch) { p4.matchPreview = null; p4.matchError = null; p4.matchLoading = false; }
  p4.jobPreview = null;
  p4.jobPreviewLoading = false;
  p4.jobPreviewError = null;
  p4.writebackPreview = null;
  p4.writebackPreviewLoading = false;
  p4.writebackPreviewError = null;
  p4.jobWritebackConfirmed = false;
  p4.jobOptionsDirty = true;
  p4.jobStartError = null;
}

/* 只展示后端返回的状态；任何字段缺失都显示「未检测」，绝不推测为已连接。 */
function p4ZoteroField(...keys) {
  const source = p4.status && typeof p4.status === "object" ? p4.status : {};
  for (const key of keys) {
    const value = source[key];
    if (value !== undefined && value !== null && value !== "") return value;
  }
  return null;
}

function p4ServiceState() {
  const raw = p4ZoteroField("service", "serviceStatus", "online", "reachable");
  if (typeof raw === "boolean") return raw ? "online" : "offline";
  const text = String(raw ?? "").toLowerCase();
  if (["online", "ok", "reachable", "running", "true"].includes(text)) return "online";
  if (["offline", "unreachable", "down", "false"].includes(text)) return "offline";
  return p4.status ? "offline" : "unknown";
}

function p4ReadState() {
  const raw = String(p4ZoteroField("readAllowed", "readPermission", "read", "readStatus", "apiPermission") ?? "").toLowerCase();
  if (["allowed", "ok", "granted", "true"].includes(raw)) return "allowed";
  if (["forbidden", "403", "denied", "blocked", "false"].includes(raw)) return "forbidden";
  if (p4.status && Number(p4ZoteroField("httpStatus", "statusCode")) === 403) return "forbidden";
  return "unknown";
}

function p4WriteState() {
  const raw = String(p4ZoteroField("writeAuth", "writeAuthorization", "write", "authorization") ?? "").toLowerCase();
  if (["once", "single", "one_time", "one-time"].includes(raw)) return "once";
  if (["persistent", "permanent", "granted"].includes(raw)) return "persistent";
  if (["denied", "rejected", "refused"].includes(raw)) return "denied";
  if (["expired"].includes(raw)) return "expired";
  return "none";
}

function p4BoundCollection() {
  const binding = p4ZoteroField("binding", "boundCollection");
  if (binding && typeof binding === "object") return binding;
  const key = p4ZoteroField("collectionKey", "boundCollectionKey");
  return key ? { collectionKey: String(key), collectionName: String(p4ZoteroField("collectionName", "boundCollectionName") || "") } : null;
}

function p4ServerChanged() {
  return p4ZoteroField("serverChanged") === true;
}

/* zotero://select/... 只允许后端给的字符串，且必须是 zotero 协议，绝不接受其它协议。 */
function p4ZoteroUrl(value) {
  const text = String(value ?? "").trim();
  if (!text) return "";
  try {
    const parsed = new URL(text);
    return parsed.protocol === "zotero:" ? parsed.href : "";
  } catch {
    return "";
  }
}

function p4CollectionLabel(collection) {
  if (!collection || typeof collection !== "object") return "（未命名收藏夹）";
  const name = textOf(pick(collection, "name", "collectionName", "title") || "");
  const key = textOf(pick(collection, "key", "collectionKey", "id") || "");
  return name ? `${name}${key ? ` · ${key}` : ""}` : key || "（未命名收藏夹）";
}

function p4CollectionKeyOf(collection) {
  return textOf(pick(collection, "key", "collectionKey", "id") || "");
}

function p4CollectionItems(collection) {
  const count = pick(collection, "itemCount", "items", "numItems", "count");
  return count == null ? null : num(count);
}

async function p4LoadStatus({ silent = false } = {}) {
  const projectId = p4ProjectId();
  if (!projectId) return;
  const seq = ++p4.statusSeq;
  if (!silent) { p4.statusLoading = true; p4RenderAll(); }
  try {
    const status = await request(`/api/zotero/status?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== p4.statusSeq || p4ProjectId() !== projectId) return;
    p4.status = status && typeof status === "object" ? status : {};
    p4.statusError = null;
    p4.statusLoaded = true;
    const bound = p4BoundCollection();
    if (bound && !p4.collectionKey) p4.collectionKey = textOf(pick(bound, "collectionKey", "key") || "");
    if (typeof p4.status.autoIndex === "boolean") p4.autoIndex = p4.status.autoIndex;
  } catch (error) {
    if (seq !== p4.statusSeq || p4ProjectId() !== projectId) return;
    p4.status = null;
    p4.statusLoaded = true;
    p4.statusError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.statusSeq || p4ProjectId() !== projectId) return;
  p4.statusLoading = false;
  p4RenderAll();
}

async function p4LoadCollections() {
  const projectId = p4ProjectId();
  if (!projectId) return;
  const seq = ++p4.collectionsSeq;
  p4.collectionsLoading = true;
  p4.collectionsError = null;
  p4RenderAll();
  try {
    const result = await request(`/api/zotero/collections?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== p4.collectionsSeq || p4ProjectId() !== projectId) return;
    const list = Array.isArray(result) ? result : objectList(result?.collections);
    p4.collections = list.filter(entry => entry && typeof entry === "object");
    p4.collectionsLoaded = true;
    p4.collectionsError = null;
  } catch (error) {
    if (seq !== p4.collectionsSeq || p4ProjectId() !== projectId) return;
    p4.collections = [];
    p4.collectionsLoaded = true;
    p4.collectionsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.collectionsSeq || p4ProjectId() !== projectId) return;
  p4.collectionsLoading = false;
  p4RenderAll();
}

/* 预览只读取收藏夹顶层文献：不下载、不写库、不改台账。 */
async function p4LoadItems({ start = 0 } = {}) {
  const projectId = p4ProjectId();
  const collectionKey = p4.collectionKey;
  if (!projectId || !collectionKey) return;
  const seq = ++p4.itemsSeq;
  p4.itemsLoading = true;
  p4.itemsError = null;
  p4RenderAll();
  const query = new URLSearchParams({ projectId, collectionKey, start: String(Math.max(0, num(start))), limit: String(P4_ITEM_PAGE) });
  try {
    const result = await request(`/api/zotero/items?${query.toString()}`);
    if (seq !== p4.itemsSeq || p4ProjectId() !== projectId) return;
    const list = Array.isArray(result) ? result : objectList(result?.items);
    p4.items = list.filter(entry => entry && typeof entry === "object");
    p4.itemsTotal = num(pick(result, "total", "totalResults", "count")) || p4.items.length;
    p4.itemsStart = Math.max(0, num(start));
    p4.itemsCollectionKey = collectionKey;
    p4.itemsLoaded = true;
  } catch (error) {
    if (seq !== p4.itemsSeq || p4ProjectId() !== projectId) return;
    p4.items = [];
    p4.itemsLoaded = true;
    p4.itemsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.itemsSeq || p4ProjectId() !== projectId) return;
  p4.itemsLoading = false;
  p4RenderAll();
}

async function p4Bind(unbind = false) {
  const projectId = p4ProjectId();
  if (!projectId || p4.bindBusy) return;
  if (!unbind && !p4.collectionKey) {
    p4.bindError = "请先选择一个个人库收藏夹。";
    p4RenderAll();
    return;
  }
  if (unbind && !window.confirm("解绑只移除本项目与该收藏夹的绑定，不会删除 Zotero 中的任何文献、附件或本机已入库的 PDF。确认解绑？")) return;
  const seq = ++p4.bindSeq;
  p4.bindBusy = true;
  p4.bindError = null;
  p4.bindNotice = null;
  p4RenderAll();
  try {
    const body = unbind ? { projectId } : { projectId, collectionKey: p4.collectionKey };
    const result = await request(unbind ? "/api/zotero/unbind" : "/api/zotero/bind", "POST", body);
    if (seq !== p4.bindSeq || p4ProjectId() !== projectId) return;
    p4.bindNotice = unbind
      ? "已解除绑定：Zotero 中的文献与附件完全未改动，本机已入库的 PDF 也保留。"
      : "已绑定该收藏夹；预览与后续批量任务只读取你明确选择的收藏夹。";
    if (unbind) { p4.items = []; p4.itemsLoaded = false; p4.itemsTotal = 0; p4.itemsStart = 0; p4.itemsCollectionKey = ""; }
    if (result && typeof result === "object" && result.status) p4.status = { ...(p4.status || {}), ...result.status };
  } catch (error) {
    if (seq !== p4.bindSeq || p4ProjectId() !== projectId) return;
    p4.bindError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.bindSeq || p4ProjectId() !== projectId) return;
  p4.bindBusy = false;
  p4RenderAll();
  await p4LoadStatus({ silent: true });
}

/* 授权与撤销：密钥只在后端持有，前端既不显示也不存储任何 raw key。 */
async function p4Authorize(revoke = false) {
  const projectId = p4ProjectId();
  if (!projectId || p4.authBusy) return;
  const seq = ++p4.authSeq;
  p4.authBusy = true;
  p4.authError = null;
  p4.authNotice = null;
  p4RenderAll();
  try {
    const result = await request(revoke ? "/api/zotero/authorize/revoke" : "/api/zotero/authorize", "POST", { projectId });
    if (seq !== p4.authSeq || p4ProjectId() !== projectId) return;
    p4.authNotice = revoke
      ? "已撤销写入授权；后续写回会暂停，直到你重新授权。"
      : `已请求写入授权${result?.writeAuth ? `（当前：${textOf(result.writeAuth)}）` : ""}。密钥仅保存在后端内存，不会发送到浏览器。`;
    if (result && typeof result === "object" && result.status) p4.status = { ...(p4.status || {}), ...result.status };
  } catch (error) {
    if (seq !== p4.authSeq || p4ProjectId() !== projectId) return;
    p4.authError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.authSeq || p4ProjectId() !== projectId) return;
  p4.authBusy = false;
  p4RenderAll();
  await p4LoadStatus({ silent: true });
}

/* 「获取后自动建索引」必须由后端持久化到当前项目；保存失败时回滚开关，绝不假装已生效。 */
async function p4SetAutoIndex(enabled) {
  const projectId = p4ProjectId();
  if (!projectId || p4.autoIndexBusy) return;
  const previous = p4.autoIndex;
  const seq = ++p4.autoIndexSeq;
  p4.autoIndexBusy = true;
  p4.autoIndex = Boolean(enabled);
  p4.jobAutoIndex = Boolean(enabled);
  p4.autoIndexError = null;
  p4.autoIndexNotice = null;
  p4InvalidatePreviews();
  p4RenderAll();
  try {
    const result = await request("/api/fulltext/settings", "POST", { projectId, autoIndex: Boolean(enabled) });
    if (seq !== p4.autoIndexSeq || p4ProjectId() !== projectId) return;
    p4.autoIndex = typeof result?.autoIndex === "boolean" ? result.autoIndex : Boolean(enabled);
    p4.jobAutoIndex = p4.autoIndex;
    p4.autoIndexNotice = p4.autoIndex
      ? "已开启：批次结束后只对新增或变化且可解析的文档执行项目级增量索引，不会每篇触发全库重建。"
      : "已关闭：批次结束后不会自动建索引，需在「项目与知识库」手动增量建索引。";
  } catch (error) {
    if (seq !== p4.autoIndexSeq || p4ProjectId() !== projectId) return;
    p4.autoIndex = previous;
    p4.jobAutoIndex = previous;
    p4.autoIndexError = `未能保存到后端，已恢复原设置：${error.code ? `${error.code} · ${error.message}` : error.message}`;
  }
  if (seq !== p4.autoIndexSeq || p4ProjectId() !== projectId) return;
  p4.autoIndexBusy = false;
  p4RenderAll();
}

async function p4LoadSchedules() {
  const projectId = p4ProjectId();
  if (!projectId) return;
  const seq = ++p4.schedulesSeq;
  p4.schedulesLoading = true;
  p4.schedulesError = null;
  p4RenderAll();
  try {
    const result = await request(`/api/fulltext/schedules?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== p4.schedulesSeq || p4ProjectId() !== projectId) return;
    const list = Array.isArray(result) ? result : objectList(result?.schedules);
    p4.schedules = list.filter(entry => entry && typeof entry === "object");
    p4.schedulesLoaded = true;
  } catch (error) {
    if (seq !== p4.schedulesSeq || p4ProjectId() !== projectId) return;
    p4.schedules = [];
    p4.schedulesLoaded = true;
    p4.schedulesError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.schedulesSeq || p4ProjectId() !== projectId) return;
  p4.schedulesLoading = false;
  p4RenderAll();
}

const P4_INTERVAL_PRESETS = { hourly: 60, every6h: 360, daily: 1440, weekly: 10080 };
const P4_INTERVAL_OPTIONS = [
  ["hourly", "每小时（60 分钟）"],
  ["every6h", "每 6 小时（360 分钟）"],
  ["daily", "每天（1440 分钟）"],
  ["weekly", "每周（10080 分钟）"],
  ["custom", "自定义分钟"],
];

function p4IntervalPresetOf(minutes) {
  const match = Object.entries(P4_INTERVAL_PRESETS).find(([, value]) => value === minutes);
  return match ? match[0] : "custom";
}

function p4ScheduleMinutesOf(draft) {
  return draft.intervalPreset === "custom" ? Number(draft.intervalMinutes) : Number(P4_INTERVAL_PRESETS[draft.intervalPreset] ?? draft.intervalMinutes);
}

function p4ScheduleDraftFromRecord(schedule) {
  const minutes = Number(schedule?.intervalMinutes) >= 1 ? Math.trunc(Number(schedule.intervalMinutes)) : 1440;
  return {
    scheduleId: textOf(schedule?.scheduleId || ""),
    collectionKey: textOf(schedule?.collectionKey || ""),
    intervalPreset: p4IntervalPresetOf(minutes),
    intervalMinutes: minutes,
    checkLocal: schedule?.checkLocal !== false,
    localOnly: Boolean(schedule?.localOnly),
    allowOaDownload: schedule?.allowOaDownload === true && !schedule?.localOnly,
    allowWriteback: Boolean(schedule?.allowWriteback),
    autoIndex: schedule?.autoIndex !== false,
    mode: schedule?.mode === "n8n" ? "n8n" : "local",
    enabled: Boolean(schedule?.enabled),
  };
}

/* 定时同步适配函数：严格输出 intervalMinutes（整数 ≥ 1）、mode、checkLocal、localOnly、allowOaDownload、allowWriteback、autoIndex；编辑必带 scheduleId。 */
function p4SchedulePayload(draft) {
  const merged = draft || {};
  const minutes = p4ScheduleMinutesOf(merged);
  const body = {
    projectId: p4ProjectId(),
    collectionKey: textOf(merged.collectionKey || ""),
    enabled: Boolean(merged.enabled),
    intervalMinutes: Number.isFinite(minutes) ? minutes : NaN,
    checkLocal: Boolean(merged.checkLocal),
    localOnly: Boolean(merged.localOnly),
    allowOaDownload: !merged.localOnly && Boolean(merged.allowOaDownload),
    allowWriteback: Boolean(merged.allowWriteback),
    autoIndex: Boolean(merged.autoIndex),
    mode: merged.mode === "n8n" ? "n8n" : "local",
  };
  const scheduleId = textOf(merged.scheduleId || "").trim();
  if (scheduleId) body.scheduleId = scheduleId;
  return body;
}

function p4ValidateScheduleBody(body) {
  if (!Number.isInteger(body.intervalMinutes) || body.intervalMinutes < 1 || body.intervalMinutes > 43200) {
    return "同步周期须为 1 到 43200（30 天）之间的整数分钟。";
  }
  return "";
}

async function p4SaveSchedule(overrides = null) {
  const projectId = p4ProjectId();
  if (!projectId || p4.scheduleBusy) return;
  const draft = overrides ? { ...p4ScheduleDraftFromRecord(overrides) } : p4.scheduleDraft;
  const body = p4SchedulePayload(draft);
  if (!body.collectionKey) {
    p4.scheduleError = "请先选择要同步的收藏夹。";
    p4RenderAll();
    return;
  }
  const validationError = p4ValidateScheduleBody(body);
  if (validationError) {
    p4.scheduleError = validationError;
    p4RenderAll();
    return;
  }
  const seq = ++p4.scheduleSaveSeq;
  p4.scheduleBusy = true;
  p4.scheduleError = null;
  p4.scheduleNotice = null;
  p4RenderAll();
  try {
    const saved = await request("/api/fulltext/schedules", "POST", body);
    if (seq !== p4.scheduleSaveSeq || p4ProjectId() !== projectId) return;
    if (saved && typeof saved === "object" && saved.scheduleId) p4.scheduleDraft = p4ScheduleDraftFromRecord(saved);
    p4.scheduleNotice = body.enabled
      ? "定时同步已保存。注意：本机服务关闭期间不会执行任何同步。"
      : "已保存为停用状态：定时同步默认关闭，需你显式开启。";
  } catch (error) {
    if (seq !== p4.scheduleSaveSeq || p4ProjectId() !== projectId) return;
    p4.scheduleError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.scheduleSaveSeq || p4ProjectId() !== projectId) return;
  p4.scheduleBusy = false;
  p4RenderAll();
  await p4LoadSchedules();
}

function p4EditSchedule(scheduleId) {
  const schedule = p4.schedules.find(item => textOf(item?.scheduleId) === scheduleId);
  if (!schedule) return;
  p4.scheduleDraft = p4ScheduleDraftFromRecord(schedule);
  p4.scheduleError = null;
  p4.scheduleNotice = `正在编辑计划 ${scheduleId}，保存时会携带 scheduleId 更新原配置。`;
  p4RenderAll();
}

function p4NewScheduleDraft() {
  p4.scheduleDraft = { scheduleId: "", collectionKey: p4BoundCollection()?.collectionKey || p4.collectionKey || "", intervalPreset: "daily", intervalMinutes: 1440, checkLocal: true, localOnly: false, allowOaDownload: true, allowWriteback: false, autoIndex: p4.autoIndex, mode: "local", enabled: false };
  p4.scheduleError = null;
  p4.scheduleNotice = null;
  p4RenderAll();
}

/* ---------- P4：筛选台账选择范围 ---------- */

/* P4 选择范围 = 现有筛选结果再叠加 P4 搜索与「默认排除已排除记录」。 */
function p4LedgerScopeRows() {
  const rows = filteredRows("screening");
  const term = p4.ledgerQuery.trim().toLowerCase();
  return rows.filter(row => {
    if (p4.ledgerExcludeExcluded && (row.fullDecision === "排除" || row.abstractDecision === "排除")) return false;
    if (!term) return true;
    return [row.reportId, row.studyId, row.title, row.identifier, row.batch].some(value => String(value ?? "").toLowerCase().includes(term));
  });
}

function p4SelectedRows() {
  const rows = state.project?.screening || [];
  return rows.filter(row => row && p4.selectedRowIds.has(row.id));
}

function p4SelectedExcludedCount() {
  return p4SelectedRows().filter(row => row.fullDecision === "排除" || row.abstractDecision === "排除").length;
}

function p4PruneSelection() {
  const valid = new Set((state.project?.screening || []).map(row => row.id));
  p4.selectedRowIds = new Set([...p4.selectedRowIds].filter(id => valid.has(id)));
}

function p4SelectScope() {
  p4PruneSelection();
  p4.selectedRowIds = new Set(p4LedgerScopeRows().map(row => row.id).filter(Boolean));
  p4InvalidatePreviews();
  p4RenderAll();
  updateRecords();
}

function p4ClearSelection() {
  p4.selectedRowIds = new Set();
  p4InvalidatePreviews();
  p4RenderAll();
  updateRecords();
}

/* ---------- P4：预览匹配与映射 ---------- */

async function p4PreviewMatch({ documentIds = null } = {}) {
  const projectId = p4ProjectId();
  if (!projectId || p4.matchLoading) return;
  const rowIds = [...p4.selectedRowIds].filter(Boolean);
  if (!documentIds && !rowIds.length) {
    p4.matchError = "请先勾选至少一条台账记录。";
    p4RenderAll();
    return;
  }
  const seq = ++p4.matchSeq;
  p4.matchLoading = true;
  p4.matchError = null;
  p4.matchPreview = null;
  p4.mappingError = null;
  p4.mappingNotice = null;
  p4RenderAll();
  try {
    /* rowIds 一律是筛选行 row.id，绝不用 reportId；绝不附加 scope:"all"。 */
    const body = p4MatchPreviewPayload({
      documentIds: documentIds || null,
      rowIds,
      includeExcluded: !p4.ledgerExcludeExcluded,
    });
    const result = await request("/api/fulltext/match/preview", "POST", body);
    if (seq !== p4.matchSeq || p4ProjectId() !== projectId) return;
    p4.matchPreview = result && typeof result === "object" ? result : {};
  } catch (error) {
    if (seq !== p4.matchSeq || p4ProjectId() !== projectId) return;
    p4.matchError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.matchSeq || p4ProjectId() !== projectId) return;
  p4.matchLoading = false;
  p4RenderAll();
  if (documentIds) {
    notify(p4.matchError ? `重新匹配失败：${p4.matchError}` : "已重新匹配该文档，请在「筛选台账」的匹配预览中核对。", Boolean(p4.matchError));
  }
}

function p4MatchEntries() {
  const preview = p4.matchPreview;
  if (!preview || typeof preview !== "object") return [];
  const list = Array.isArray(preview.items) ? preview.items : Array.isArray(preview.matches) ? preview.matches : Array.isArray(preview.rows) ? preview.rows : [];
  return list.filter(entry => entry && typeof entry === "object");
}

function p4MatchSummaryCount(preview, keys, fallback = 0) {
  const summary = preview?.summary && typeof preview.summary === "object" ? preview.summary : {};
  return num(pick(summary, ...keys) ?? pick(preview || {}, ...keys) ?? fallback);
}

async function p4MappingAction(kind, entry) {
  const projectId = p4ProjectId();
  if (!projectId || p4.mappingBusy) return;
  const rowId = textOf(pick(entry, "screeningRowId", "screening_row_id", "rowId") || "");
  const itemKey = textOf(pick(entry, "itemKey", "item_key", "zoteroItemKey") || "");
  const attachmentKey = textOf(pick(entry, "attachmentKey", "attachment_key") || "");
  const mappingId = textOf(pick(entry, "mappingId", "mapping_id", "id") || "");
  if (kind === "confirm" && !mappingId && !rowId && !itemKey) {
    p4.mappingError = "这条匹配缺少可提交的标识（映射 ID / 台账行 / 条目键），请重新预览匹配。";
    p4RenderAll();
    return;
  }
  if (kind === "detach" && !mappingId) {
    p4.mappingError = "这条映射缺少映射 ID，无法解除；请重新预览匹配后再试。";
    p4RenderAll();
    return;
  }
  if (kind === "confirm" && !window.confirm("确认这条映射？确认后会把该 PDF 关联到对应台账行，重复执行不会产生重复关联。")) return;
  if (kind === "detach" && !window.confirm("解除这条映射？PDF 仍保留在项目知识库中，台账人工纳排决定不受影响。")) return;
  const seq = ++p4.mappingSeq;
  p4.mappingBusy = `${kind}:${mappingId || rowId || itemKey}`;
  p4.mappingError = null;
  p4.mappingNotice = null;
  p4RenderAll();
  try {
    await request(kind === "confirm" ? "/api/fulltext/mappings/confirm" : "/api/fulltext/mappings/detach", "POST", {
      projectId, mappingId, screeningRowId: rowId, itemKey, attachmentKey,
    });
    if (seq !== p4.mappingSeq || p4ProjectId() !== projectId) return;
    p4.mappingNotice = kind === "confirm" ? "已确认映射。" : "已解除映射，PDF 本身保留。";
  } catch (error) {
    if (seq !== p4.mappingSeq || p4ProjectId() !== projectId) return;
    p4.mappingError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.mappingSeq || p4ProjectId() !== projectId) return;
  p4.mappingBusy = null;
  p4RenderAll();
  await p4PreviewMatch();
  if (isKnowledgeView() || isScreeningLedgerView()) await loadDocuments();
}

/* ---------- P4：从收藏夹补入台账（先预览去重，再显式确认） ---------- */

async function p4PreviewImport() {
  const projectId = p4ProjectId();
  if (!projectId || p4.importLoading) return;
  const collectionKey = p4.collectionKey || textOf(pick(p4BoundCollection() || {}, "collectionKey", "key") || "");
  if (!collectionKey) {
    p4.importError = "请先在「全文证据 → 连接 Zotero」选择一个收藏夹。";
    p4RenderAll();
    return;
  }
  const seq = ++p4.importPreviewSeq;
  p4.importLoading = true;
  p4.importError = null;
  p4.importNotice = null;
  p4.importPreview = null;
  p4.importSelection = new Set();
  p4RenderAll();
  try {
    const result = await request("/api/fulltext/import-from-zotero", "POST", { projectId, collectionKey, itemKeys: [], preview: true });
    if (seq !== p4.importPreviewSeq || p4ProjectId() !== projectId) return;
    p4.importPreview = result && typeof result === "object" ? result : {};
    /* 默认只勾选后端标记为可新增的条目；重复项绝不默认选中。 */
    p4.importSelection = new Set(p4ImportEntries().filter(entry => !p4ImportDuplicate(entry)).map(p4ImportKeyOf).filter(Boolean));
  } catch (error) {
    if (seq !== p4.importPreviewSeq || p4ProjectId() !== projectId) return;
    p4.importPreview = null;
    p4.importError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.importPreviewSeq || p4ProjectId() !== projectId) return;
  p4.importLoading = false;
  p4RenderAll();
}

function p4ImportEntries() {
  const preview = p4.importPreview;
  if (!preview || typeof preview !== "object") return [];
  const byKey = new Map();
  const push = (list, forcedDuplicate) => {
    for (const entry of objectList(list)) {
      const key = p4ImportKeyOf(entry);
      if (!key || byKey.has(key)) continue;
      byKey.set(key, forcedDuplicate ? { ...entry, duplicate: true } : entry);
    }
  };
  if (Array.isArray(preview.candidates) || Array.isArray(preview.duplicates) || Array.isArray(preview.skipped)) {
    push(preview.candidates || preview.items || preview.entries);
    push(preview.duplicates || preview.skipped, true);
  } else push(preview.items || preview.entries);
  return [...byKey.values()];
}

function p4ImportKeyOf(entry) {
  return textOf(pick(entry, "itemKey", "item_key", "zoteroItemKey", "id") || "");
}

function p4ImportDuplicate(entry) {
  return entry?.duplicate === true || entry?.existsInProject === true || Boolean(pick(entry, "reason", "skipReason")) || ["duplicate", "doi_duplicate", "reference_duplicate", "duplicate_within_zotero"].includes(textOf(pick(entry, "dedupeStatus", "status") || ""));
}

async function p4ConfirmImport() {
  const projectId = p4ProjectId();
  if (!projectId || p4.importBusy) return;
  if (!p4.importPreview) {
    p4.importError = "请先预览去重结果，再确认导入。";
    p4RenderAll();
    return;
  }
  const collectionKey = p4.collectionKey || textOf(pick(p4BoundCollection() || {}, "collectionKey", "key") || "");
  const itemKeys = [...p4.importSelection];
  const revision = p4.importPreview.revision;
  if (!itemKeys.length) {
    p4.importError = "请至少勾选一条要补入台账的条目。";
    p4RenderAll();
    return;
  }
  if (revision === undefined || revision === null) {
    p4.importError = "预览结果缺少 revision，请重新点击「从收藏夹补入台账」获取最新预览。";
    p4.importPreview = null;
    p4.importSelection = new Set();
    p4RenderAll();
    return;
  }
  if (!window.confirm(`确认把选中的 ${itemKeys.length} 条补入台账？只导入你勾选的条目，绝不会静默导入整个收藏夹。`)) return;
  const seq = ++p4.importSeq;
  p4.importBusy = true;
  p4.importError = null;
  p4.importNotice = null;
  p4RenderAll();
  let imported = false;
  try {
    const result = await request("/api/fulltext/import-from-zotero", "POST", { projectId, collectionKey, itemKeys, confirmed: true, revision });
    if (seq !== p4.importSeq || p4ProjectId() !== projectId) return;
    imported = true;
    const skippedValue = pick(result, "skipped", "skippedCount");
    const skippedCount = Array.isArray(skippedValue) ? skippedValue.length : num(skippedValue ?? (Array.isArray(result?.duplicates) ? result.duplicates.length : 0));
    p4.importNotice = `已补入 ${num(pick(result, "imported", "added", "count"))} 条，跳过 ${skippedCount} 条重复。`;
    p4.importPreview = null;
    p4.importSelection = new Set();
  } catch (error) {
    if (seq !== p4.importSeq || p4ProjectId() !== projectId) return;
    if (error.status === 409 || error.code === "VERSION_CONFLICT") {
      p4.importPreview = null;
      p4.importSelection = new Set();
      p4.importError = "409 VERSION_CONFLICT：项目数据在预览后已发生变化，旧预览已作废。请重新点击「从收藏夹补入台账」预览最新去重结果后再确认导入。";
    } else {
      p4.importError = error.code ? `${error.code} · ${error.message}` : error.message;
    }
  }
  if (seq !== p4.importSeq || p4ProjectId() !== projectId) return;
  p4.importBusy = false;
  p4RenderAll();
  /* 台账变化后必须回读项目，绝不用本地拼接的数据冒充后端结果。 */
  if (imported) {
    try { await refreshProject(projectId); } catch { /* 回读失败时保留原界面与错误提示 */ }
    if (state.view === "screening") render();
  }
}

/* ---------- P4：批量获取全文（预检 → 确认 → 进度） ---------- */

async function p4OpenJobDialog() {
  const projectId = p4ProjectId();
  if (!projectId || p4.jobPreviewLoading) return;
  const rowIds = [...p4.selectedRowIds].filter(Boolean);
  if (!rowIds.length) {
    notify("请先勾选至少一条台账记录。", true);
    return;
  }
  p4.jobDialogOpen = true;
  p4.jobWriteback = false;
  p4.jobWritebackConfirmed = false;
  p4.jobPath = "local";
  p4.jobCheckLocal = true;
  p4.jobLocalOnly = false;
  p4.jobAllowOa = true;
  p4.jobAutoIndex = Boolean(p4.autoIndex);
  p4.jobIncludeExcluded = !p4.ledgerExcludeExcluded;
  p4.jobOptionsDirty = false;
  p4.jobPreviewKey = "";
  p4.jobPreviewSnapshot = null;
  p4.jobStartError = null;
  p4.writebackPreview = null;
  p4.writebackPreviewError = null;
  p4.jobPreview = null;
  p4.jobPreviewError = null;
  showP4JobDialog();
  await p4LoadJobPreview();
}

/* 当前预览是否与当前行选择及选项快照完全一致；不一致则禁止启动。 */
function p4JobPreviewFresh() {
  const snapshot = p4JobOptionsSnapshot();
  if (!p4.jobPreview || p4.jobOptionsDirty || p4.jobPreviewLoading) return false;
  if (p4.jobPreviewKey !== p4JobSnapshotKey(snapshot)) return false;
  const previewed = (p4.jobPreviewSnapshot?.rowIds || []).slice().sort().join("|");
  const selected = snapshot.rowIds.slice().sort().join("|");
  return previewed === selected;
}

function p4ActiveWritebackPreview() {
  if (p4.writebackPreview) return p4.writebackPreview;
  const embedded = p4.jobPreview?.writebackPreview || p4.jobPreview?.writeback;
  return embedded && typeof embedded === "object" && !embedded.error ? embedded : null;
}

async function p4LoadJobPreview() {
  const projectId = p4ProjectId();
  if (!projectId || !p4.jobDialogOpen) return;
  const snapshot = p4JobOptionsSnapshot();
  if (!snapshot.rowIds.length) {
    p4.jobPreview = null;
    p4.jobPreviewError = "未选择台账行，请先关闭弹窗并勾选至少一条记录。";
    showP4JobDialog();
    return;
  }
  const seq = ++p4.jobPreviewSeq;
  p4.jobPreviewLoading = true;
  p4.jobPreviewError = null;
  p4.jobPreview = null;
  showP4JobDialog();
  try {
    const result = await request("/api/fulltext/jobs/preview", "POST", snapshot);
    if (seq !== p4.jobPreviewSeq || p4ProjectId() !== projectId || !p4.jobDialogOpen) return;
    p4.jobPreview = result && typeof result === "object" ? result : {};
    p4.jobPreviewSnapshot = snapshot;
    p4.jobPreviewKey = p4JobSnapshotKey(snapshot);
    p4.jobOptionsDirty = false;
  } catch (error) {
    if (seq !== p4.jobPreviewSeq || p4ProjectId() !== projectId || !p4.jobDialogOpen) return;
    p4.jobPreview = null;
    p4.jobPreviewKey = "";
    p4.jobPreviewError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.jobPreviewSeq || p4ProjectId() !== projectId || !p4.jobDialogOpen) return;
  p4.jobPreviewLoading = false;
  showP4JobDialog();
  if (p4.jobWriteback && !p4.writebackPreview) await p4LoadWritebackPreview();
}

/* 写回默认关闭；一旦开启必须先展示新增/复用/附件数，再由用户二次勾选确认。 */
async function p4LoadWritebackPreview() {
  const projectId = p4ProjectId();
  if (!projectId || !p4.jobDialogOpen || !p4.jobWriteback) return;
  const rowIds = p4SelectedRowIds();
  if (!rowIds.length) return;
  const seq = ++p4.writebackPreviewSeq;
  p4.writebackPreviewLoading = true;
  p4.writebackPreviewError = null;
  p4.writebackPreview = null;
  showP4JobDialog();
  try {
    const result = await request("/api/fulltext/writeback/preview", "POST", p4WritebackPreviewPayload({ rowIds }));
    if (seq !== p4.writebackPreviewSeq || p4ProjectId() !== projectId || !p4.jobDialogOpen) return;
    p4.writebackPreview = result && typeof result === "object" ? result : {};
  } catch (error) {
    if (seq !== p4.writebackPreviewSeq || p4ProjectId() !== projectId || !p4.jobDialogOpen) return;
    p4.writebackPreview = null;
    p4.writebackPreviewError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.writebackPreviewSeq || p4ProjectId() !== projectId || !p4.jobDialogOpen) return;
  p4.writebackPreviewLoading = false;
  showP4JobDialog();
}

async function p4StartJob() {
  const projectId = p4ProjectId();
  if (!projectId || p4.jobStartBusy) return;
  if (!p4SelectedRowIds().length) {
    p4.jobStartError = "未勾选台账行，无法启动。";
    showP4JobDialog();
    return;
  }
  if (!p4JobPreviewFresh()) {
    p4.jobStartError = "选项或勾选范围已变更，当前预检结果已失效：请重新预检后再开始获取。";
    showP4JobDialog();
    return;
  }
  const writebackPreview = p4ActiveWritebackPreview();
  if (p4.jobWriteback && !p4.jobWritebackConfirmed) {
    p4.jobStartError = "已开启写回 Zotero：请先核对写回预览并勾选确认框。";
    showP4JobDialog();
    return;
  }
  if (p4.jobWriteback && (!writebackPreview || p4.writebackPreviewLoading)) {
    p4.jobStartError = "写回预览尚未返回，无法启动。";
    showP4JobDialog();
    return;
  }
  const seq = ++p4.jobStartSeq;
  /* 预览与执行共用同一份选项快照（仅按契约追加 mode、writebackConfirmed、requestId）。 */
  const startSnapshot = {
    ...p4.jobPreviewSnapshot,
    mode: p4.jobPath === "n8n" ? "n8n" : "local",
    writebackEnabled: Boolean(p4.jobWriteback),
    writebackConfirmed: Boolean(p4.jobWriteback && p4.jobWritebackConfirmed),
  };
  const body = { ...p4JobStartPayload(startSnapshot), rowIds: [...startSnapshot.rowIds] };
  p4.jobStartBusy = true;
  p4.jobStartError = null;
  showP4JobDialog();
  let result;
  try {
    result = await request("/api/fulltext/jobs/start", "POST", body);
  } catch (error) {
    if (seq !== p4.jobStartSeq || p4ProjectId() !== projectId) return;
    p4.jobStartBusy = false;
    p4.jobStartError = error.code ? `${error.code} · ${error.message}` : error.message;
    showP4JobDialog();
    return;
  }
  if (seq !== p4.jobStartSeq || p4ProjectId() !== projectId) return;
  p4.jobStartBusy = false;
  p4.lastJobStartResult = result && typeof result === "object" ? result : {};
  closeP4JobDialog();
  const jobId = textOf(pick(result, "jobId", "job_id", "id") || "");
  const actualPath = textOf(pick(result, "executionPath", "mode") || "");
  if (result?.status === "failed") {
    notify(`全文获取失败，${num(result.failedItems)} 条失败，${num(result.manualRequiredItems)} 条待人工处理。请查看批次进度。`, true);
  } else {
    notify(`${result?.reused ? "已复用进行中的批次，未重复创建" : "批量获取任务已启动"}${actualPath ? ` · 实际执行路径：${actualPath}` : ""}`);
  }
  await p4LoadJobs();
  if (jobId) { p4.jobId = jobId; await p4LoadJobDetail(jobId, { silent: true }); }
  p4RenderAll();
}

async function p4LoadJobs() {
  const projectId = p4ProjectId();
  if (!projectId) return;
  const seq = ++p4.jobsSeq;
  p4.jobsLoading = true;
  p4.jobsError = null;
  p4RenderAll();
  try {
    const result = await request(`/api/fulltext/jobs?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== p4.jobsSeq || p4ProjectId() !== projectId) return;
    const list = Array.isArray(result) ? result : objectList(result?.jobs);
    p4.jobs = list.filter(entry => entry && typeof entry === "object");
    p4.jobsLoaded = true;
    const ids = p4.jobs.map(job => textOf(pick(job, "jobId", "job_id", "id") || "")).filter(Boolean);
    if (!ids.includes(p4.jobId)) p4.jobId = ids[0] || null;
  } catch (error) {
    if (seq !== p4.jobsSeq || p4ProjectId() !== projectId) return;
    p4.jobs = [];
    p4.jobsLoaded = true;
    p4.jobsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.jobsSeq || p4ProjectId() !== projectId) return;
  p4.jobsLoading = false;
  p4RenderAll();
  if (p4.jobId) await p4LoadJobDetail(p4.jobId, { silent: true });
  else scheduleP4Polling();
}

async function p4LoadJobDetail(jobId, { silent = false } = {}) {
  const projectId = p4ProjectId();
  const id = textOf(jobId || "");
  if (!projectId || !id) return;
  const seq = ++p4.jobDetailSeq;
  const wasActive = p4JobActive();
  if (!silent) { p4.jobDetailLoading = true; p4RenderAll(); }
  try {
    const detail = await request(`/api/fulltext/jobs/${encodeURIComponent(id)}?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== p4.jobDetailSeq || p4ProjectId() !== projectId) return;
    if (detail && detail.projectId && detail.projectId !== projectId) {
      p4.jobDetail = null;
      p4.jobDetailError = "该批次不属于当前项目，已忽略。";
    } else {
      p4.jobDetail = detail && typeof detail === "object" ? detail : null;
      p4.jobDetailError = null;
    }
  } catch (error) {
    if (seq !== p4.jobDetailSeq || p4ProjectId() !== projectId) return;
    p4.jobDetail = null;
    p4.jobDetailError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.jobDetailSeq || p4ProjectId() !== projectId) return;
  p4.jobDetailLoading = false;
  p4RenderAll();
  scheduleP4Polling();
  /* 批次从进行中变为终态时回读文档与索引状态，绝不用本地推测冒充后端结果。 */
  if (wasActive && !p4JobActive() && (isKnowledgeView() || isScreeningLedgerView())) {
    await Promise.all([loadDocuments(), loadKnowledgeStatus()]);
  }
}

function p4JobActive() {
  const status = textOf(pick(p4.jobDetail, "status") || "");
  return status === "queued" || status === "running";
}

function scheduleP4Polling() {
  stopP4Polling();
  if (document.hidden || !state.project || !isScreeningLedgerView()) return;
  if (!p4.jobId || !p4JobActive()) return;
  const jobId = p4.jobId;
  p4.timer = setTimeout(() => { p4.timer = null; p4LoadJobDetail(jobId, { silent: true }); }, POLL_INTERVAL);
}

async function p4JobAction(kind) {
  const projectId = p4ProjectId();
  const jobId = p4.jobId;
  if (!projectId || !jobId || p4.jobActionBusy) return;
  if (kind === "cancel" && !window.confirm("取消该批次？尚未开始的条目不会发起任何下载，已成功的条目保持不变。")) return;
  const seq = ++p4.jobActionSeq;
  p4.jobActionBusy = kind;
  p4.jobActionError = null;
  p4.jobActionNotice = null;
  p4RenderAll();
  try {
    const payload = kind === "cancel" ? { projectId } : { projectId, mode: p4.jobDetail?.mode || "local" };
    await request(`/api/fulltext/jobs/${encodeURIComponent(jobId)}/${kind === "cancel" ? "cancel" : "retry-failed"}`, "POST", payload);
    if (seq !== p4.jobActionSeq || p4ProjectId() !== projectId) return;
    p4.jobActionNotice = kind === "cancel" ? "已请求取消批次。" : "已请求仅重试失败项，已成功的全文不会重复下载。";
  } catch (error) {
    if (seq !== p4.jobActionSeq || p4ProjectId() !== projectId) return;
    p4.jobActionError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== p4.jobActionSeq || p4ProjectId() !== projectId) return;
  p4.jobActionBusy = null;
  p4RenderAll();
  await p4LoadJobDetail(jobId, { silent: true });
}

/* 文档级「失败重试」：仅重跑该文档失败环节，绝不重跑整批。 */
async function p4RetryDocument(documentId) {
  const projectId = p4ProjectId();
  if (!projectId || !documentId) return;
  try {
    await request(`/api/fulltext/documents/${encodeURIComponent(documentId)}/retry`, "POST", { projectId });
    if (p4ProjectId() !== projectId) return;
    notify("已请求重试该文档的失败环节。");
  } catch (error) {
    if (p4ProjectId() !== projectId) return;
    notify(error.code ? `${error.code} · ${error.message}` : error.message, true);
  }
  await Promise.all([loadDocuments(), loadKnowledgeStatus()]);
}

function p4RenderAll() {
  if (isKnowledgeView()) renderKnowledge();
  if (isScreeningLedgerView()) renderP4Screening();
  if (p4.jobDialogOpen) showP4JobDialog();
}

function p4MountKnowledge() {
  if (!p4.statusLoaded && !p4.statusLoading) p4LoadStatus();
  if (p4.scheduleOpen && !p4.schedulesLoaded && !p4.schedulesLoading) p4LoadSchedules();
}

function p4MountScreening() {
  p4PruneSelection();
  if (!p4.jobsLoaded && !p4.jobsLoading) p4LoadJobs();
}

/* ---------- P4：筛选台账渲染（勾选、搜索、匹配预览、导入、批次进度） ---------- */

function p4LedgerToolbar() {
  const scope = p4LedgerScopeRows();
  const selected = p4.selectedRowIds.size;
  const excluded = p4SelectedExcludedCount();
  return `<section class="panel p4-panel" id="p4-ledger">
    <div class="ai-llm-head"><h2>全文获取与匹配</h2>
      <div class="ai-badges">${tag(`可选 ${scope.length} 条`)}${tag(`已选 ${selected} 条`, selected ? "good" : "muted")}${excluded ? tag(`含已排除 ${excluded} 条`, "warn") : ""}</div>
    </div>
    <p class="ai-note">只处理你明确勾选的行；默认排除「已排除」记录。勾选不会修改任何人工纳排决定。</p>
    <div class="tools p4-tools">
      <div class="search-box">${icon("search", 17)}<input type="search" id="p4-ledger-query" data-focus="p4-ledger-query" aria-label="在当前筛选结果中搜索" placeholder="在当前筛选结果中搜索报告 ID、题名、DOI" value="${esc(p4.ledgerQuery)}"></div>
      <label class="ss-check p4-exclude-check"><input type="checkbox" id="p4-exclude-excluded" data-focus="p4-exclude-excluded" ${p4.ledgerExcludeExcluded ? "checked" : ""}><span>排除「已排除」记录（默认）</span></label>
      <span class="count">可选 ${scope.length} 条 · 已选 ${selected} 条</span>
    </div>
    <div class="actions p4-ledger-actions">
      ${btn("全选当前筛选结果", "p4-select-scope", "", "", scope.length ? "" : "disabled")}
      ${btn("清空选择", "p4-clear-selection", "", "", selected ? "" : "disabled")}
      ${btn("预览匹配", "p4-preview-match", "search", "", p4.matchLoading || !selected ? "disabled" : "")}
      ${btn("从收藏夹补入台账", "p4-preview-import", "folder", "", p4.importLoading ? "disabled" : "")}
      <button type="button" class="btn primary" data-action="p4-open-job" ${p4.jobPreviewLoading || !selected ? "disabled" : ""}>${icon("export", 17)}批量获取全文</button>
    </div>
    ${excluded ? `<p class="notice">已选中 ${excluded} 条「已排除」记录；批量任务仍会按你的勾选处理，请确认是否需要取消勾选。</p>` : ""}
    ${p4.matchError ? `<p class="notice error">预览匹配失败：${esc(p4.matchError)}</p>` : ""}
    ${p4.mappingError ? `<p class="notice error">${esc(p4.mappingError)}</p>` : ""}
    ${p4.mappingNotice ? `<p class="notice good">${esc(p4.mappingNotice)}</p>` : ""}
    ${p4.importError ? `<p class="notice error">${esc(p4.importError)}</p>` : ""}
    ${p4.importNotice ? `<p class="notice good">${esc(p4.importNotice)}</p>` : ""}
    ${p4MatchBlock()}
    ${p4ImportBlock()}
    ${p4JobBlock()}
  </section>`;
}

function p4MatchBlock() {
  if (p4.matchLoading) return '<p class="ai-muted">正在预览匹配（只读，不下载、不写库）…</p>';
  const preview = p4.matchPreview;
  if (!preview) return "";
  const entries = p4MatchEntries();
  const excludedEntries = objectList(preview.excluded);
  const conflicts = objectList(preview.conflicts);
  const pending = objectList(preview.needsConfirmation || preview.pending);
  const needsConfirmCount = p4MatchSummaryCount(preview, ["needsConfirmCount", "conflictCount"], conflicts.length);
  const missing = num(preview.summary?.missingAttachmentCount ?? pick(preview, "missingFulltext", "missingFulltextCount", "withoutFulltext") ?? preview.summary?.unmatchedCount);
  return `<div class="p4-block p4-match">
    <h3 class="ai-subhead">匹配预览</h3>
    <div class="ai-counts">
      <div class="ai-count"><strong>${num(pick(preview.summary || {}, "totalRows", "selectedCount")) || num(pick(preview, "selectedCount", "total")) || (entries.length + excludedEntries.length)}</strong><span>选中条数</span></div>
      <div class="ai-count"><strong>${missing}</strong><span>缺全文数</span></div>
      <div class="ai-count"><strong>${conflicts.length}</strong><span>冲突项</span></div>
      <div class="ai-count"><strong>${Math.max(needsConfirmCount, pending.length)}</strong><span>待确认项</span></div>
    </div>
    <p class="ai-note">匹配依据优先级：已绑定的 Zotero 条目键 → 规范化 DOI 唯一匹配 → 题名与年份候选。不同 DOI、题名明显矛盾、多条命中或无可靠标识一律转人工确认；补充材料不会当作正文。</p>
    ${excludedEntries.length ? `<p class="notice">已按排除开关跳过 ${excludedEntries.length} 条「已排除」记录；如需一并匹配请关闭「排除已排除记录」后重新预览。</p>` : ""}
    ${conflicts.length ? `<div class="notice error p4-conflicts"><p><strong>存在 ${conflicts.length} 项冲突，需人工确认：</strong></p><ul>${conflicts.map(item => `<li>${esc(textOf(item?.reason || item?.message || "需人工核对"))}（${esc(textOf(pick(item, "reportId", "title") || ""))}）</li>`).join("")}</ul></div>` : ""}
    ${entries.length ? `<div class="p4-scroll" data-scroll="p4-match"><table class="p4-table"><thead><tr>
        <th scope="col">报告</th><th scope="col">匹配依据</th><th scope="col">候选全文</th><th scope="col">状态</th><th scope="col">操作</th>
      </tr></thead><tbody>${entries.map(entry => {
        const basis = textOf(pick(entry, "matchMethod", "basis", "matchBasis", "matchedBy") || "none");
        const status = textOf(pick(entry, "matchStatus", "status", "state") || "");
        const confirmed = entry.confirmed === true || status === "confirmed";
        const rowId = textOf(pick(entry, "screeningRowId", "screening_row_id", "rowId") || "");
        const mappingId = textOf(pick(entry, "mappingId", "mapping_id", "id") || "");
        const attachmentName = pick(entry?.attachment, "filename", "fileName", "title") || pick(entry, "filename", "attachmentName", "itemTitle") || entry?.zoteroItem?.title || "—";
        return `<tr>
          <td class="p4-col-title"><span class="p4-strong">${esc(textOf(pick(entry, "reportId", "report_id") || "—"))}</span><span class="subline">${esc(textOf(pick(entry, "title", "rowTitle") || ""))}</span></td>
          <td>${matchBasisMeta[basis] ? metaTag(matchBasisMeta, basis) : tag(basis || "none", "muted")}</td>
          <td class="p4-col-title">${esc(textOf(attachmentName))}${entry.itemKey ? `<span class="subline">条目 ${esc(textOf(entry.itemKey))}</span>` : ""}${entry.reason ? `<span class="subline">${esc(textOf(entry.reason))}</span>` : ""}</td>
          <td>${confirmed ? tag("已确认映射", "good") : status === "matched" ? tag("已匹配", "good") : status === "conflict" ? tag("冲突待核对", "warn") : status === "unmatched" ? tag("未匹配", "muted") : status ? tag(status) : tag("待确认", "warn")}</td>
          <td class="p4-col-actions">
            ${confirmed
              ? btn("解除映射", "p4-mapping-detach", "", "minimal", `data-mapping="${esc(mappingId)}" data-row="${esc(rowId)}" ${p4.mappingBusy ? "disabled" : ""}`)
              : btn("确认映射", "p4-mapping-confirm", "", "minimal", `data-mapping="${esc(mappingId)}" data-row="${esc(rowId)}" data-item="${esc(textOf(pick(entry, "itemKey", "item_key", "zoteroItemKey") || ""))}" ${p4.mappingBusy || !entry.itemKey ? "disabled" : ""}`)}
          </td>
        </tr>`;
      }).join("")}</tbody></table></div>` : '<p class="ai-muted">后端没有返回可展示的匹配条目。</p>'}
    ${pending.length ? `<div class="notice p4-pending"><p><strong>待人工确认 ${pending.length} 项：</strong></p><ul>${pending.map(item => `<li>${esc(textOf(item?.message ?? item?.reason ?? item))}</li>`).join("")}</ul></div>` : ""}
  </div>`;
}

function p4ImportBlock() {
  if (p4.importLoading) return '<p class="ai-muted">正在预览收藏夹去重结果（只读）…</p>';
  const preview = p4.importPreview;
  if (!preview) return "";
  const entries = p4ImportEntries();
  const duplicates = entries.filter(p4ImportDuplicate).length;
  return `<div class="p4-block p4-import">
    <h3 class="ai-subhead">从收藏夹补入台账 · 预览去重结果</h3>
    <p class="ai-note">预览不会写入台账。默认只勾选可新增条目，重复项需你显式处理；确认时只导入你勾选的条目，并回传预览版本号 revision ${preview.revision == null ? "—" : num(preview.revision)}（若项目中途变化将拒绝导入并要求重新预览）。</p>
    <div class="ai-counts">
      <div class="ai-count"><strong>${entries.length}</strong><span>收藏夹条目</span></div>
      <div class="ai-count"><strong>${duplicates}</strong><span>已存在/重复</span></div>
      <div class="ai-count"><strong>${p4.importSelection.size}</strong><span>将导入</span></div>
    </div>
    ${entries.length ? `<div class="p4-scroll" data-scroll="p4-import"><table class="p4-table"><thead><tr>
        <th scope="col" class="p4-col-check"><span class="ai-label">选择</span></th><th scope="col">题名</th><th scope="col">年份</th><th scope="col">DOI</th><th scope="col">去重</th>
      </tr></thead><tbody>${entries.map(entry => {
        const key = p4ImportKeyOf(entry);
        const duplicate = p4ImportDuplicate(entry);
        return `<tr class="${duplicate ? "p4-duplicate" : ""}">
          <td class="p4-col-check"><input type="checkbox" data-p4-import="${esc(key)}" data-focus="p4-import-${esc(key)}" ${p4.importSelection.has(key) ? "checked" : ""} ${key ? "" : "disabled"} aria-label="选择补入 ${esc(textOf(pick(entry, "title") || key))}"></td>
          <td class="p4-col-title">${esc(textOf(pick(entry, "title", "itemTitle") || "（无题名）"))}</td>
          <td>${esc(textOf(pick(entry, "year", "date") || "—"))}</td>
          <td class="p4-col-doi">${esc(textOf(pick(entry, "doi", "DOI") || "—"))}</td>
          <td>${duplicate ? tag("台账已存在", "warn") : tag("可新增", "good")}</td>
        </tr>`;
      }).join("")}</tbody></table></div>` : '<p class="ai-muted">后端没有返回可导入的条目。</p>'}
    <div class="actions p4-import-actions">
      ${btn("取消预览", "p4-cancel-import", "", "", p4.importBusy ? "disabled" : "")}
      <button type="button" class="btn primary" data-action="p4-confirm-import" ${p4.importBusy || !p4.importSelection.size ? "disabled" : ""}>${icon("check", 17)}${p4.importBusy ? "导入中…" : `确认补入所选 ${p4.importSelection.size} 条`}</button>
    </div>
  </div>`;
}

function p4JobItems() {
  const detail = p4.jobDetail;
  if (!detail) return [];
  const list = Array.isArray(detail.items) ? detail.items : Array.isArray(detail.rows) ? detail.rows : [];
  return list.filter(entry => entry && typeof entry === "object");
}

function p4StageTag(item, column) {
  const stages = item.stages && typeof item.stages === "object" ? item.stages : {};
  const raw = textOf(pick(stages[column.key], "status", "state") || pick(item, `${column.key}Status`, `${column.key}_status`) || "");
  const mapped = { succeeded: "success", ok: "success", done: "success", completed: "success", downloading: "running", indexing: "running" }[raw] || raw;
  const key = fulltextStageMeta[mapped] ? mapped : (mapped ? "" : "pending");
  return key ? metaTag(fulltextStageMeta, key, raw || "待处理") : tag(raw);
}

function p4JobBlock() {
  const detail = p4.jobDetail;
  const startResult = p4.lastJobStartResult;
  const options = p4.jobs.map(job => {
    const id = textOf(pick(job, "jobId", "job_id", "id") || "");
    const pathLabel = pick(job, "executionPath") || pick(job, "mode") || "";
    const label = [formattedDate(pick(job, "createdAt", "created_at")) || id, textOf(pick(job, "status") || "未知"), pathLabel].filter(Boolean).join(" · ");
    return `<option value="${esc(id)}" ${id === p4.jobId ? "selected" : ""}>${esc(label)}</option>`;
  }).join("");
  const items = p4JobItems();
  const counts = detail?.counts && typeof detail.counts === "object" ? detail.counts : {};
  const total = num(counts.total ?? pick(detail || {}, "total", "totalItems", "rowCount")) || items.length;
  const processed = num(detail?.processedItems ?? counts.processed ?? (total - num(counts.pending) - num(counts.running)));
  const percent = total ? Math.min(100, Math.round((processed / total) * 100)) : 0;
  const status = textOf(pick(detail || {}, "status") || "");
  const active = p4JobActive();
  const failed = num(counts.failed ?? pick(detail || {}, "failed", "failedCount"));
  const detailMode = textOf(pick(detail || {}, "mode") || "");
  const detailPath = textOf(pick(detail || {}, "executionPath") || "");
  const detailWriteback = Boolean(detail?.options?.writebackEnabled ?? pick(detail || {}, "writeback") ?? false);
  return `<div class="p4-block p4-job">
    <h3 class="ai-subhead">批量获取全文 · 批次进度</h3>
    ${p4.jobsError ? `<p class="notice error">读取批次列表失败：${esc(p4.jobsError)}</p>` : ""}
    ${p4.jobDetailError ? `<p class="notice error">读取批次详情失败：${esc(p4.jobDetailError)}</p>` : ""}
    ${startResult ? `<div class="notice good p4-start-result"><p><strong>${startResult.reused ? "已复用进行中的批次" : "已提交批量获取任务"}</strong>${pick(startResult, "jobId", "job_id") ? ` · 批次 ${esc(textOf(pick(startResult, "jobId", "job_id")))}` : ""}</p><div class="ai-badges">${tag(`mode: ${textOf(pick(startResult, "mode") || "—")}`, "info")}${tag(`executionPath: ${textOf(pick(startResult, "executionPath") || "—")}`, "good")}</div></div>` : ""}
    ${p4.jobs.length ? `<label class="field p4-job-picker"><span>历史批次</span><select id="p4-job-select" data-focus="p4-job-select">${options}</select></label>` : ""}
    ${p4.jobsLoading && !p4.jobs.length ? '<p class="ai-muted">正在读取批次列表…</p>' : ""}
    ${!p4.jobs.length && !p4.jobsLoading ? '<p class="ai-muted">当前项目还没有批量获取任务。勾选记录后点击「批量获取全文」开始。</p>' : ""}
    ${detail ? `<div class="ai-badges p4-job-badges">${jobStatusMeta[status] ? metaTag(jobStatusMeta, status) : tag(status || "未知")}${detailMode ? tag(`mode ${detailMode}`, "info") : ""}${tag(`执行路径 ${detailPath || "—"}`, "good")}${detailWriteback ? tag("写回 Zotero", "warn") : tag("未写回", "muted")}</div>
      <div class="ai-progress" role="progressbar" aria-label="批量获取进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><span style="width:${percent}%"></span></div>
      <p class="ai-muted">已处理 ${processed} / ${total}（${percent}%）${active ? " · 轮询中，状态来自后端真实记录" : ""}</p>
      ${status === "failed" && processed === total && total > 0 ? `<p class="notice error">本批次已处理完。成功 ${num(counts.completed)} 条，失败 ${failed} 条，待人工处理 ${num(counts.manual_required)} 条。请查看下方各条原因。</p>` : ""}
      <div class="actions p4-job-actions">
        ${btn("仅重试失败项", "p4-job-retry", "clock", "", failed > 0 && !p4.jobActionBusy && !active ? "" : "disabled")}
        ${btn("取消批次", "p4-job-cancel", "close", "danger", active && !p4.jobActionBusy ? "" : "disabled")}
        ${btn("刷新", "p4-job-refresh", "", "", p4.jobDetailLoading || p4.jobsLoading ? "disabled" : "")}
      </div>
      ${p4.jobActionError ? `<p class="notice error">${esc(p4.jobActionError)}</p>` : ""}
      ${p4.jobActionNotice ? `<p class="notice good">${esc(p4.jobActionNotice)}</p>` : ""}
      ${items.length ? `<div class="p4-scroll" data-scroll="p4-job"><table class="p4-table p4-job-table"><thead><tr>
          <th scope="col">报告</th>${fulltextStageColumns.map(column => `<th scope="col">${esc(column.label)}</th>`).join("")}<th scope="col">来源 / 说明</th>
        </tr></thead><tbody>${items.map(item => {
          const manualUrl = safeUrl(pick(item, "manualUrl", "landingUrl", "sourceUrl") || "");
          const needsManual = textOf(pick(item, "manualReason", "manualReasonCode") || "") || ["manual", "manual_required", "needs_manual"].includes(textOf(pick(item, "overallStatus", "downloadStatus") || pick(item.stages?.download || {}, "status") || ""));
          return `<tr>
            <td class="p4-col-title"><span class="p4-strong">${esc(textOf(pick(item, "reportId", "report_id") || "—"))}</span><span class="subline">${esc(textOf(pick(item, "title", "rowTitle") || ""))}</span></td>
            ${fulltextStageColumns.map(column => `<td>${p4StageTag(item, column)}</td>`).join("")}
            <td class="p4-col-title">${esc(textOf(pick(item, "source", "provider", "sourceLabel") || "—"))}${item.errorMessage ? `<span class="subline p4-error">${esc(textOf(item.errorCode ? `${item.errorCode} · ${item.errorMessage}` : item.errorMessage))}</span>` : ""}
              ${manualUrl ? `<a class="resource-link" href="${esc(manualUrl)}" target="_blank" rel="noopener noreferrer">打开原文入口</a>` : ""}
              ${needsManual ? '<span class="subline">待人工获取：可从原文入口保存 PDF 后，在「全文证据」手工补传。</span>' : ""}</td>
          </tr>`;
        }).join("")}</tbody></table></div>` : '<p class="ai-muted">该批次还没有逐项结果。</p>'}` : ""}
  </div>`;
}

function p4ScreeningMarkup() {
  return p4LedgerToolbar();
}

function renderP4Screening() {
  const root = document.getElementById("p4-root");
  if (!root) return;
  const markup = p4ScreeningMarkup();
  if (markup === lastP4ScreeningMarkup) return;
  lastP4ScreeningMarkup = markup;
  p3ApplyRoot(root, markup);
}

/* ---------- P4：批量获取预检弹窗 ---------- */

function p4JobDialogBody() {
  const oaAllowed = !p4.jobLocalOnly && Boolean(p4.jobAllowOa);
  const optionsBlock = `<h3 class="ai-subhead">预检与执行选项（预览与开始共用同一份快照）</h3>
    <div class="p4-opt-box">
      <label class="ss-check"><input type="checkbox" id="p4-job-check-local" data-focus="p4-job-check-local" ${p4.jobCheckLocal ? "checked" : ""}><span>检查本地（checkLocal，默认开启）：复用已关联 PDF 与 Zotero 本地附件</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-job-local-only" data-focus="p4-job-local-only" ${p4.jobLocalOnly ? "checked" : ""}><span>仅本地（localOnly，默认关闭）：绝不发起联网 OA 请求</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-job-allow-oa" data-focus="p4-job-allow-oa" ${oaAllowed ? "checked" : ""} ${p4.jobLocalOnly ? "disabled" : ""}><span>联网下载开放全文（allowOaDownload${p4.jobLocalOnly ? "：已因「仅本地」强制关闭" : "，默认开启"}）</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-job-auto-index" data-focus="p4-job-auto-index" ${p4.jobAutoIndex ? "checked" : ""}><span>获取后自动建索引（autoIndex，显式传递开/关）</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-job-include-excluded" data-focus="p4-job-include-excluded" ${p4.jobIncludeExcluded ? "checked" : ""}><span>包含已排除记录（includeExcluded）</span></label>
    </div>
    ${!p4.jobCheckLocal ? '<p class="notice">已关闭「检查本地」：任务将不依赖本地附件复用。</p>' : ""}
    ${p4.jobLocalOnly ? '<p class="notice">「仅本地」已开启：allowOaDownload 强制为 false，绝不发送 OA / 外网下载请求。</p>' : ""}
    <h3 class="ai-subhead">执行路径（mode）</h3>
    <label class="field"><span>mode</span><select id="p4-job-path" data-focus="p4-job-path">
      <option value="local" ${p4.jobPath === "local" ? "selected" : ""}>local · Python 本地执行</option>
      <option value="n8n" ${p4.jobPath === "n8n" ? "selected" : ""}>n8n · 本机 n8n 编排</option>
    </select><small>n8n 只传递任务 ID、项目 ID、状态与计数；文件、网络与 Zotero 授权都由 Python 后端处理。卡片展示的「实际执行路径」以后端返回的 mode / executionPath 为准。</small></label>
    <h3 class="ai-subhead">写回 Zotero（writebackEnabled，默认关闭）</h3>
    <label class="ss-check"><input type="checkbox" id="p4-job-writeback" data-focus="p4-job-writeback" ${p4.jobWriteback ? "checked" : ""}><span>把获取到的全文写回已绑定的 Zotero 收藏夹</span></label>
    ${p4.jobWriteback ? `<div class="p4-writeback">
      ${p4.writebackPreviewLoading ? '<p class="ai-muted">正在预览写回范围…</p>' : ""}
      ${p4.writebackPreviewError ? `<p class="notice error">写回预览失败：${esc(p4.writebackPreviewError)}</p>` : ""}
      ${p4ActiveWritebackPreview() ? (() => {
        const wb = p4ActiveWritebackPreview();
        const wbSummary = wb.summary || wb.counts || {};
        const target = wb.targetCollection ? textOf(pick(wb.targetCollection, "collectionName", "name", "collectionKey", "key") || "") : "";
        return `<div class="ai-counts">
          <div class="ai-count"><strong>${num(pick(wbSummary, "newItems", "newItemCount", "toCreate") ?? pick(wb, "newItems", "toCreate", "created"))}</strong><span>将新增条目</span></div>
          <div class="ai-count"><strong>${num(pick(wbSummary, "reusedItems", "reuseParentCount", "reuseParents", "existing") ?? pick(wb, "reusedItems", "existing", "reused"))}</strong><span>复用已有条目</span></div>
          <div class="ai-count"><strong>${num(pick(wbSummary, "attachments", "newAttachments", "newAttachmentCount") ?? pick(wb, "attachments", "attachmentCount"))}</strong><span>将上传附件</span></div>
        </div>
        ${target ? `<p class="ai-note">目标收藏夹：${esc(target)}</p>` : ""}
        ${wb.errorCode ? `<p class="notice error">${esc(wb.errorCode)} · ${esc(textOf(wb.error || ""))}</p>` : ""}
        <p class="ai-note">只补缺失的 PDF，保留已有标签、笔记、批注与分类；写回失败不会回滚已成功的工作台入库。</p>
        <label class="ai-confirm-check"><input type="checkbox" id="p4-writeback-confirm" data-focus="p4-writeback-confirm" ${p4.jobWritebackConfirmed ? "checked" : ""}><span>我已核对上方写回预览，确认向 Zotero 写入（会修改你的 Zotero 库）</span></label>`;
      })() : ""}
      ${!p4ActiveWritebackPreview() && !p4.writebackPreviewLoading ? `<div class="actions">${btn("加载写回预览", "p4-writeback-preview", "", "soft", "")}</div>` : ""}
    </div>` : '<p class="ai-note">未开启时，批量任务只下载与入库，不会修改你的 Zotero 库。</p>'}`;

  const preview = p4.jobPreview;
  const fresh = p4JobPreviewFresh();
  let resultBlock;
  if (p4.jobPreviewLoading && !preview) resultBlock = '<p class="ai-muted">正在按当前选项执行预检（只读，不发起下载）…</p>';
  else if (p4.jobPreviewError) resultBlock = `<p class="notice error">预检失败：${esc(p4.jobPreviewError)}</p>`;
  else if (!preview) resultBlock = `<p class="notice">${p4SelectedRowIds().length ? "当前选项尚未预检，请点击下方「重新预检」。" : "未选择任何台账行，请关闭弹窗后先勾选记录。"}</p>`;
  else {
    const summary = preview.summary || {};
    const rows = objectList(preview.items || preview.rows);
    const external = preview.externalSources && typeof preview.externalSources === "object" ? preview.externalSources : null;
    const sources = objectList(preview.sources);
    const skipped = objectList(preview.skipped || preview.skippedSources);
    const blockers = objectList(preview.blockers);
    resultBlock = `${p4.jobPreviewLoading ? '<p class="ai-muted">正在刷新预检结果…</p>' : ""}
      ${!fresh ? '<p class="notice">当前勾选或选项已变更，下方预检结果已失效；点击「重新预检」更新后才能开始获取。</p>' : ""}
      ${blockers.length ? `<div class="notice error ai-blockers"><p><strong>存在 ${blockers.length} 项阻塞，无法启动：</strong></p><ul>${blockers.map(item => `<li>${esc(textOf(item?.message ?? item))}</li>`).join("")}</ul></div>` : ""}
      <div class="ai-counts">
        <div class="ai-count"><strong>${num(pick(summary, "selectedCount", "totalSelected", "total") ?? pick(preview, "selectedCount", "total", "rowCount")) || rows.length}</strong><span>拟处理行</span></div>
        <div class="ai-count"><strong>${num(pick(summary, "reusableLocalCount", "localReusable", "reusableCount") ?? pick(preview, "localReusable", "reusableCount", "localCount"))}</strong><span>本地可复用</span></div>
        <div class="ai-count"><strong>${num(pick(summary, "downloadCandidateCount", "needsNetwork", "missingCount") ?? pick(preview, "needsNetwork", "missingCount", "networkCount"))}</strong><span>${oaAllowed ? "可尝试联网 OA" : "缺全文（不联网）"}</span></div>
        <div class="ai-count"><strong>${num(pick(summary, "needsManualCount", "manualRequiredCount", "manualCount") ?? pick(preview, "manualCount", "needsManual"))}</strong><span>预计待人工获取</span></div>
      </div>
      <h3 class="ai-subhead">来源说明</h3>
      ${external ? `<p class="ai-note">开放全文来源本次${external.requested && oaAllowed ? "已请求" : "未启用（不发送 OA 请求）"}${external.unpaywallEmailConfigured === false ? " · 未配置 Unpaywall 邮箱" : ""}。</p>${objectList(external.notes).length ? `<ul class="p4-source-list">${external.notes.map(note => `<li><span class="p4-source-note">${esc(textOf(note))}</span></li>`).join("")}</ul>` : ""}` : ""}
      ${sources.length ? `<ul class="p4-source-list">${sources.map(source => {
        const name = textOf(pick(source, "name", "provider", "source") || "—");
        const enabled = source.enabled !== false && source.available !== false;
        const reason = textOf(pick(source, "reason", "skipReason", "note") || "");
        return `<li>${tag(name, enabled ? "info" : "muted")}<span class="p4-source-note">${enabled ? esc(textOf(pick(source, "description", "note") || "按顺序尝试")) : `跳过：${esc(reason || "缺少所需配置")}`}</span></li>`;
      }).join("")}</ul>` : (!external ? '<p class="ai-muted">后端未返回来源列表。</p>' : "")}
      ${skipped.length ? `<p class="notice">已跳过的来源：${skipped.map(item => esc(textOf(item?.message ?? item?.name ?? item))).join("；")}</p>` : ""}
      ${oaAllowed ? '<p class="ai-note">只对缺失项联网查询，外部查询优先只发送 DOI，不发送整套台账或全文。登录、验证码、订阅限制或无法核对的页面会进入「待人工获取」。</p>' : '<p class="ai-note">当前不会发起 OA 联网下载；缺失项将按「待人工获取」处理（可从原文入口手工补传 PDF）。</p>'}`;
  }
  return `${optionsBlock}<h3 class="ai-subhead">预检结果</h3>${resultBlock}
    <div class="actions p4-dialog-preview-actions">${btn("重新预检", "p4-refresh-job-preview", "clock", "soft", p4.jobPreviewLoading || !p4SelectedRowIds().length ? "disabled" : "")}</div>
    ${p4.jobStartError ? `<p class="notice error">${esc(p4.jobStartError)}</p>` : ""}`;
}

function showP4JobDialog() {
  if (!p4.jobDialogOpen) return;
  const wasOpen = dialog.open;
  const active = document.activeElement;
  const focusKey = wasOpen && active && dialog.contains(active) ? active.dataset.focus : null;
  const scrollTop = dialog.scrollTop;
  const fresh = p4JobPreviewFresh();
  const ready = fresh && p4SelectedRowIds().length > 0 && !p4.jobStartBusy
    && objectList(p4.jobPreview?.blockers).length === 0 && p4.jobPreview?.canStart !== false
    && (!p4.jobWriteback || (p4.jobWritebackConfirmed && Boolean(p4ActiveWritebackPreview()) && !p4.writebackPreviewLoading));
  const startLabel = p4.jobStartBusy ? "启动中…" : !fresh ? "请先重新预检" : "开始获取";
  dialog.innerHTML = `<div class="dialog-inner"><header class="dialog-top"><h2 id="dialog-title">批量获取全文 · 预检确认</h2>${btn("", "p4-close-job", "close", "square", 'aria-label="关闭"')}</header>
    <div class="dialog-body">${p4JobDialogBody()}${!ready && !p4.jobStartBusy && fresh ? '<p class="ai-muted">完成预检并满足确认条件后即可开始；写回 Zotero 需额外勾选确认。</p>' : !fresh ? '<p class="ai-muted">提示：勾选或选项变更后「开始获取」已禁用，请重新预检。</p>' : ""}<p class="notice error" id="dialog-error" hidden></p></div>
    <footer class="dialog-bottom"><div class="actions">${btn("取消", "p4-close-job")}<button type="button" class="btn primary" data-action="p4-start-job" data-focus="p4-start-job" title="${ready ? "" : "需先完成与当前选项一致的预检（如开启写回还需勾选确认）"}" ${ready ? "" : "disabled"}>${icon("check", 17)}${startLabel}</button></div></footer></div>`;
  if (!wasOpen) { dialog.showModal(); dialog.scrollTop = 0; }
  else dialog.scrollTop = scrollTop;
  if (focusKey) dialog.querySelector(`[data-focus="${focusKey}"]`)?.focus({ preventScroll: true });
}



function resetSmartSearch() {
  smartSearch.strategySeq++;
  smartSearch.runSeq++;
  smartSearch.historySeq++;
  smartSearch.importSeq++;
  smartSearch.risSeq++;
  Object.assign(smartSearch, {
    question: "", strategyMode: "mock", confirmedLive: false,
    strategy: null, strategyTypes: {}, strategyId: null, strategyConfirmed: false, confirmedQueryEn: "", confirmedQueryZh: "", strategyBusy: false, strategyError: null,
    queryEn: "", queryZh: "", yearFrom: "", yearTo: "", limitPerSource: 10,
    enrichMissingAbstracts: false, risText: "", risFileName: "",
    runBusy: false, runError: null, activeRun: null, runsHistory: [], historyLoading: false, historyError: null, historyLoaded: false,
    importBusy: false, importMessage: null, importError: null,
  });
  smartSearch.sources = { openalex: true, crossref: true, ris: false };
  smartSearch.selectedIds = new Set();
}

/* 只允许 http/https 链接，其余一律丢弃，避免 javascript: 等协议注入。 */
function safeUrl(value) {
  const text = String(value ?? "").trim();
  if (!text) return "";
  try {
    const parsed = new URL(text, location.origin);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : "";
  } catch {
    return "";
  }
}

function parseYear(value) {
  const text = String(value ?? "").trim();
  if (!text) return null;
  const year = Number.parseInt(text, 10);
  return Number.isFinite(year) ? year : null;
}

function clampLimit() {
  const value = Math.round(Number(smartSearch.limitPerSource));
  if (!Number.isFinite(value)) return 10;
  return Math.min(50, Math.max(1, value));
}

function normalizeStrategy(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  const strategy = {};
  const types = {};
  for (const [key] of strategyFields) {
    const value = source[key];
    if (Array.isArray(value)) {
      types[key] = "array";
      strategy[key] = value.map(item => String(item ?? "").trim()).filter(Boolean);
    } else {
      types[key] = "string";
      strategy[key] = value == null ? "" : String(value);
    }
  }
  return { strategy, types };
}

function strategyText(key) {
  const value = smartSearch.strategy?.[key];
  return Array.isArray(value) ? value.join("\n") : String(value ?? "");
}

function updateStrategyField(key, text) {
  if (!smartSearch.strategy) return;
  smartSearch.strategy[key] = smartSearch.strategyTypes[key] === "array"
    ? text.split(/\n+/).map(item => item.trim()).filter(Boolean)
    : text;
  smartSearch.strategyConfirmed = false;
  if (key === "queryEn") smartSearch.queryEn = text;
  if (key === "queryZh") smartSearch.queryZh = text;
}

function applyRun(raw) {
  const run = raw && typeof raw === "object" ? (raw.run && typeof raw.run === "object" ? raw.run : raw) : {};
  const candidates = (Array.isArray(run.candidates) ? run.candidates : []).filter(candidate => candidate && typeof candidate === "object");
  smartSearch.activeRun = {
    ...run,
    candidates,
    sources: Array.isArray(run.sources) ? run.sources : [],
    stats: run.stats && typeof run.stats === "object" ? run.stats : {},
  };
  smartSearch.selectedIds = new Set(candidates
    .filter(candidate => candidate && candidate.imported !== true && candidate.dedupeStatus !== "existing_project_match")
    .map(candidate => candidate.candidateId)
    .filter(Boolean));
  smartSearch.importMessage = null;
  smartSearch.importError = null;
}

async function generateStrategy() {
  if (smartSearch.strategyBusy) return;
  const projectId = state.project?.id;
  if (!projectId) return;
  const question = smartSearch.question.trim();
  if (!question) {
    smartSearch.strategyError = "请先填写研究问题，或点击「从研究方案填充」。";
    renderSmartSearch();
    return;
  }
  const live = smartSearch.strategyMode === "live";
  if (live && !smartSearch.confirmedLive) {
    smartSearch.strategyError = "真实大模型模式需要先勾选确认框，确认可能产生 API 调用。";
    renderSmartSearch();
    return;
  }
  const seq = ++smartSearch.strategySeq;
  smartSearch.strategyBusy = true;
  smartSearch.strategyError = null;
  renderSmartSearch();
  try {
    const result = await request("/api/search/strategy", "POST", { projectId, question, mode: smartSearch.strategyMode, confirmedLive: live ? Boolean(smartSearch.confirmedLive) : false });
    if (seq !== smartSearch.strategySeq || state.project?.id !== projectId) return;
    const { strategy, types } = normalizeStrategy(result?.strategy);
    smartSearch.strategy = strategy;
    smartSearch.strategyTypes = types;
    smartSearch.strategyId = result?.strategyId || null;
    smartSearch.strategyConfirmed = result?.confirmed === true;
    smartSearch.confirmedQueryEn = result?.confirmed === true ? strategyText("queryEn").trim() : "";
    smartSearch.confirmedQueryZh = result?.confirmed === true ? strategyText("queryZh").trim() : "";
    smartSearch.queryEn = strategyText("queryEn");
    smartSearch.queryZh = strategyText("queryZh");
    notify("检索策略已生成，请逐项人工核对后保存并确认。");
  } catch (error) {
    if (seq !== smartSearch.strategySeq || state.project?.id !== projectId) return;
    smartSearch.strategyError = error.message;
  } finally {
    if (seq === smartSearch.strategySeq) { smartSearch.strategyBusy = false; renderSmartSearch(); }
  }
}

async function saveStrategy() {
  if (smartSearch.strategyBusy || !smartSearch.strategy || !smartSearch.strategyId) return;
  const projectId = state.project?.id;
  const strategyId = smartSearch.strategyId;
  if (!projectId) return;
  const seq = ++smartSearch.strategySeq;
  smartSearch.strategyBusy = true;
  smartSearch.strategyError = null;
  renderSmartSearch();
  try {
    const result = await request(`/api/search/strategies/${encodeURIComponent(strategyId)}`, "PUT", { projectId, strategy: smartSearch.strategy, confirmed: true });
    if (seq !== smartSearch.strategySeq || state.project?.id !== projectId) return;
    if (result?.strategy) {
      const { strategy, types } = normalizeStrategy(result.strategy);
      smartSearch.strategy = strategy;
      smartSearch.strategyTypes = types;
      smartSearch.queryEn = strategyText("queryEn");
      smartSearch.queryZh = strategyText("queryZh");
    }
    smartSearch.strategyConfirmed = result?.confirmed !== false;
    if (smartSearch.strategyConfirmed) {
      smartSearch.confirmedQueryEn = smartSearch.queryEn.trim();
      smartSearch.confirmedQueryZh = smartSearch.queryZh.trim();
    }
    notify("检索式已保存并确认。");
  } catch (error) {
    if (seq !== smartSearch.strategySeq || state.project?.id !== projectId) return;
    smartSearch.strategyError = error.message;
  } finally {
    if (seq === smartSearch.strategySeq) { smartSearch.strategyBusy = false; renderSmartSearch(); }
  }
}

async function startSearchRun() {
  if (smartSearch.runBusy) return;
  const projectId = state.project?.id;
  if (!projectId) return;
  const sources = Object.keys(sourceLabels).filter(key => smartSearch.sources[key]);
  if (!sources.length) {
    smartSearch.runError = "请至少勾选一个检索来源。";
    renderSmartSearch();
    return;
  }
  const query = smartSearch.queryEn.trim();
  const queryZh = smartSearch.queryZh.trim();
  const usesOnline = Boolean(smartSearch.sources.openalex || smartSearch.sources.crossref);
  if (usesOnline && !query) {
    smartSearch.runError = "检索 OpenAlex 或 Crossref 时必须填写英文检索式。";
    renderSmartSearch();
    return;
  }
  if (usesOnline && smartSearch.strategyId) {
    if (!smartSearch.strategyConfirmed) {
      smartSearch.runError = "当前检索策略尚未确认或已修改，请先点击「保存并确认检索式」，再发起联网检索（草稿已保留）。";
      renderSmartSearch();
      return;
    }
    if (query !== smartSearch.confirmedQueryEn || (queryZh && queryZh !== smartSearch.confirmedQueryZh)) {
      smartSearch.strategyConfirmed = false;
      smartSearch.runError = "当前检索式与已确认版本不一致，请重新点击「保存并确认检索式」，再发起联网检索（草稿已保留）。";
      renderSmartSearch();
      return;
    }
  }
  if (smartSearch.sources.ris && !smartSearch.risText.trim()) {
    smartSearch.runError = "已勾选本地 RIS 来源，请先选择 RIS 文件或粘贴 RIS 文本。";
    renderSmartSearch();
    return;
  }
  const body = {
    projectId,
    sources,
    limitPerSource: clampLimit(),
    enrichMissingAbstracts: Boolean(smartSearch.enrichMissingAbstracts),
  };
  if (query) body.query = query;
  if (smartSearch.queryZh.trim()) body.queryZh = smartSearch.queryZh.trim();
  if (smartSearch.strategyId) body.strategyId = smartSearch.strategyId;
  const yearFrom = parseYear(smartSearch.yearFrom);
  const yearTo = parseYear(smartSearch.yearTo);
  if (yearFrom != null) body.yearFrom = yearFrom;
  if (yearTo != null) body.yearTo = yearTo;
  if (smartSearch.sources.ris) {
    body.risText = smartSearch.risText;
    body.risBatchLabel = smartSearch.risFileName ? `Zotero-RIS · ${smartSearch.risFileName}` : "Zotero-RIS";
  }
  const seq = ++smartSearch.runSeq;
  smartSearch.runBusy = true;
  smartSearch.runError = null;
  renderSmartSearch();
  try {
    const result = await request("/api/search/run", "POST", body);
    if (seq !== smartSearch.runSeq || state.project?.id !== projectId) return;
    applyRun(result);
    smartSearch.runsHistory = [smartSearch.activeRun, ...smartSearch.runsHistory.filter(run => run.runId !== smartSearch.activeRun.runId)];
    smartSearch.historyLoaded = true;
    notify("检索完成，请核对候选文献后确认导入。");
  } catch (error) {
    if (seq !== smartSearch.runSeq || state.project?.id !== projectId) return;
    smartSearch.runError = error.message;
  } finally {
    if (seq === smartSearch.runSeq) { smartSearch.runBusy = false; renderSmartSearch(); }
  }
}

async function loadRunHistory() {
  const projectId = state.project?.id;
  if (!projectId || smartSearch.historyLoading) return;
  const seq = ++smartSearch.historySeq;
  smartSearch.historyLoading = true;
  smartSearch.historyError = null;
  renderSmartSearch();
  try {
    const result = await request(`/api/search/runs?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== smartSearch.historySeq || state.project?.id !== projectId) return;
    const list = Array.isArray(result) ? result : (Array.isArray(result?.runs) ? result.runs : []);
    smartSearch.runsHistory = list;
    smartSearch.historyLoaded = true;
    if (!smartSearch.activeRun && list[0]?.runId) await loadRun(list[0].runId);
  } catch (error) {
    if (seq !== smartSearch.historySeq || state.project?.id !== projectId) return;
    smartSearch.historyError = error.message;
    smartSearch.historyLoaded = true;
  } finally {
    if (seq === smartSearch.historySeq) { smartSearch.historyLoading = false; renderSmartSearch(); }
  }
}

async function loadRun(runId) {
  const projectId = state.project?.id;
  if (!runId || !projectId || smartSearch.runBusy) return;
  const seq = ++smartSearch.runSeq;
  smartSearch.runBusy = true;
  smartSearch.runError = null;
  renderSmartSearch();
  try {
    const result = await request(`/api/search/runs/${encodeURIComponent(runId)}`);
    if (seq !== smartSearch.runSeq || state.project?.id !== projectId) return;
    applyRun(result);
  } catch (error) {
    if (seq !== smartSearch.runSeq || state.project?.id !== projectId) return;
    smartSearch.runError = error.message;
  } finally {
    if (seq === smartSearch.runSeq) { smartSearch.runBusy = false; renderSmartSearch(); }
  }
}

async function handleRisFile(file) {
  const pid = state.project?.id;
  const seq = ++smartSearch.risSeq;
  try {
    const content = await readFile(file);
    if (seq !== smartSearch.risSeq || state.project?.id !== pid) return;
    smartSearch.risText = content;
    smartSearch.risFileName = file.name || "";
    smartSearch.runError = null;
  } catch (error) {
    if (seq !== smartSearch.risSeq || state.project?.id !== pid) return;
    smartSearch.risText = "";
    smartSearch.risFileName = "";
    smartSearch.runError = error.message;
  }
  renderSmartSearch();
}

function selectCandidates(mode) {
  const candidates = smartSearch.activeRun?.candidates || [];
  const available = candidates.filter(candidate => candidate.imported !== true);
  const picked = mode === "all" ? available
    : mode === "new" ? available.filter(candidate => candidate.dedupeStatus !== "existing_project_match")
    : mode === "abstract" ? available.filter(candidate => candidate.abstractStatus === "available" || candidate.abstractStatus === "enriched")
    : [];
  smartSearch.selectedIds = new Set(picked.map(candidate => candidate.candidateId).filter(Boolean));
  renderSmartSearch();
}

async function importSelected() {
  if (smartSearch.importBusy) return;
  const run = smartSearch.activeRun;
  const projectId = state.project?.id;
  if (!run?.runId || !projectId) return;
  const candidateIds = run.candidates
    .filter(candidate => candidate.imported !== true && smartSearch.selectedIds.has(candidate.candidateId))
    .map(candidate => candidate.candidateId)
    .filter(Boolean);
  if (!candidateIds.length) {
    smartSearch.importError = "请先勾选至少一条尚未导入的候选文献。";
    renderSmartSearch();
    return;
  }
  const seq = ++smartSearch.importSeq;
  smartSearch.importBusy = true;
  smartSearch.importError = null;
  smartSearch.importMessage = null;
  renderSmartSearch();
  try {
    const result = await request(`/api/search/runs/${encodeURIComponent(run.runId)}/import`, "POST", { projectId, revision: state.project.revision, candidateIds });
    if (seq !== smartSearch.importSeq || state.project?.id !== projectId) return;
    const imported = new Set(candidateIds);
    for (const candidate of run.candidates) if (imported.has(candidate.candidateId)) candidate.imported = true;
    smartSearch.selectedIds = new Set([...smartSearch.selectedIds].filter(id => !imported.has(id)));
    smartSearch.importMessage = result || {};
    let refreshed = true;
    try {
      await refreshProject(projectId);
    } catch {
      refreshed = false;
    }
    if (refreshed) {
      notify(`已导入：新增 ${num(result?.added)} 条，合并 ${num(result?.merged)} 条。`);
    } else {
      notify(`已导入（新增 ${num(result?.added)}，合并 ${num(result?.merged)}），但刷新项目失败，请手动刷新页面。`, true);
    }
  } catch (error) {
    if (seq !== smartSearch.importSeq || state.project?.id !== projectId) return;
    if (error.status === 409) {
      try {
        await refreshProject(projectId);
        smartSearch.importError = `项目版本已变化（409），已自动同步最新版本 ${state.project?.revision ?? ""}，请核对后重新点击导入。`;
      } catch {
        smartSearch.importError = `项目版本已变化（409），请刷新页面后重新导入：${error.message}`;
      }
    } else {
      smartSearch.importError = error.message;
    }
  } finally {
    if (seq === smartSearch.importSeq) { smartSearch.importBusy = false; renderSmartSearch(); }
  }
}

function strategyPanel() {
  const live = smartSearch.strategyMode === "live";
  return `<section class="panel ss-panel">
    <div class="ss-head"><h2>研究问题与检索策略生成</h2>
      <div class="ai-badges">${tag(live ? "真实大模型 (live)" : "离线模拟 (mock)", live ? "good" : "warn")}${smartSearch.strategyId ? tag(smartSearch.strategyConfirmed ? "检索式已确认" : "检索式待确认", smartSearch.strategyConfirmed ? "good" : "warn") : ""}</div>
    </div>
    <p class="ai-note">先写下研究问题，再生成结构化检索策略；生成结果可逐项人工修改，确认后才会作为检索依据。</p>
    <div class="form-grid">
      <label class="field wide"><span>研究问题</span><textarea id="ss-question" data-focus="ss-question" rows="3" placeholder="例如 MEMS 差压传感器温度补偿的机器学习方法">${esc(smartSearch.question)}</textarea></label>
    </div>
    <div class="ss-row">
      <label class="field ss-mode"><span>生成模式</span><select id="ss-strategy-mode" data-focus="ss-strategy-mode">
        <option value="mock" ${live ? "" : "selected"}>离线模拟 mock（不调用大模型）</option>
        <option value="live" ${live ? "selected" : ""}>真实大模型 live</option>
      </select></label>
      <div class="actions ss-actions">
        ${btn("从研究方案填充", "ss-fill-question", "", "", smartSearch.strategyBusy ? "disabled" : "")}
        <button type="button" class="btn primary" data-action="ss-generate-strategy" ${smartSearch.strategyBusy ? "disabled" : ""}>${icon("search", 17)}${smartSearch.strategyBusy ? "正在生成…" : "生成检索策略"}</button>
      </div>
    </div>
    ${live ? `<label class="ai-confirm-check"><input type="checkbox" id="ss-confirm-live" data-focus="ss-confirm-live" ${smartSearch.confirmedLive ? "checked" : ""}><span>确认调用真实大模型生成检索策略（可能产生 API 调用与费用）</span></label>` : ""}
    ${smartSearch.strategyError ? `<p class="notice error">${esc(smartSearch.strategyError)}</p>` : ""}
    ${smartSearch.strategy ? `<div class="form-grid ss-strategy-grid">${strategyFields.map(([key, label]) => `<label class="field${key === "queryEn" || key === "queryZh" ? " wide" : ""}"><span>${esc(label)}</span><textarea data-smart-strategy="${key}" data-focus="ss-strategy-${key}" rows="${key === "queryEn" || key === "queryZh" ? 3 : 3}" placeholder="${key === "queryEn" || key === "queryZh" ? "可直接编辑检索式" : "每行一条"}">${esc(strategyText(key))}</textarea></label>`).join("")}</div>
      <div class="form-actions"><span class="save-hint">${smartSearch.strategyConfirmed ? "检索式已确认保存，可直接开始检索。" : "确认后才会作为检索依据。"}</span>
      <button type="button" class="btn primary" data-action="ss-save-strategy" ${smartSearch.strategyBusy || !smartSearch.strategyId ? "disabled" : ""}>${icon("check", 17)}保存并确认检索式</button></div>`
    : '<p class="ai-muted">尚未生成检索策略。</p>'}
  </section>`;
}

function runStatsBlock() {
  const run = smartSearch.activeRun;
  if (!run) return "";
  const stats = run.stats || {};
  const cells = [["总命中数", stats.totalHits], ["实际获取", stats.fetchedCount], ["去重数", stats.dedupedCount], ["唯一文献", stats.uniqueCount], ["缺摘要", stats.missingAbstractCount], ["已补全摘要", stats.enrichedAbstractCount], ["可进入初筛", stats.screenableCount]];
  const cellHtml = ([label, value]) => `<div class="ai-count"><strong>${value == null ? "—" : num(value)}</strong><span>${esc(label)}</span></div>`;
  return `<div class="ai-counts ss-stats">${cells.map(cellHtml).join("")}</div>`;
}

function runSourcesBlock() {
  const sources = smartSearch.activeRun?.sources || [];
  if (!sources.length) return "";
  return `<div class="ss-source-list">${sources.map(source => `<div class="ss-source ${source.status === "failed" ? "failed" : ""}">
    <span class="ss-source-name">${esc(sourceLabels[source.source] || source.source || "未知来源")}</span>
    ${tag(source.status === "failed" ? "失败" : "完成", source.status === "failed" ? "bad" : "good")}
    <span class="ss-source-meta">命中 ${source.totalHits == null ? "—" : num(source.totalHits)} · 实际获取 ${source.fetchedCount == null ? "—" : num(source.fetchedCount)}</span>
    ${source.rateLimitRemaining != null ? `<span class="ss-source-meta">限流剩余 ${num(source.rateLimitRemaining)}</span>` : ""}
    ${source.error ? `<span class="ss-source-error">${esc(source.errorCode ? `${source.errorCode} · ` : "")}${esc(source.error)}</span>` : ""}
  </div>`).join("")}</div>`;
}

function runHistoryBlock() {
  const runs = smartSearch.runsHistory;
  const options = runs.map(run => {
    const parts = [formattedDate(run.createdAt || run.created_at) || run.runId || "未命名批次", runStatusLabels[run.status] || run.status || "未知"];
    if (run.stats?.uniqueCount != null) parts.push(`唯一 ${num(run.stats.uniqueCount)}`);
    return `<option value="${esc(run.runId)}" ${run.runId === smartSearch.activeRun?.runId ? "selected" : ""}>${esc(parts.join(" · "))}</option>`;
  }).join("");
  return `<div class="ss-history">
    <label class="field ss-history-picker"><span>历史检索批次</span><select id="ss-run-select" data-focus="ss-run-select">${runs.length ? options : '<option value="">暂无历史批次</option>'}</select></label>
    <div class="actions">${btn("刷新批次", "ss-refresh-runs", "", "", smartSearch.historyLoading || smartSearch.runBusy ? "disabled" : "")}</div>
  </div>
  ${smartSearch.historyLoading ? '<p class="ai-muted">正在读取历史检索批次…</p>' : ""}
  ${smartSearch.historyError ? `<p class="notice error">读取历史批次失败：${esc(smartSearch.historyError)}</p>` : ""}`;
}

function configPanel() {
  const run = smartSearch.activeRun;
  const ris = smartSearch.sources.ris;
  return `<section class="panel ss-panel">
    <div class="ss-head"><h2>多来源文献检索配置与统计</h2>
      ${run ? `<div class="ai-badges">${tag(runStatusLabels[run.status] || run.status || "未知", run.status === "failed" ? "bad" : run.status === "partial" ? "warn" : "good")}${run.batchId ? tag(`批次 ${run.batchId}`) : ""}</div>` : ""}
    </div>
    <p class="ai-note">检索式、年份范围和每源上限都可以在这里直接调整；单个来源失败不会中断其余来源。</p>
    <div class="form-grid">
      <label class="field wide"><span>英文检索式</span><textarea id="ss-query-en" data-focus="ss-query-en" rows="3" placeholder="例如 MEMS differential pressure sensor AND temperature compensation">${esc(smartSearch.queryEn)}</textarea></label>
      <label class="field wide"><span>中文检索式（可选）</span><textarea id="ss-query-zh" data-focus="ss-query-zh" rows="2">${esc(smartSearch.queryZh)}</textarea></label>
      <label class="field"><span>起始年份</span><input type="number" id="ss-year-from" data-focus="ss-year-from" step="1" min="1900" max="2100" value="${esc(smartSearch.yearFrom)}" placeholder="例如 2015"></label>
      <label class="field"><span>结束年份</span><input type="number" id="ss-year-to" data-focus="ss-year-to" step="1" min="1900" max="2100" value="${esc(smartSearch.yearTo)}" placeholder="例如 2026"></label>
      <label class="field"><span>每源上限（1-50）</span><input type="number" id="ss-limit" data-focus="ss-limit" step="1" min="1" max="50" value="${esc(smartSearch.limitPerSource)}"></label>
    </div>
    <div class="ss-sources">${Object.keys(sourceLabels).map(key => `<label class="ss-check"><input type="checkbox" data-smart-source="${key}" data-focus="ss-source-${key}" ${smartSearch.sources[key] ? "checked" : ""}><span>${esc(sourceLabels[key])}</span></label>`).join("")}</div>
    <label class="ss-check"><input type="checkbox" id="ss-enrich" data-focus="ss-enrich" ${smartSearch.enrichMissingAbstracts ? "checked" : ""}><span>尝试通过公开 DOI 接口补全缺失摘要（仅公开元数据，不下载受限全文）</span></label>
    ${ris ? `<div class="form-grid ss-ris">
      <label class="field"><span>本地 RIS 文件</span><input type="file" id="ss-ris-file" data-focus="ss-ris-file" accept=".ris,.txt"></label>
      <label class="field wide"><span>RIS 文本（可直接粘贴或修改）</span><textarea id="ss-ris-text" data-focus="ss-ris-text" rows="4">${esc(smartSearch.risText)}</textarea></label>
      ${smartSearch.risFileName ? `<p class="ai-note">已读取文件：${esc(smartSearch.risFileName)}</p>` : ""}
    </div>` : ""}
    <div class="form-actions"><span class="save-hint">${run ? `当前批次 ${esc(run.batchId || run.runId || "")} · 候选 ${run.candidates.length} 条` : "尚未执行检索。"}</span>
      <button type="button" class="btn primary" data-action="ss-run" ${smartSearch.runBusy ? "disabled" : ""}>${icon("search", 17)}${smartSearch.runBusy ? "正在检索…" : "开始检索"}</button></div>
    ${smartSearch.runError ? `<p class="notice error">${esc(smartSearch.runError)}</p>` : ""}
    ${runStatsBlock()}
    ${runSourcesBlock()}
    ${runHistoryBlock()}
  </section>`;
}

function candidateRow(candidate) {
  const id = candidate.candidateId || "";
  const imported = candidate.imported === true;
  const sources = Array.isArray(candidate.sources) && candidate.sources.length ? candidate.sources : [candidate.sourceDatabase].filter(Boolean);
  const abstractStatus = candidate.abstractStatus || (candidate.abstractText ? "available" : "needs_abstract");
  const dedupeStatus = candidate.dedupeStatus || "new";
  const href = safeUrl(candidate.sourceUrl);
  const abstract = String(candidate.abstractText ?? "");
  return `<tr>
    <td class="ss-col-check"><input type="checkbox" data-smart-candidate="${esc(id)}" data-focus="ss-candidate-${esc(id)}" aria-label="选择该文献" ${smartSearch.selectedIds.has(id) ? "checked" : ""} ${imported || !id ? "disabled" : ""}></td>
    <td class="ss-col-title">
      <div class="ss-title">${esc(candidate.title || "（无题名）")}</div>
      ${href ? `<div class="ss-meta-line"><a href="${esc(href)}" target="_blank" rel="noopener noreferrer">打开原始链接</a></div>` : ""}
      ${abstract ? `<details class="ss-abstract"><summary>${abstractStatus === "enriched" ? "查看摘要（已补全）" : "查看摘要"}</summary><p>${esc(abstract)}</p></details>` : ""}
      ${imported ? '<p class="ss-hint">该文献已导入当前项目。</p>' : ""}
    </td>
    <td class="ss-col-meta">
      <div>${esc(candidate.authors || "—")}</div>
      <div class="ss-meta-line">${esc(candidate.year || "—")} · ${esc(candidate.journal || "—")}</div>
    </td>
    <td class="ss-col-doi">${esc(candidate.doi || "—")}</td>
    <td class="ss-col-tags"><div class="ss-badges">${sources.length ? sources.map(source => tag(sourceLabels[source] || source, sources.length > 1 ? "info" : "")).join("") : '<span class="ss-meta-line">—</span>'}</div></td>
    <td class="ss-col-tags">${tag(abstractStatusLabels[abstractStatus] || abstractStatus, abstractStatusTones[abstractStatus] || "")}</td>
    <td class="ss-col-tags">
      <div class="ss-badges">${tag(dedupeStatusLabels[dedupeStatus] || dedupeStatus, dedupeStatusTones[dedupeStatus] || "")}</div>
      ${dedupeStatus === "doi_conflict_kept" ? '<p class="ss-hint conflict">双方 DOI 不同，已独立保留</p>' : ""}
      ${dedupeStatus === "existing_project_match" ? '<p class="ss-hint">仅合并来源与空字段，绝不覆盖人工评审结论</p>' : ""}
    </td>
    <td class="ss-col-tags">${tag(candidate.fulltextStatus || "待获取")}</td>
  </tr>`;
}

function candidatesPanel() {
  const run = smartSearch.activeRun;
  if (!run) {
    return `<section class="panel ss-panel"><div class="ss-head"><h2>候选文献预览与确认导入</h2></div>
      <p class="ai-muted">完成一次检索后，这里会列出候选文献供人工确认导入。</p></section>`;
  }
  const candidates = run.candidates;
  const available = candidates.filter(candidate => candidate.imported !== true);
  const selected = available.filter(candidate => smartSearch.selectedIds.has(candidate.candidateId)).length;
  const message = smartSearch.importMessage;
  return `<section class="panel ss-panel">
    <div class="ss-head"><h2>候选文献预览与确认导入</h2>
      <div class="ai-badges">${tag(`候选 ${candidates.length} 条`)}${tag(`已选 ${selected} 条`, selected ? "good" : "")}</div>
    </div>
    <p class="ai-note">导入前请人工核对；重复文献只会合并来源批次并补全空字段，绝不覆盖已有评审结论。</p>
    <div class="ss-quick">
      ${btn("全选", "ss-select-all", "", "", available.length ? "" : "disabled")}
      ${btn("全不选", "ss-select-none", "", "", available.length ? "" : "disabled")}
      ${btn("仅选新增", "ss-select-new", "", "", available.length ? "" : "disabled")}
      ${btn("仅选有摘要", "ss-select-abstract", "", "", available.length ? "" : "disabled")}
    </div>
    ${candidates.length ? `<div class="table-scroll"><table class="ss-table"><thead><tr>
      <th scope="col" class="ss-col-check"><span class="ai-label">选择</span></th>
      <th scope="col" class="ss-col-title">标题与摘要</th>
      <th scope="col" class="ss-col-meta">作者 / 年份 / 期刊</th>
      <th scope="col" class="ss-col-doi">DOI</th>
      <th scope="col" class="ss-col-tags">来源</th>
      <th scope="col" class="ss-col-tags">摘要状态</th>
      <th scope="col" class="ss-col-tags">去重状态</th>
      <th scope="col" class="ss-col-tags">全文</th>
    </tr></thead><tbody>${candidates.map(candidateRow).join("")}</tbody></table></div>`
    : '<p class="ai-muted">本次检索没有返回候选文献。</p>'}
    ${smartSearch.importError ? `<p class="notice error">${esc(smartSearch.importError)}</p>` : ""}
    ${message ? `<p class="notice good">导入完成：新增 ${num(message.added)} 条，合并 ${num(message.merged)} 条，DOI 冲突 ${num(message.doiConflicts)} 条，新增检索批次 ${num(message.searchRecordsAdded)} 个，项目版本 ${message.revision == null ? "—" : num(message.revision)}。</p>` : ""}
    <div class="form-actions ss-import-bar">
      <span class="save-hint">已选 ${selected} / ${available.length} 条可导入文献</span>
      <div class="actions">
        ${message ? btn("前往 AI 初筛", "goto-screening", "review", "soft") : ""}
        <button type="button" class="btn primary" data-action="ss-import" ${smartSearch.importBusy || !selected ? "disabled" : ""}>${icon("upload", 17)}${smartSearch.importBusy ? "正在导入…" : "导入已选文献到当前项目"}</button>
      </div>
    </div>
  </section>`;
}

function smartSearchMarkup() {
  return `${strategyPanel()}${configPanel()}${candidatesPanel()}`;
}

function renderSmartSearch() {
  const root = document.getElementById("ss-root");
  if (!root) return;
  const active = document.activeElement;
  const focusKey = active && root.contains(active) ? active.dataset.focus : null;
  const scrolls = {};
  root.querySelectorAll("[data-scroll]").forEach(node => { scrolls[node.dataset.scroll] = node.scrollTop; });
  root.innerHTML = smartSearchMarkup();
  root.querySelectorAll("[data-scroll]").forEach(node => { if (scrolls[node.dataset.scroll] != null) node.scrollTop = scrolls[node.dataset.scroll]; });
  /* 按 data-focus 值逐个比对恢复焦点，避免把外部 ID 拼进选择器。 */
  if (focusKey) {
    const next = [...root.querySelectorAll("[data-focus]")].find(node => node.dataset.focus === focusKey);
    next?.focus({ preventScroll: true });
  }
}

function mountSmartSearch() {
  if (!smartSearch.historyLoaded && !smartSearch.historyLoading) loadRunHistory();
}

function smartSearchPage() {
  return `${heading("smart-search", "")}<div id="ss-root">${smartSearchMarkup()}</div>`;
}

const isKnowledgeView = () => state.view === "knowledge";

function unmountKnowledge() {
  if (knowledge.timer) { clearTimeout(knowledge.timer); knowledge.timer = null; }
  lastKnowledgeMarkup = null;
  if (pagePreview.open) closePagePreview();
  if (knowledge.linkRowId) closeLinkDialog();
}

/* 切项目时立即清空全部知识库状态：文档、任务、答案、证据、页预览与令牌全部作废，绝不串数据。 */
function resetKnowledge() {
  unmountKnowledge();
  knowledge.statusSeq++;
  knowledge.docsSeq++;
  knowledge.jobSeq++;
  knowledge.searchSeq++;
  knowledge.askSeq++;
  knowledge.pageSeq++;
  knowledge.uploadSeq++;
  Object.assign(knowledge, {
    status: null, statusLoading: false, statusError: null,
    documents: [], docsLoading: false, docsError: null, docsLoaded: false,
    lastJob: null, jobLoading: false, jobError: null,
    indexBusy: null, indexError: null, indexNotice: null,
    uploadBusy: false, uploadError: null, uploadResult: null,
    linkReportId: "", linkBusy: null, linkError: null,
    linkRowId: null, linkReportIdForRow: "", linkDocs: [], linkDocsLoading: false, linkDocsError: null, linkUploadBusy: false, linkUploadError: null, linkUploadResult: null,
    query: "", topK: 5, searchMode: "hybrid", answerMode: "extractive",
    rerankerMode: "heuristic", responseStyle: "evidence", useExpansion: true, optionsOpen: false,
    sourceFilter: "", yearFrom: "", yearTo: "",
    confirmedLive: false, preview: null, previewBusy: false, previewError: null,
    askBusy: false, askError: null, answer: null, answerId: null, activeEvidence: null, history: [],
  });
  knowledge.selectedDocIds = new Set();
}

function mountKnowledge() {
  if (!knowledge.status && !knowledge.statusLoading) loadKnowledgeStatus();
  if (!knowledge.docsLoaded && !knowledge.docsLoading) loadDocuments();
  if (knowledge.lastJob && isActiveStatus(knowledge.lastJob.status) && !knowledge.jobLoading) loadJob(knowledge.lastJob.jobId, { silent: true });
  p4MountKnowledge();
}

function scheduleKnowledgePolling() {
  if (knowledge.timer) { clearTimeout(knowledge.timer); knowledge.timer = null; }
  if (!isKnowledgeView() || document.hidden || !state.project) return;
  const jobId = knowledge.lastJob?.jobId;
  if (!jobId || !isActiveStatus(knowledge.lastJob?.status)) return;
  knowledge.timer = setTimeout(() => { knowledge.timer = null; loadJob(jobId, { silent: true }); }, POLL_INTERVAL);
}

function renderKnowledge() {
  const root = document.getElementById("kn-root");
  if (!root) return;
  const markup = knowledgeMarkup();
  if (markup === lastKnowledgeMarkup) return;
  lastKnowledgeMarkup = markup;
  const active = document.activeElement;
  const focusKey = active && root.contains(active) ? active.dataset.focus : null;
  const caret = focusKey && typeof active.selectionStart === "number" ? [active.selectionStart, active.selectionEnd] : null;
  /* 重新渲染会销毁 file input：保留用户已选文件，避免「上传」时提示未选择文件。 */
  const pickedFile = root.querySelector("#kn-file")?.files?.[0] || null;
  root.innerHTML = markup;
  if (pickedFile) restoreFileInput("kn-file", pickedFile);
  if (focusKey) {
    const next = [...root.querySelectorAll("[data-focus]")].find(node => node.dataset.focus === focusKey);
    if (next) {
      next.focus({ preventScroll: true });
      if (caret && typeof next.setSelectionRange === "function") {
        try { next.setSelectionRange(caret[0], caret[1]); } catch { /* 非文本控件不支持选区 */ }
      }
    }
  }
}

function restoreFileInput(id, file) {
  const input = document.getElementById(id);
  if (!input || !file || typeof DataTransfer !== "function") return;
  try {
    const transfer = new DataTransfer();
    transfer.items.add(file);
    input.files = transfer.files;
  } catch { /* 浏览器不支持时保持为空，用户需重新选择 */ }
}

function renderKnowledgeIfMounted() {
  if (isKnowledgeView()) renderKnowledge();
}

async function loadKnowledgeStatus() {
  const projectId = state.project?.id;
  if (!projectId) return;
  const seq = ++knowledge.statusSeq;
  knowledge.statusLoading = true;
  renderKnowledgeIfMounted();
  try {
    const status = await request(`/api/projects/${encodeURIComponent(projectId)}/knowledge/status`);
    if (seq !== knowledge.statusSeq || state.project?.id !== projectId) return;
    knowledge.status = status;
    knowledge.statusError = null;
    const jobId = status?.lastJob?.jobId || null;
    if (jobId && knowledge.lastJob?.jobId !== jobId) {
      knowledge.lastJob = status.lastJob;
      loadJob(jobId, { silent: true });
    } else if (!jobId) {
      knowledge.lastJob = null;
    }
  } catch (error) {
    if (seq !== knowledge.statusSeq || state.project?.id !== projectId) return;
    knowledge.statusError = error.message;
  }
  if (seq !== knowledge.statusSeq || state.project?.id !== projectId) return;
  knowledge.statusLoading = false;
  renderKnowledgeIfMounted();
  scheduleKnowledgePolling();
}

async function loadDocuments() {
  const projectId = state.project?.id;
  if (!projectId) return;
  const seq = ++knowledge.docsSeq;
  knowledge.docsLoading = true;
  renderKnowledgeIfMounted();
  try {
    const result = await request(`/api/projects/${encodeURIComponent(projectId)}/documents`);
    if (seq !== knowledge.docsSeq || state.project?.id !== projectId) return;
    const documents = Array.isArray(result) ? result : (Array.isArray(result?.documents) ? result.documents : []);
    knowledge.documents = documents.filter(entry => entry && typeof entry === "object");
    knowledge.docsLoaded = true;
    knowledge.docsError = null;
    knowledge.linkDocsError = null;
    const valid = new Set(knowledge.documents.map(document => document.documentId).filter(Boolean));
    knowledge.selectedDocIds = new Set([...knowledge.selectedDocIds].filter(id => valid.has(id)));
    if (knowledge.linkRowId) knowledge.linkDocs = docsLinkedToRow(knowledge.linkRowId);
  } catch (error) {
    if (seq !== knowledge.docsSeq || state.project?.id !== projectId) return;
    knowledge.docsError = error.message;
    knowledge.linkDocsError = error.message;
    knowledge.docsLoaded = true;
  }
  if (seq !== knowledge.docsSeq || state.project?.id !== projectId) return;
  knowledge.docsLoading = false;
  knowledge.linkDocsLoading = false;
  renderKnowledgeIfMounted();
  /* P3 页面复用同一份文档列表：加载完成后同步刷新，避免停留在「正在读取项目文档」。 */
  if (isExtractionView()) renderExtraction();
  if (isComparisonView()) renderComparison();
  if (knowledge.linkRowId && !knowledge.linkUploadBusy && !dialog.open) showLinkDialog();
  /* 筛选台账操作列与页头按钮需要显示已关联 PDF 数：文档加载完成后同步刷新。 */
  if (state.view === "screening") {
    if (document.getElementById("record-body")) updateRecords();
    const headingButton = document.getElementById("kn-pdf-button");
    if (headingButton) headingButton.outerHTML = knPdfButton();
  }
}

async function loadJob(jobId, { silent = false } = {}) {
  const projectId = state.project?.id;
  if (!jobId || !projectId) return;
  const seq = ++knowledge.jobSeq;
  const previousStatus = knowledge.lastJob?.status;
  if (!silent) { knowledge.jobLoading = true; renderKnowledgeIfMounted(); }
  try {
    const job = await request(`/api/knowledge/jobs/${encodeURIComponent(jobId)}?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== knowledge.jobSeq || state.project?.id !== projectId) return;
    knowledge.lastJob = { ...(knowledge.lastJob || {}), ...job };
    knowledge.jobError = null;
  } catch (error) {
    if (seq !== knowledge.jobSeq || state.project?.id !== projectId) return;
    knowledge.jobError = error.message;
  }
  if (seq !== knowledge.jobSeq || state.project?.id !== projectId) return;
  knowledge.jobLoading = false;
  renderKnowledgeIfMounted();
  /* 任务从进行中变为终态时才回读状态与文档列表，避免用旧快照冒充最新结果。 */
  if (isActiveStatus(previousStatus) && !isActiveStatus(knowledge.lastJob?.status)) { loadKnowledgeStatus(); loadDocuments(); }
  scheduleKnowledgePolling();
}

/* 只用 ID 做路径参数，绝不把文件名或本机路径拼进 URL。 */
function documentFileUrl(documentId, pageNumber) {
  const projectId = state.project?.id;
  if (!documentId || !projectId) return "";
  const base = `/api/documents/${encodeURIComponent(documentId)}/file?projectId=${encodeURIComponent(projectId)}`;
  const page = Number(pageNumber);
  return Number.isInteger(page) && page > 0 ? `${base}#page=${page}` : base;
}

async function uploadPdf(file, { screeningRowId = "", reportId = "" } = {}) {
  const projectId = state.project?.id;
  if (!projectId) throw new Error("当前没有打开的项目。");
  if (!file) throw new Error("请先选择 PDF 文件。");
  if (file.size > 20 * 1024 * 1024) throw new Error("PDF 超过 20 MB 上限，请拆分或压缩后重试。");
  const body = new FormData();
  body.append("file", file, file.name || "document.pdf");
  if (screeningRowId) body.append("screeningRowId", screeningRowId);
  if (reportId) body.append("reportId", reportId);
  let response;
  try {
    response = await fetch(`/api/projects/${encodeURIComponent(projectId)}/documents`, { method: "POST", body });
  } catch {
    throw new Error("无法连接本机服务，请确认工作台仍在运行后重试。");
  }
  const result = await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error(result?.error || "PDF 上传失败。");
    error.status = response.status;
    error.code = result?.code;
    throw error;
  }
  return result || {};
}

function uploadNotice(result) {
  const parts = [];
  if (result.deduplicated) parts.push("同项目内已存在相同内容的 PDF，已自动去重并补充关联。");
  if (result.ocrRequired || result.status === "needs_ocr") parts.push("该 PDF 几乎没有可提取文本（疑似扫描件），需先做 OCR 才能检索全文。");
  const blank = Array.isArray(result.blankPages) ? result.blankPages.length : 0;
  if (blank) parts.push(`有 ${blank} 页为空白页。`);
  return parts;
}

async function runIndex(action, executionMode) {
  if (knowledge.indexBusy) return;
  const projectId = state.project?.id;
  if (!projectId) return;
  knowledge.indexBusy = `${action}:${executionMode}`;
  knowledge.indexError = null;
  knowledge.indexNotice = null;
  renderKnowledgeIfMounted();
  let result;
  try {
    result = await request(`/api/projects/${encodeURIComponent(projectId)}/knowledge/index`, "POST", {
      action,
      executionMode,
      requestId: `ui-${crypto.randomUUID()}`,
    });
  } catch (error) {
    if (state.project?.id !== projectId) return;
    knowledge.indexBusy = null;
    /* n8n 未启动时后端返回 503 N8N_UNREACHABLE：原样报错，绝不伪装成成功。 */
    knowledge.indexError = error.code ? `${error.code} · ${error.message}` : error.message;
    renderKnowledgeIfMounted();
    notify(`索引任务失败：${error.message}`, true);
    return;
  }
  knowledge.indexBusy = null;
  if (state.project?.id !== projectId) return;
  const job = result?.job || result;
  if (job?.jobId) knowledge.lastJob = { ...job, executionPath: job.executionPath || result?.executionPath };
  knowledge.indexNotice = executionMode === "n8n"
    ? "已提交给本机 n8n 索引工作流，进度见下方任务状态。"
    : `本地索引已完成（${result?.executionPath || "python_local"}）。`;
  renderKnowledgeIfMounted();
  scheduleKnowledgePolling();
  await Promise.all([loadKnowledgeStatus(), loadDocuments()]);
}

async function deleteDocument(documentId) {
  const projectId = state.project?.id;
  if (!documentId || !projectId) return;
  if (!window.confirm("删除该 PDF？其关联、页面、切片与向量条目都会一并清除，其他报告与其他项目不受影响。")) return;
  try {
    await request(`/api/documents/${encodeURIComponent(documentId)}?projectId=${encodeURIComponent(projectId)}`, "DELETE");
    if (state.project?.id !== projectId) return;
    knowledge.selectedDocIds.delete(documentId);
    notify("文档已删除。");
  } catch (error) {
    if (state.project?.id !== projectId) return;
    notify(error.message, true);
  }
  await Promise.all([loadDocuments(), loadKnowledgeStatus()]);
  if (knowledge.answer?.citations?.some(citation => citation.documentId === documentId)) { knowledge.answer = null; knowledge.answerId = null; knowledge.activeEvidence = null; }
  knowledge.history = knowledge.history.filter(entry => !(entry.answer?.citations || []).some(citation => citation.documentId === documentId));
}

async function unlinkDocument(documentId, screeningRowId, reportId) {
  const projectId = state.project?.id;
  if (!documentId || !screeningRowId || !projectId) return;
  if (!window.confirm(`解除与报告 ${reportId || screeningRowId} 的关联？其他报告与其他项目的关联不受影响，PDF 本身保留。`)) return;
  knowledge.linkBusy = `${documentId}:${screeningRowId}`;
  knowledge.linkError = null;
  renderKnowledgeIfMounted();
  try {
    await request(`/api/documents/${encodeURIComponent(documentId)}/links/${encodeURIComponent(screeningRowId)}?projectId=${encodeURIComponent(projectId)}`, "DELETE");
    if (state.project?.id !== projectId) return;
    notify("已解除关联，PDF 仍保留在项目知识库中。");
  } catch (error) {
    if (state.project?.id !== projectId) return;
    knowledge.linkError = error.message;
  }
  knowledge.linkBusy = null;
  if (state.project?.id !== projectId) return;
  await loadDocuments();
}

async function linkDocumentToRow(documentId, screeningRowId, reportId) {
  const projectId = state.project?.id;
  if (!documentId || !screeningRowId || !projectId) return;
  knowledge.linkBusy = `${documentId}:${screeningRowId}`;
  knowledge.linkError = null;
  renderKnowledgeIfMounted();
  try {
    await request(`/api/documents/${encodeURIComponent(documentId)}/links`, "POST", { projectId, screeningRowId, reportId });
    if (state.project?.id !== projectId) return;
    notify(`已关联到报告 ${reportId || screeningRowId}。`);
  } catch (error) {
    if (state.project?.id !== projectId) return;
    knowledge.linkError = error.message;
  }
  knowledge.linkBusy = null;
  if (state.project?.id !== projectId) return;
  await loadDocuments();
}

async function submitKnowledgeUpload(file) {
  if (knowledge.uploadBusy) return;
  const projectId = state.project?.id;
  if (!projectId) return;
  const seq = ++knowledge.uploadSeq;
  knowledge.uploadBusy = true;
  knowledge.uploadError = null;
  knowledge.uploadResult = null;
  renderKnowledgeIfMounted();
  /* 后端按 screeningRowId 建关联；仅传 reportId 时先在本项目台账内定位对应行。 */
  const reportId = knowledge.linkReportId;
  const row = reportId ? (state.project.screening || []).find(item => item.reportId === reportId) : null;
  let result;
  try {
    result = await uploadPdf(file, { screeningRowId: row?.id || "", reportId });
  } catch (error) {
    if (seq !== knowledge.uploadSeq || state.project?.id !== projectId) return;
    knowledge.uploadBusy = false;
    knowledge.uploadError = error.code ? `${error.code} · ${error.message}` : error.message;
    renderKnowledgeIfMounted();
    return;
  }
  if (seq !== knowledge.uploadSeq || state.project?.id !== projectId) return;
  knowledge.uploadBusy = false;
  knowledge.uploadResult = result;
  /* 上传成功后清空文件选择与上一次手工选择的报告，避免下一份 PDF 误绑定到上一条报告。 */
  const input = document.getElementById("kn-file");
  if (input) input.value = "";
  knowledge.linkReportId = "";
  notify(result.deduplicated ? "已命中同内容 PDF，已去重并补充关联。" : "PDF 已上传，请确认下方状态。已自动回到「不关联」。");
  await Promise.all([loadDocuments(), loadKnowledgeStatus()]);
}

function clampTopK(value) {
  const parsed = Math.round(Number(value));
  if (!Number.isFinite(parsed)) return 5;
  return Math.min(20, Math.max(1, parsed));
}

function selectedDocumentIds() {
  return [...knowledge.selectedDocIds];
}

async function previewLiveChunks() {
  if (knowledge.previewBusy) return;
  const projectId = state.project?.id;
  const query = knowledge.query.trim();
  if (!projectId) return;
  if (!query) {
    knowledge.previewError = "请先填写问题，再预览将发送的原文片段。";
    renderKnowledgeIfMounted();
    return;
  }
  const seq = ++knowledge.searchSeq;
  knowledge.previewBusy = true;
  knowledge.previewError = null;
  knowledge.preview = null;
  renderKnowledgeIfMounted();
  try {
    const result = await request(`/api/projects/${encodeURIComponent(projectId)}/knowledge/search`, "POST", {
      query,
      topK: clampTopK(knowledge.topK),
      searchMode: knowledge.searchMode,
      rerankerMode: knowledge.rerankerMode,
      useExpansion: knowledge.useExpansion,
      responseStyle: knowledge.responseStyle,
      documentIds: selectedDocumentIds(),
    });
    if (seq !== knowledge.searchSeq || state.project?.id !== projectId) return;
    knowledge.preview = result;
  } catch (error) {
    if (seq !== knowledge.searchSeq || state.project?.id !== projectId) return;
    knowledge.previewError = error.message;
  }
  if (seq !== knowledge.searchSeq || state.project?.id !== projectId) return;
  knowledge.previewBusy = false;
  renderKnowledgeIfMounted();
}

async function askKnowledge() {
  if (knowledge.askBusy) return;
  const projectId = state.project?.id;
  const query = knowledge.query.trim();
  if (!projectId) return;
  if (!query) {
    knowledge.askError = "请先填写要问的问题。";
    renderKnowledgeIfMounted();
    return;
  }
  const live = knowledge.answerMode === "live";
  if (live && !knowledge.confirmedLive) {
    knowledge.askError = "真实大模型模式需要先预览将发送的原文片段并勾选确认框。";
    renderKnowledgeIfMounted();
    return;
  }
  if (live && !knowledge.preview) {
    knowledge.askError = "请先点击「预览将发送的原文片段」，确认发送范围后再提问。";
    renderKnowledgeIfMounted();
    return;
  }
  const seq = ++knowledge.askSeq;
  knowledge.askBusy = true;
  knowledge.askError = null;
  renderKnowledgeIfMounted();
  let result;
  try {
    result = await request(`/api/projects/${encodeURIComponent(projectId)}/knowledge/ask`, "POST", {
      query,
      topK: clampTopK(knowledge.topK),
      searchMode: knowledge.searchMode,
      rerankerMode: knowledge.rerankerMode,
      useExpansion: knowledge.useExpansion,
      responseStyle: knowledge.responseStyle,
      answerMode: knowledge.answerMode,
      confirmedLive: live ? true : false,
      documentIds: selectedDocumentIds(),
    });
  } catch (error) {
    if (seq !== knowledge.askSeq || state.project?.id !== projectId) return;
    knowledge.askBusy = false;
    knowledge.askError = error.code ? `${error.code} · ${error.message}` : error.message;
    renderKnowledgeIfMounted();
    return;
  }
  if (seq !== knowledge.askSeq || state.project?.id !== projectId) return;
  knowledge.askBusy = false;
  /* 历史仅在当前项目内保留；resetKnowledge() 在切项目时已整体清空。 */
  const entryId = `kn-${Date.now()}-${knowledge.history.length + 1}`;
  knowledge.answerId = entryId;
  knowledge.activeEvidence = null;
  knowledge.answer = { ...result, query };
  knowledge.history = [{ id: entryId, query, answer: knowledge.answer, at: new Date().toISOString() }, ...knowledge.history].slice(0, knowledgeHistoryLimit);
  renderKnowledgeIfMounted();
}

async function openPagePreview({ documentId, pageNumber, quote = "", filename = "", evidenceIndex = null }) {
  const projectId = state.project?.id;
  if (!documentId || !projectId) return;
  const page = Number(pageNumber);
  if (!Number.isInteger(page) || page < 1) {
    notify("该证据没有可用的物理页码。", true);
    return;
  }
  const seq = ++knowledge.pageSeq;
  pagePreview.open = true;
  pagePreview.loading = true;
  pagePreview.error = null;
  pagePreview.documentId = documentId;
  pagePreview.pageNumber = page;
  pagePreview.quote = quote;
  pagePreview.filename = filename;
  pagePreview.evidenceIndex = Number.isInteger(evidenceIndex) ? evidenceIndex : null;
  pagePreview.page = null;
  pagePreview.pageCount = null;
  pagePreview.seq = seq;
  showPagePreview();
  try {
    const result = await request(`/api/documents/${encodeURIComponent(documentId)}/pages/${encodeURIComponent(page)}?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== knowledge.pageSeq || !pagePreview.open || state.project?.id !== projectId) return;
    pagePreview.page = result;
    const total = Number(result?.pageCount ?? result?.document?.pageCount);
    pagePreview.pageCount = Number.isInteger(total) && total > 0 ? total : null;
  } catch (error) {
    if (seq !== knowledge.pageSeq || !pagePreview.open || state.project?.id !== projectId) return;
    pagePreview.error = error.message;
  }
  if (seq !== knowledge.pageSeq || !pagePreview.open) return;
  pagePreview.loading = false;
  showPagePreview();
}

function closePagePreview() {
  knowledge.pageSeq++;
  Object.assign(pagePreview, { open: false, loading: false, error: null, documentId: null, pageNumber: null, quote: "", filename: "", evidenceIndex: null, page: null, pageCount: null, seq: 0 });
  modalSubmit = null;
  /* 只有当前确实是页预览弹窗时才关闭，避免误关正在显示的其他对话框。 */
  if (dialog.open && dialog.querySelector('[data-action="kn-close-page"]')) dialog.close();
}

function pagePreviewBody() {
  if (pagePreview.loading && !pagePreview.page) return `<p class="ai-muted">正在读取 PDF 第 ${num(pagePreview.pageNumber)} 页原文…</p>`;
  if (pagePreview.error) return `<p class="notice error">${esc(pagePreview.error)}</p>`;
  const page = pagePreview.page;
  if (!page) return '<p class="ai-muted">没有可显示的页内容。</p>';
  const text = page.text ?? page.textContent ?? "";
  const located = locateQuote(text, pagePreview.quote);
  const chunks = Array.isArray(page.chunks) ? page.chunks : [];
  const blank = page.isBlank === true;
  const ocr = page.ocrRequired === true;
  return `<dl class="ai-meta kn-page-meta">
      <dt>文档</dt><dd>${esc(pagePreview.filename || page.filename || pagePreview.documentId || "—")}</dd>
      <dt>物理页码</dt><dd>第 ${num(page.pageNumber ?? pagePreview.pageNumber)} 页${pagePreview.pageCount ? ` / 共 ${num(pagePreview.pageCount)} 页` : ""}</dd>
      <dt>字符数</dt><dd>${num(page.charCount ?? text.length)}</dd>
      <dt>页状态</dt><dd>${blank ? tag("空白页", "warn") : tag("有文本", "good")}${ocr ? tag("需 OCR", "warn") : ""}</dd>
      <dt>本页切片</dt><dd>${chunks.length ? `${chunks.length} 条` : "无"}</dd>
    </dl>
    ${pagePreview.quote ? `<div class="ai-quote"><span class="ai-label">证据引句</span><blockquote>${esc(pagePreview.quote)}</blockquote>${located.hasQuote ? (located.located ? tag("已在本页原文中定位", "good") : tag("未能在本页原文中定位该引句", "bad")) : ""}</div>` : ""}
    <div class="ai-abstract kn-page-text" data-scroll="kn-page" tabindex="0" aria-label="PDF 物理页原文">${text ? located.html : `<p class="ai-muted">${blank ? "该页没有可提取文本（空白页）。" : ocr ? "该页没有可提取文本（扫描件，需 OCR）。" : "该页没有可提取文本。"}</p>`}</div>
    <p class="ai-note">以下为物理页提取文本高亮（非 PDF 渲染图）；页码为 PDF 物理页码（从 1 开始），不是印刷页码。</p>`;
}

function showPagePreview() {
  if (!pagePreview.open) return;
  const wasOpen = dialog.open;
  const active = document.activeElement;
  const focusKey = wasOpen && active && dialog.contains(active) ? active.dataset.focus : null;
  const scrollTop = dialog.scrollTop;
  const page = pagePreview.pageNumber;
  const total = pagePreview.pageCount;
  const href = safeUrl(documentFileUrl(pagePreview.documentId, page));
  const canPrev = Number.isInteger(page) && page > 1;
  const canNext = Number.isInteger(page) && (!total || page < total);
  const evidenceLabel = pagePreview.evidenceIndex ? ` · 证据 [${pagePreview.evidenceIndex}]` : "";
  dialog.innerHTML = `<div class="dialog-inner"><header class="dialog-top"><h2 id="dialog-title">原文页预览 · 第 ${num(page)} 页${esc(evidenceLabel)}</h2>${btn("", "kn-close-page", "close", "square", 'aria-label="关闭"')}</header>
    <div class="dialog-body">${pagePreviewBody()}<p class="notice error" id="dialog-error" hidden></p></div>
    <footer class="dialog-bottom"><div class="actions kn-page-actions">
      ${btn("上一页", "kn-page-prev", "", "", pagePreview.loading || !canPrev ? "disabled" : "")}
      ${btn("下一页", "kn-page-next", "", "", pagePreview.loading || !canNext ? "disabled" : "")}
      ${href ? `<a class="btn soft" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${icon("book", 17)}在新标签打开真实 PDF 第 ${num(page)} 页（#page=${num(page)}）</a>` : ""}
      ${btn("关闭", "kn-close-page")}
    </div></footer></div>`;
  if (!wasOpen) { dialog.showModal(); dialog.scrollTop = 0; }
  else dialog.scrollTop = scrollTop;
  if (focusKey) dialog.querySelector(`[data-focus="${focusKey}"]`)?.focus({ preventScroll: true });
  /* 引句高亮滚动到视口中央：只在页文本真正返回后执行，避免加载中闪烁。 */
  if (pagePreview.page && !pagePreview.loading) {
    const mark = dialog.querySelector(".kn-page-text mark");
    if (mark) mark.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

/* ---------- 筛选台账：关联 PDF 轻量弹窗 ---------- */

function docsLinkedToRow(screeningRowId) {
  return knowledge.documents.filter(document => (Array.isArray(document.links) ? document.links : []).some(link => link?.screeningRowId === screeningRowId));
}

function openLinkDialog(screeningRowId) {
  const row = (state.project.screening || []).find(item => item.id === screeningRowId);
  if (!row) return;
  modalSubmit = null;
  knowledge.linkRowId = row.id;
  knowledge.linkReportIdForRow = row.reportId || "";
  knowledge.linkDocs = docsLinkedToRow(row.id);
  knowledge.linkUploadError = null;
  knowledge.linkUploadResult = null;
  knowledge.linkDocsError = null;
  knowledge.linkDocsLoading = knowledge.docsLoaded ? false : true;
  showLinkDialog();
  if (!knowledge.docsLoaded) loadDocuments();
}

function linkDialogBody() {
  const row = (state.project.screening || []).find(item => item.id === knowledge.linkRowId);
  if (!row) return '<p class="notice error">该筛选记录已不存在，请刷新后重试。</p>';
  const linked = knowledge.linkDocs;
  const unlinked = knowledge.documents.filter(document => !linked.some(entry => entry.documentId === document.documentId));
  const result = knowledge.linkUploadResult;
  return `<dl class="ai-meta"><dt>报告 ID</dt><dd>${esc(row.reportId || "—")}</dd><dt>报告标题</dt><dd>${esc(row.title || "（无题名）")}</dd></dl>
    <p class="ai-note">上传或关联 PDF 不会修改本条记录的人工纳排决定与已复核字段。</p>
    <label class="field"><span>选择 PDF 文件</span><input type="file" id="kn-link-file" data-focus="kn-link-file" accept=".pdf,application/pdf"></label>
    ${knowledge.linkUploadError ? `<p class="notice error">${esc(knowledge.linkUploadError)}</p>` : ""}
    ${result ? `<p class="notice good">已上传：${esc(result.filename || "document.pdf")} · ${num(result.pageCount)} 页 · 切片 ${num(result.chunkCount)}${result.deduplicated ? " · 命中同内容去重" : ""}</p>${uploadNotice(result).map(text => `<p class="notice">${esc(text)}</p>`).join("")}` : ""}
    <div class="actions kn-link-actions">
      <button type="button" class="btn primary" data-action="kn-link-upload" ${knowledge.linkUploadBusy ? "disabled" : ""}>${icon("upload", 17)}${knowledge.linkUploadBusy ? "正在上传…" : "上传并关联"}</button>
      ${btn("打开知识库问答", "kn-goto-knowledge", "book", "soft")}
    </div>
    <h3 class="ai-subhead">已关联 PDF（${linked.length}）</h3>
    ${knowledge.linkDocsLoading ? '<p class="ai-muted">正在读取项目文档…</p>' : ""}
    ${knowledge.linkDocsError ? `<p class="notice error">读取文档失败：${esc(knowledge.linkDocsError)}</p>` : ""}
    ${linked.length ? `<div class="kn-doc-list">${linked.map(document => `<div class="kn-doc kn-doc-compact">
        <span class="kn-doc-name">${esc(document.filename || "未命名 PDF")}</span>
        <span class="ai-badges">${docStatusTag(document)}${document.ocrRequired ? tag("需 OCR", "warn") : ""}</span>
        <span class="kn-doc-meta">${num(document.pageCount)} 页 · 切片 ${num(document.chunkCount)}</span>
        <button type="button" class="btn minimal" data-action="kn-link-unlink" data-doc="${esc(document.documentId)}" data-row="${esc(row.id)}" data-report="${esc(row.reportId || "")}" ${knowledge.linkBusy ? "disabled" : ""}>解除关联</button>
      </div>`).join("")}</div>` : '<p class="ai-muted">该报告还没有关联 PDF。</p>'}
    ${unlinked.length ? `<h3 class="ai-subhead">项目内已有 PDF（可直接关联）</h3><div class="kn-doc-list">${unlinked.map(document => `<div class="kn-doc kn-doc-compact">
        <span class="kn-doc-name">${esc(document.filename || "未命名 PDF")}</span>
        <span class="kn-doc-meta">${num(document.pageCount)} 页 · 切片 ${num(document.chunkCount)}</span>
        <button type="button" class="btn soft" data-action="kn-link-attach" data-doc="${esc(document.documentId)}" data-row="${esc(row.id)}" data-report="${esc(row.reportId || "")}" ${knowledge.linkBusy ? "disabled" : ""}>关联到此报告</button>
      </div>`).join("")}</div>` : ""}`;
}

function showLinkDialog() {
  if (!knowledge.linkRowId) return;
  const wasOpen = dialog.open;
  const active = document.activeElement;
  const focusKey = wasOpen && active && dialog.contains(active) ? active.dataset.focus : null;
  const scrollTop = dialog.scrollTop;
  const pickedFile = dialog.querySelector("#kn-link-file")?.files?.[0] || null;
  dialog.innerHTML = `<div class="dialog-inner"><header class="dialog-top"><h2 id="dialog-title">关联 PDF 全文</h2>${btn("", "kn-close-link", "close", "square", 'aria-label="关闭"')}</header>
    <div class="dialog-body">${linkDialogBody()}<p class="notice error" id="dialog-error" hidden></p></div>
    <footer class="dialog-bottom"><div class="actions">${btn("关闭", "kn-close-link")}</div></footer></div>`;
  if (pickedFile) restoreFileInput("kn-link-file", pickedFile);
  if (!wasOpen) { dialog.showModal(); dialog.scrollTop = 0; }
  else dialog.scrollTop = scrollTop;
  if (focusKey) dialog.querySelector(`[data-focus="${focusKey}"]`)?.focus({ preventScroll: true });
}

function closeLinkDialog() {
  knowledge.linkRowId = null;
  knowledge.linkUploadBusy = false;
  knowledge.linkUploadError = null;
  knowledge.linkUploadResult = null;
  knowledge.linkBusy = null;
  knowledge.linkError = null;
  /* 只有当前确实是关联弹窗时才关闭，避免误关正在显示的其他对话框。 */
  if (dialog.open && dialog.querySelector('[data-action="kn-close-link"]')) dialog.close();
}

async function submitLinkUpload(file) {
  if (knowledge.linkUploadBusy) return;
  const projectId = state.project?.id;
  const rowId = knowledge.linkRowId;
  const row = (state.project.screening || []).find(item => item.id === rowId);
  if (!projectId || !row) return;
  const seq = ++knowledge.uploadSeq;
  knowledge.linkUploadBusy = true;
  knowledge.linkUploadError = null;
  knowledge.linkUploadResult = null;
  showLinkDialog();
  let result;
  try {
    result = await uploadPdf(file, { screeningRowId: row.id, reportId: row.reportId || "" });
  } catch (error) {
    if (seq !== knowledge.uploadSeq || state.project?.id !== projectId || knowledge.linkRowId !== rowId) return;
    knowledge.linkUploadBusy = false;
    knowledge.linkUploadError = error.code ? `${error.code} · ${error.message}` : error.message;
    showLinkDialog();
    return;
  }
  if (seq !== knowledge.uploadSeq || state.project?.id !== projectId || knowledge.linkRowId !== rowId) return;
  knowledge.linkUploadBusy = false;
  knowledge.linkUploadResult = result;
  /* 上传成功后清空文件选择，避免下一次渲染把旧文件再塞回输入框。 */
  const input = document.getElementById("kn-link-file");
  if (input) input.value = "";
  notify(result.deduplicated ? "已命中同内容 PDF，已去重并关联到该报告。" : "PDF 已上传并关联到该报告。");
  await Promise.all([loadDocuments(), loadKnowledgeStatus()]);
  if (knowledge.linkRowId === rowId) showLinkDialog();
}

function openLinkPicker() {
  const rows = (state.project.screening || []).filter(row => row && row.id);
  if (!rows.length) {
    notify("筛选台账还没有记录，请先导入或添加文献。", true);
    return;
  }
  showDialog("选择要关联 PDF 的报告", `<p>选择筛选台账中的一条报告，再上传或关联它的全文 PDF。</p>
    <label class="field wide"><span>报告</span><select name="screeningRowId">${rows.map(row => `<option value="${esc(row.id)}">${esc(`${row.reportId || "（无报告 ID）"} · ${row.title || "（无题名）"}`)}</option>`).join("")}</select></label>`, {
    submitLabel: "下一步",
    submit: async data => {
      /* 不先 close()：关闭事件是异步派发的，会把随后打开的关联弹窗一并关掉。 */
      modalSubmit = null;
      openLinkDialog(data.screeningRowId);
    },
  });
}

function knPdfButton() {
  const linked = knowledge.docsLoaded ? knowledge.documents.reduce((total, document) => total + (Array.isArray(document.links) ? document.links.length : 0), 0) : null;
  return btn(linked == null ? "关联 PDF 全文" : `关联 PDF 全文（已关联 ${linked}）`, "kn-open-link", "upload", "soft", `id="kn-pdf-button" ${knowledge.docsLoading ? "disabled" : ""}`);
}

/* ---------- 全文证据页面渲染 ---------- */

const docStatusLabels = { uploaded: "已上传", parsed: "已解析", indexed: "已索引", needs_ocr: "需 OCR", encrypted: "已加密", corrupt: "已损坏" };
const docStatusTones = { uploaded: "", parsed: "info", indexed: "good", needs_ocr: "warn", encrypted: "bad", corrupt: "bad" };
const indexJobStatusLabels = { queued: "排队中", running: "运行中", completed: "已完成", partial: "部分成功", failed: "已失败" };
const answerModeLabels = { extractive: "原文摘录", mock: "模拟回答", live: "真实 AI 综合" };
const answerModeTones = { extractive: "good", mock: "warn", live: "info" };
const knowledgeStageLabels = {
  query_understanding: "正在解析问题",
  retrieval: "正在检索论文",
  reranking: "正在重排序证据",
  sufficiency_check: "正在判断证据充分性",
  generation: "正在生成回答",
  citation_verification: "正在验证引用",
  export: "正在生成导出",
};
const knowledgeStageOrder = ["query_understanding", "retrieval", "reranking", "sufficiency_check", "generation", "citation_verification"];
const knowledgeExamples = [
  "哪些论文使用神经网络进行温度补偿？",
  "各论文使用了什么评价指标？",
  "某项研究的实验结果出现在哪一页？",
  "各论文报告的误差指标与单位分别是什么？",
];
const knowledgeHistoryLimit = 8;

function docStatusTag(document) {
  const status = document.status || "";
  return tag(docStatusLabels[status] || status || "未知", docStatusTones[status] || "");
}

/* 后端在不同版本分别返回 indexedAt / lastIndexedAt / updatedAt：全部兼容，绝不显示空值。 */
function knIndexedAt(status) {
  if (!status || typeof status !== "object") return "";
  const raw = status.indexedAt || status.lastIndexedAt || status.updatedAt || status.indexed_at || status.updated_at || "";
  return formattedDate(raw) || "";
}

function knMs(value) {
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? Math.round(number) : null;
}

function knScore(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toFixed(3) : "—";
}

function knSourceLabel(answer) {
  if (!answer) return "未知";
  if (answer.insufficientEvidence === true) return "证据不足";
  const mode = answer.answerModeActual;
  if (mode === "live") return "真实 AI 综合回答";
  if (mode === "mock") return "模拟回答";
  if (mode === "extractive") return "原文摘录";
  return mode ? `回答模式：${mode}` : "未知";
}

function knJobStrip() {
  if (knowledge.jobError) return `<p class="notice error">读取索引任务失败：${esc(knowledge.jobError)}</p>`;
  const job = knowledge.lastJob;
  if (!job) return '<p class="kn-job-empty">当前项目还没有索引任务。</p>';
  const total = num(job.totalDocs);
  const processed = num(job.processedDocs);
  const percent = total ? Math.min(100, Math.round((processed / total) * 100)) : 0;
  return `<div class="kn-job">
    <div class="ai-badges">${tag(indexJobStatusLabels[job.status] || job.status || "未知", toneOfStatus(job.status))}${job.mode ? tag(job.mode === "n8n" ? "执行方式：n8n" : "执行方式：本地") : ""}${job.action ? tag(job.action === "rebuild" ? "重建" : "增量") : ""}${job.executionPath ? tag(`路径：${job.executionPath}`) : ""}</div>
    ${total ? `<div class="ai-progress" role="progressbar" aria-label="索引进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><span style="width:${percent}%"></span></div>` : ""}
    <p class="kn-doc-meta">${total ? `已处理 ${processed} / ${total}（${percent}%） · ` : ""}失败 ${num(job.failedDocs)} · 跳过 ${num(job.skippedDocs)} · 更新于 ${esc(formattedDate(job.updatedAt) || "—")}</p>
    ${job.errorMessage ? `<p class="notice error">${esc(job.errorCode ? `${job.errorCode} · ` : "")}${esc(job.errorMessage)}</p>` : ""}
  </div>`;
}

function knStatusCard() {
  const status = knowledge.status;
  const busy = Boolean(knowledge.indexBusy);
  const indexedAt = knIndexedAt(status);
  const counts = [["文档", status?.docCount], ["已索引", status?.indexedDocCount], ["切片", status?.chunkCount], ["向量", status?.vectorCount], ["需 OCR", status?.needsOcrCount]];
  return `<section class="kn-card">
    <header class="kn-card-head"><h2>项目与知识库</h2>${tag(`索引版本 ${status?.indexVersion == null ? "—" : num(status.indexVersion)}`, "info")}</header>
    <dl class="ai-meta kn-meta">
      <dt>项目</dt><dd>${esc(state.project?.title || "—")}</dd>
      <dt>项目 ID</dt><dd class="kn-mono">${esc(state.project?.id || "—")}</dd>
      <dt>检索模式</dt><dd>${status ? (status.mode === "vector" ? tag("真实向量 vector", "good") : tag("关键词 keyword", "warn")) : "—"}${status?.fallbackReason ? ` · 降级：${esc(status.fallbackReason)}` : ""}</dd>
      <dt>Embedding</dt><dd>${esc(status?.embeddingModel || "—")}${status?.embeddingDim != null ? ` · ${num(status.embeddingDim)} 维` : ""}</dd>
      <dt>索引时间</dt><dd>${indexedAt ? esc(indexedAt) : knowledge.statusLoading ? "正在读取…" : "尚未建立索引"}</dd>
    </dl>
    <div class="kn-counts">${counts.map(([label, value]) => `<div class="kn-count"><strong>${value == null ? "—" : num(value)}</strong><span>${esc(label)}</span></div>`).join("")}</div>
    <div class="actions kn-index-actions">
      <button type="button" class="btn primary" data-action="kn-index" data-index-action="incremental" data-index-mode="local" ${busy ? "disabled" : ""}>${icon("plus", 17)}增量建索引</button>
      ${btn("重建索引", "kn-index", "", "", `${busy ? "disabled" : ""} data-index-action="rebuild" data-index-mode="local"`)}
      ${btn("n8n 建索引", "kn-index", "flow", "", `${busy ? "disabled" : ""} data-index-action="incremental" data-index-mode="n8n"`)}
      ${btn("刷新", "kn-refresh-status", "", "", knowledge.statusLoading || busy ? "disabled" : "")}
    </div>
    ${knowledge.statusError ? `<p class="notice error">读取知识库状态失败：${esc(knowledge.statusError)}</p>` : ""}
    ${knowledge.indexError ? `<p class="notice error">${esc(knowledge.indexError)}</p>` : ""}
    ${knowledge.indexNotice ? `<p class="notice good">${esc(knowledge.indexNotice)}</p>` : ""}
    <h3 class="ai-subhead">最近索引任务</h3>
    ${knJobStrip()}
  </section>`;
}

function knUploadCard() {
  const reports = (state.project.screening || []).filter(row => row.reportId);
  const result = knowledge.uploadResult;
  return `<section class="kn-card">
    <header class="kn-card-head"><h2>上传 PDF 全文</h2>${tag(`文档 ${knowledge.documents.length} 篇`)}</header>
    <p class="ai-note">PDF 仅保存在本机受控目录并按项目隔离；同项目同内容自动去重，可关联多篇报告。Zotero 离线时这里照常可用。</p>
    <label class="field"><span>PDF 文件</span><input type="file" id="kn-file" data-focus="kn-file" accept=".pdf,application/pdf"></label>
    <label class="field"><span>关联筛选台账报告（可选）</span><select id="kn-report" data-focus="kn-report"><option value="">不关联</option>${reports.map(row => `<option value="${esc(row.reportId)}" ${row.reportId === knowledge.linkReportId ? "selected" : ""}>${esc(`${row.reportId} · ${row.title || "（无题名）"}`)}</option>`).join("")}</select><small>上传成功后会自动回到「不关联」，避免下一份 PDF 误绑到上一条报告。</small></label>
    <div class="actions kn-upload-actions">
      <button type="button" class="btn primary" data-action="kn-upload" ${knowledge.uploadBusy ? "disabled" : ""}>${icon("upload", 17)}${knowledge.uploadBusy ? "正在上传…" : "上传"}</button>
      ${btn("刷新", "kn-refresh-docs", "", "", knowledge.docsLoading ? "disabled" : "")}
    </div>
    ${knowledge.uploadError ? `<p class="notice error">${esc(knowledge.uploadError)}</p>` : ""}
    ${result ? `<p class="notice good">已上传：${esc(result.filename || "document.pdf")} · ${num(result.pageCount)} 页 · 切片 ${num(result.chunkCount)}${result.deduplicated ? " · 命中同内容去重" : ""}</p>${uploadNotice(result).map(text => `<p class="notice">${esc(text)}</p>`).join("")}` : ""}
    ${knAutoIndexCard()}
  </section>`;
}

/* 「获取后自动建索引」：明确说明是项目级增量，绝不每篇触发全库重建。 */
function knAutoIndexCard() {
  return `<div class="kn-autoindex">
    <label class="ss-check"><input type="checkbox" id="p4-auto-index" data-focus="p4-auto-index" ${p4.autoIndex ? "checked" : ""} ${p4.autoIndexBusy ? "disabled" : ""}><span>获取后自动建索引${p4.autoIndexBusy ? "（保存中…）" : ""}</span></label>
    <p class="ai-note">开启后，批量任务结束时只对新增或变化且可解析的文档执行<strong>项目级增量索引</strong>；不会每篇触发一次全库重建，也不会影响其他项目。</p>
    ${p4.autoIndexError ? `<p class="notice error">${esc(p4.autoIndexError)}</p>` : ""}
    ${p4.autoIndexNotice ? `<p class="notice">${esc(p4.autoIndexNotice)}</p>` : ""}
  </div>`;
}

/* ---------- P4：连接 Zotero ---------- */

function p4ZoteroBadges() {
  const service = p4ServiceState();
  const read = p4ReadState();
  const write = p4WriteState();
  return `<div class="p4-zotero-badges">
    <div class="p4-zotero-badge"><span class="ai-label">服务状态</span>${metaTag(zoteroServiceMeta, service)}</div>
    <div class="p4-zotero-badge"><span class="ai-label">读取权限</span>${metaTag(zoteroReadMeta, read)}</div>
    <div class="p4-zotero-badge"><span class="ai-label">写入授权</span>${metaTag(zoteroWriteMeta, write)}</div>
  </div>`;
}

function p4ZoteroItemsBlock() {
  if (!p4.collectionKey) return '<p class="ai-muted">选择一个收藏夹后即可分页预览其顶层文献。</p>';
  if (p4.itemsLoading && !p4.items.length) return '<p class="ai-muted">正在读取收藏夹顶层文献…</p>';
  if (p4.itemsError) return `<p class="notice error">读取收藏夹文献失败：${esc(p4.itemsError)}</p>`;
  if (!p4.itemsLoaded) return '<p class="ai-muted">点击「预览收藏夹文献」读取顶层条目（只读，不下载、不写库、不改台账）。</p>';
  if (!p4.items.length) return '<p class="ai-muted">该收藏夹没有可显示的顶层文献。</p>';
  const start = p4.itemsStart;
  const total = p4.itemsTotal || p4.items.length;
  const canPrev = start > 0;
  const canNext = start + p4.items.length < total;
  return `<div class="p4-item-scroll" data-scroll="p4-items"><table class="p4-item-table"><thead><tr>
      <th scope="col">题名</th><th scope="col">年份</th><th scope="col">DOI</th><th scope="col">本地 PDF</th>
    </tr></thead><tbody>${p4.items.map(item => {
      const pdf = pick(item, "pdfStatus", "localPdf", "hasPdf", "attachmentState");
      const hasPdf = pdf === true || ["available", "local", "linked"].includes(String(pdf ?? "").toLowerCase());
      const missing = pdf === false || ["missing", "none", "not_synced"].includes(String(pdf ?? "").toLowerCase());
      return `<tr>
        <td class="p4-col-title">${esc(textOf(pick(item, "title", "itemTitle", "name") || "（无题名）"))}</td>
        <td class="p4-col-year">${esc(textOf(pick(item, "year", "date", "publicationYear") || "—"))}</td>
        <td class="p4-col-doi">${esc(textOf(pick(item, "doi", "DOI") || "—"))}</td>
        <td class="p4-col-pdf">${hasPdf ? tag("本地已有 PDF", "good") : missing ? tag("本地无 PDF", "warn") : tag("未检测", "muted")}</td>
      </tr>`;
    }).join("")}</tbody></table></div>
    <div class="p4-item-pager">
      <span class="ai-muted">第 ${start + 1}–${start + p4.items.length} 条${total ? ` / 共 ${num(total)} 条` : ""} · 每页 ${P4_ITEM_PAGE} 条</span>
      <div class="actions">
        ${btn("上一页", "p4-items-prev", "", "", p4.itemsLoading || !canPrev ? "disabled" : "")}
        ${btn("下一页", "p4-items-next", "", "", p4.itemsLoading || !canNext ? "disabled" : "")}
      </div>
    </div>`;
}

function knZoteroCard() {
  const bound = p4BoundCollection();
  const boundKey = textOf(pick(bound || {}, "collectionKey", "key") || "");
  const service = p4ServiceState();
  const read = p4ReadState();
  const offline = service === "offline";
  const options = p4.collections.map(collection => {
    const key = p4CollectionKeyOf(collection);
    const count = p4CollectionItems(collection);
    return `<option value="${esc(key)}" ${key === p4.collectionKey ? "selected" : ""}>${esc(p4CollectionLabel(collection))}${count == null ? "" : `（${num(count)} 条）`}</option>`;
  }).join("");
  return `<section class="kn-card p4-zotero">
    <header class="kn-card-head"><h2>连接 Zotero</h2>${tag(boundKey ? `已绑定 ${boundKey}` : "未绑定", boundKey ? "good" : "muted")}</header>
    <p class="ai-note">仅通过本机 Zotero 10 本地 API 读取；预览只读，不下载、不写库、不改台账。Zotero 离线时，下方手工上传与检索照常可用。</p>
    ${p4ServerChanged() ? `<div class="notice error p4-server-changed">${icon("warn", 17)}<span><strong>Zotero 实例已变化：</strong>检测到 Zotero-Server-ID 与上次绑定时不同，旧绑定与旧任务已停用，请重新选择收藏夹并重新绑定。</span></div>` : ""}
    ${p4ZoteroBadges()}
    ${p4.statusError ? `<p class="notice error">读取 Zotero 状态失败：${esc(p4.statusError)}</p>` : ""}
    ${offline ? '<p class="notice">Zotero 当前离线：请启动 Zotero 后点击「刷新状态」。手工上传、检索与问答不受影响。</p>' : ""}
    ${read === "forbidden" ? '<p class="notice error">Zotero 返回 403：请在 Zotero「设置 → 高级 → 允许本地 API 通信」中开启本地通信后重试。</p>' : ""}
    <dl class="ai-meta kn-meta p4-zotero-meta">
      <dt>已绑定收藏夹</dt><dd>${boundKey ? esc(`${textOf(pick(bound || {}, "collectionName", "name") || "（未命名收藏夹）")} · ${boundKey}`) : "尚未绑定"}</dd>
      <dt>Zotero 版本</dt><dd>${esc(textOf(p4ZoteroField("version", "zoteroVersion") || "—"))}</dd>
    </dl>
    <div class="actions p4-zotero-actions">
      ${btn("刷新状态", "p4-refresh-status", "", "", p4.statusLoading ? "disabled" : "")}
      ${btn("读取收藏夹列表", "p4-load-collections", "folder", "", p4.collectionsLoading || offline ? "disabled" : "")}
    </div>
    <label class="field"><span>个人库收藏夹</span><select id="p4-collection" data-focus="p4-collection"><option value="">请选择收藏夹</option>${options}</select>
      <small>${p4.collectionsLoading ? "正在读取收藏夹…" : p4.collectionsError ? `读取失败：${esc(p4.collectionsError)}` : p4.collectionsLoaded && !p4.collections.length ? "没有可用的收藏夹。" : "仅读取你在此选择的收藏夹；不会读取整个个人库。"}</small></label>
    <div class="actions p4-zotero-actions">
      <button type="button" class="btn primary" data-action="p4-bind" ${p4.bindBusy || !p4.collectionKey ? "disabled" : ""}>${icon("check", 17)}${p4.bindBusy ? "处理中…" : "绑定到本项目"}</button>
      ${btn("解绑", "p4-unbind", "", "danger", p4.bindBusy || !boundKey ? "disabled" : "")}
      ${btn("预览收藏夹文献", "p4-load-items", "book", "", p4.itemsLoading || !p4.collectionKey || offline ? "disabled" : "")}
    </div>
    <p class="ai-note">解绑只移除本项目与收藏夹的绑定：Zotero 中的文献与附件不会被删除，本机已入库的 PDF 也保留。</p>
    ${p4.bindError ? `<p class="notice error">${esc(p4.bindError)}</p>` : ""}
    ${p4.bindNotice ? `<p class="notice good">${esc(p4.bindNotice)}</p>` : ""}
    <h3 class="ai-subhead">写入授权（默认不需要）</h3>
    <p class="ai-note">只有开启「写回 Zotero」才需要写入授权。授权密钥仅由后端持有，绝不会在界面显示、写入日志或保存到浏览器。</p>
    <div class="actions p4-zotero-actions">
      ${btn("显式授权写入", "p4-authorize", "shield", "", p4.authBusy || offline ? "disabled" : "")}
      ${btn("撤销授权", "p4-authorize-revoke", "", "danger", p4.authBusy ? "disabled" : "")}
    </div>
    ${p4.authError ? `<p class="notice error">${esc(p4.authError)}</p>` : ""}
    ${p4.authNotice ? `<p class="notice good">${esc(p4.authNotice)}</p>` : ""}
    <h3 class="ai-subhead">收藏夹文献预览</h3>
    ${p4ZoteroItemsBlock()}
    ${knSchedulePanel()}
  </section>`;
}

/* ---------- P4：定时同步（默认关闭的折叠面板） ---------- */

function knSchedulePanel() {
  const draft = p4.scheduleDraft;
  const open = p4.scheduleOpen;
  const options = p4.collections.map(collection => {
    const key = p4CollectionKeyOf(collection);
    return `<option value="${esc(key)}" ${key === draft.collectionKey ? "selected" : ""}>${esc(p4CollectionLabel(collection))}</option>`;
  }).join("");
  return `<div class="p4-schedule">
    <button type="button" class="btn minimal p4-schedule-toggle" data-action="p4-toggle-schedule" aria-expanded="${open ? "true" : "false"}">${icon("chevron", 15)}${open ? "收起定时同步" : "展开定时同步（默认关闭）"}</button>
    ${open ? `<div class="p4-schedule-body">
      <div class="notice p4-schedule-warn">${icon("warn", 17)}<span><strong>本机服务关闭期间不会执行：</strong>定时同步只在工作台服务与 n8n 都在运行时才会触发；关机、休眠或服务停止期间不会补跑，也不会后台下载。</span></div>
      <p class="ai-note">定时同步默认关闭（enabled:false）；仅本地模式 localOnly 开启时强制关闭联网 OA 下载。</p>
      ${draft.scheduleId ? `<p class="notice info">正在编辑已有计划 <code>${esc(draft.scheduleId)}</code>（保存时携带 scheduleId）。</p>` : ""}
      <label class="field"><span>同步收藏夹（collectionKey）</span><select id="p4-schedule-collection" data-focus="p4-schedule-collection"><option value="">请选择收藏夹</option>${options}</select></label>
      <div class="p4-opt-grid">
        <label class="field"><span>同步周期</span><select id="p4-schedule-interval" data-focus="p4-schedule-interval">${P4_INTERVAL_OPTIONS.map(([key, label]) => `<option value="${esc(key)}" ${key === draft.intervalPreset ? "selected" : ""}>${esc(label)}</option>`).join("")}</select></label>
        ${draft.intervalPreset === "custom" ? `<label class="field"><span>自定义分钟（intervalMinutes，≥ 1 整数）</span><input type="number" min="1" max="43200" step="1" id="p4-schedule-minutes" data-focus="p4-schedule-minutes" value="${esc(String(draft.intervalMinutes))}"></label>` : ""}
        <label class="field"><span>执行方式（mode）</span><select id="p4-schedule-mode" data-focus="p4-schedule-mode"><option value="local" ${draft.mode === "local" ? "selected" : ""}>local（本机工作台执行）</option><option value="n8n" ${draft.mode === "n8n" ? "selected" : ""}>n8n（工作流 07 编排）</option></select></label>
      </div>
      <label class="ss-check"><input type="checkbox" id="p4-schedule-check-local" data-focus="p4-schedule-check-local" ${draft.checkLocal ? "checked" : ""}><span>检查本地 Zotero 附件（checkLocal）</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-schedule-local-only" data-focus="p4-schedule-local-only" ${draft.localOnly ? "checked" : ""}><span>仅本地获取，绝不联网下载（localOnly）</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-schedule-oa" data-focus="p4-schedule-oa" ${!draft.localOnly && draft.allowOaDownload ? "checked" : ""} ${draft.localOnly ? "disabled" : ""}><span>允许开放获取下载（allowOaDownload）</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-schedule-auto-index" data-focus="p4-schedule-auto-index" ${draft.autoIndex ? "checked" : ""}><span>获取后自动建索引（autoIndex）</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-schedule-writeback" data-focus="p4-schedule-writeback" ${draft.allowWriteback ? "checked" : ""}><span>写回 Zotero（allowWriteback，需显式开启并已授权）</span></label>
      <label class="ss-check"><input type="checkbox" id="p4-schedule-enabled" data-focus="p4-schedule-enabled" ${draft.enabled ? "checked" : ""}><span>启用该定时同步（enabled，默认关闭）</span></label>
      <div class="actions p4-schedule-actions">
        ${btn("刷新已保存的同步", "p4-load-schedules", "", "", p4.schedulesLoading ? "disabled" : "")}
        ${btn("新建计划（默认停用）", "p4-new-schedule")}
        <button type="button" class="btn primary" data-action="p4-save-schedule" ${p4.scheduleBusy ? "disabled" : ""}>${icon("check", 17)}${p4.scheduleBusy ? "保存中…" : draft.scheduleId ? "保存修改" : "保存定时同步"}</button>
      </div>
      ${p4.scheduleError ? `<p class="notice error">${esc(p4.scheduleError)}</p>` : ""}
      ${p4.scheduleNotice ? `<p class="notice good">${esc(p4.scheduleNotice)}</p>` : ""}
      ${p4.schedulesError ? `<p class="notice error">读取定时同步失败：${esc(p4.schedulesError)}</p>` : ""}
      ${p4.schedulesLoading && !p4.schedules.length ? '<p class="ai-muted">正在读取已保存的定时同步…</p>' : ""}
      ${p4.schedules.length ? `<div class="p4-schedule-list">${p4.schedules.map(schedule => {
        const sid = textOf(schedule.scheduleId || "");
        return `<div class="p4-schedule-item" data-schedule-id="${esc(sid)}">
          <span class="ai-badges">${tag(schedule.enabled ? "已启用" : "已停用", schedule.enabled ? "good" : "muted")}${tag(`intervalMinutes ${esc(String(schedule.intervalMinutes ?? "—"))}`)}${tag(`mode ${esc(schedule.mode || "local")}`)}${schedule.localOnly ? tag("仅本地 localOnly") : schedule.allowOaDownload ? tag("允许 OA 下载", "info") : ""}${schedule.allowWriteback ? tag("写回 Zotero", "warn") : ""}${schedule.autoIndex ? tag("自动索引") : ""}</span>
          <span class="kn-doc-meta">收藏夹 ${esc(textOf(pick(schedule, "collectionKey", "collectionName") || "—"))}${sid ? ` · ${esc(sid)}` : ""}</span>
          <span class="kn-doc-meta">lastRunAt：${schedule.lastRunAt ? esc(formattedDate(schedule.lastRunAt) || String(schedule.lastRunAt)) : "—"} · nextRunAt：${schedule.nextRunAt ? esc(formattedDate(schedule.nextRunAt) || String(schedule.nextRunAt)) : "—"} · lastStatus：${esc(textOf(schedule.lastStatus) || "—")}</span>
          ${schedule.lastError ? `<p class="notice error">lastError：${esc(textOf(schedule.lastError))}</p>` : ""}
          <div class="actions">
            ${btn("编辑", "p4-edit-schedule", "", "minimal", `data-id="${esc(sid)}"`)}
            ${btn(schedule.enabled ? "停用" : "启用", "p4-set-schedule-enabled", "", schedule.enabled ? "" : "soft", `data-id="${esc(sid)}" data-enabled="${schedule.enabled ? "false" : "true"}" ${p4.scheduleBusy ? "disabled" : ""}`)}
          </div>
        </div>`;
      }).join("")}</div>` : (p4.schedulesLoaded ? '<p class="ai-muted">当前项目还没有保存的定时同步。</p>' : "")}
    </div>` : ""}
  </div>`;
}

function knDocumentReports(document) {
  const links = Array.isArray(document.links) ? document.links : [];
  return [...new Set(links.map(link => link?.reportId || link?.screeningRowId).filter(Boolean))].sort();
}

function knDocumentYear(document, reportsById) {
  const direct = parseYear(document.year ?? document.publicationYear ?? document.pubYear);
  if (direct) return direct;
  for (const reportId of knDocumentReports(document)) {
    const year = parseYear(reportsById.get(reportId)?.year);
    if (year) return year;
  }
  return null;
}

function knFilteredDocuments() {
  const reportsById = new Map((state.project.screening || []).filter(row => row.reportId).map(row => [row.reportId, row]));
  const from = parseYear(knowledge.yearFrom);
  const to = parseYear(knowledge.yearTo);
  return knowledge.documents.filter(document => {
    if (knowledge.sourceFilter && !knDocumentReports(document).includes(knowledge.sourceFilter)) return false;
    const year = knDocumentYear(document, reportsById);
    if (from && (year == null || year < from)) return false;
    if (to && (year == null || year > to)) return false;
    return true;
  });
}

function knDocumentCard(document) {
  const links = Array.isArray(document.links) ? document.links : [];
  const blankPages = Array.isArray(document.blankPages) ? document.blankPages.length : 0;
  const fileHref = safeUrl(documentFileUrl(document.documentId));
  const selected = knowledge.selectedDocIds.has(document.documentId);
  const searchable = document.status === "indexed" || document.vectorized || !document.status;
  const needsOcr = document.ocrRequired || document.status === "needs_ocr";
  const source = textOf(pick(document, "source", "origin", "acquisitionSource") || "");
  const sourceKey = fulltextSourceMeta[source] ? source : "";
  const reports = knDocumentReports(document);
  const indexed = document.vectorized === true || document.status === "indexed";
  const indexState = textOf(pick(document, "indexStatus", "indexState") || "");
  const indexFailed = ["failed", "error"].includes(indexState) || document.status === "corrupt" || document.status === "encrypted";
  const zoteroHref = p4ZoteroUrl(pick(document, "zoteroSelectUrl", "zoteroUrl", "zoteroLink") || "");
  return `<article class="kn-doc${selected ? " selected" : ""}">
    <header class="kn-doc-head">
      <label class="kn-doc-pick">
        <input type="checkbox" data-kn-doc="${esc(document.documentId)}" data-focus="kn-doc-${esc(document.documentId)}" ${selected ? "checked" : ""} ${searchable ? "" : "disabled"} aria-label="让《${esc(document.filename || "未命名 PDF")}》参与问答">
        <span class="kn-doc-name">${esc(document.filename || "未命名 PDF")}</span>
      </label>
    </header>
    <div class="ai-badges">${sourceKey ? metaTag(fulltextSourceMeta, sourceKey) : source ? tag(source) : tag("来源未标注", "muted")}${docStatusTag(document)}${needsOcr ? tag("需 OCR", "warn") : ""}${indexed ? tag("已索引", "good") : tag("未索引", "muted")}${blankPages ? tag(`空白页 ${blankPages}`, "warn") : ""}${searchable ? "" : tag("不可检索", "warn")}</div>
    <p class="kn-doc-meta">${num(document.pageCount)} 页 · 切片 ${num(document.chunkCount)}${document.byteSize != null ? ` · ${(num(document.byteSize) / 1048576).toFixed(2)} MB` : ""}${reports.length ? ` · 报告 ${esc(reports.join("、"))}` : ""}</p>
    ${needsOcr ? '<p class="notice">该 PDF 几乎没有可提取文本（疑似扫描件），需先做 OCR 才能检索全文。</p>' : ""}
    ${document.errorMessage ? `<p class="notice error">${esc(document.errorCode ? `${document.errorCode} · ` : "")}${esc(document.errorMessage)}</p>` : ""}
    <div class="kn-links">${links.length ? links.map(link => `<span class="tag info">${esc(link.reportId || link.screeningRowId || "未知报告")}<button type="button" class="kn-unlink" data-action="kn-unlink" data-doc="${esc(document.documentId)}" data-row="${esc(link.screeningRowId || "")}" data-report="${esc(link.reportId || "")}" aria-label="解除与 ${esc(link.reportId || link.screeningRowId || "该报告")} 的关联" ${knowledge.linkBusy ? "disabled" : ""}>×</button></span>`).join("") : '<span class="ai-muted">尚未关联任何报告</span>'}</div>
    <div class="actions kn-doc-actions">
      ${btn("查看第 1 页", "kn-open-page", "book", "", `data-doc="${esc(document.documentId)}" data-page="1" data-filename="${esc(document.filename || "")}"`)}
      ${fileHref ? `<a class="btn" href="${esc(fileHref)}" target="_blank" rel="noopener noreferrer">${icon("export", 17)}打开本地全文</a>` : ""}
      ${zoteroHref ? `<a class="btn" href="${esc(zoteroHref)}">${icon("folder", 17)}跳转 Zotero</a>` : ""}
      ${btn("重新匹配", "p4-rematch-doc", "", "", `data-doc="${esc(document.documentId)}"`)}
      ${btn("失败重试", "p4-retry-doc", "clock", "", `data-doc="${esc(document.documentId)}" ${indexFailed || document.errorMessage ? "" : "disabled"}`)}
      ${btn("删除", "kn-delete-doc", "", "danger", `data-doc="${esc(document.documentId)}"`)}
    </div>
  </article>`;
}

function knDocsCard() {
  const documents = knFilteredDocuments();
  const sources = [...new Set(knowledge.documents.flatMap(knDocumentReports))].sort();
  const selectedCount = knowledge.selectedDocIds.size;
  return `<section class="kn-card">
    <header class="kn-card-head"><h2>文献与检索范围</h2>${tag(`显示 ${documents.length} / ${knowledge.documents.length} 篇`)}</header>
    <p class="ai-note">勾选参与问答的论文；不勾选则默认检索全部已索引文档。</p>
    <div class="kn-filter-row">
      <label class="field"><span>按来源标签</span><select id="kn-source-filter" data-focus="kn-source-filter"><option value="">全部来源</option>${sources.map(source => `<option value="${esc(source)}" ${source === knowledge.sourceFilter ? "selected" : ""}>${esc(source)}</option>`).join("")}</select></label>
      <label class="field"><span>年份起</span><input type="number" id="kn-year-from" data-focus="kn-year-from" inputmode="numeric" placeholder="如 2018" value="${esc(knowledge.yearFrom)}"></label>
      <label class="field"><span>年份止</span><input type="number" id="kn-year-to" data-focus="kn-year-to" inputmode="numeric" placeholder="如 2025" value="${esc(knowledge.yearTo)}"></label>
    </div>
    <div class="actions kn-scope-actions">
      ${btn("全选", "kn-select-all-docs", "", "", documents.length ? "" : "disabled")}
      ${btn("清空选择", "kn-select-no-docs", "", "", selectedCount ? "" : "disabled")}
      <span class="ai-muted">已选 ${selectedCount} 篇${selectedCount ? "" : "（默认全部）"}</span>
    </div>
    ${knowledge.docsError ? `<p class="notice error">读取文档列表失败：${esc(knowledge.docsError)}</p>` : ""}
    ${knowledge.linkError ? `<p class="notice error">${esc(knowledge.linkError)}</p>` : ""}
    ${knowledge.docsLoading && !knowledge.documents.length ? '<p class="ai-muted">正在读取文档列表…</p>' : ""}
    ${documents.length ? `<div class="kn-doc-list">${documents.map(knDocumentCard).join("")}</div>` : (knowledge.docsLoading ? "" : `<p class="ai-muted">${knowledge.documents.length ? "没有符合筛选条件的文献。" : "当前项目还没有 PDF，请先在上方上传。"}</p>`)}
  </section>`;
}

function knLeftColumn() {
  return `<aside class="kn-col kn-col-left">${knStatusCard()}${knZoteroCard()}${knUploadCard()}${knDocsCard()}</aside>`;
}

function knOptionsSummary() {
  return `检索 ${knowledge.searchMode} · 重排序 ${knowledge.rerankerMode} · Top-K ${knowledge.topK} · 风格 ${knowledge.responseStyle} · 术语扩展${knowledge.useExpansion ? "开" : "关"}`;
}

function knAdvancedOptions() {
  const open = knowledge.optionsOpen;
  return `<div class="kn-options">
    <div class="kn-options-bar">
      <button type="button" class="btn minimal kn-options-toggle" data-action="kn-toggle-options" aria-expanded="${open ? "true" : "false"}">${icon("chevron", 15)}${open ? "收起检索高级选项" : "展开检索高级选项"}</button>
      <span class="kn-options-summary">${esc(knOptionsSummary())}</span>
    </div>
    ${open ? `<div class="kn-options-grid">
      <label class="field"><span>检索模式</span><select id="kn-search-mode" data-focus="kn-search-mode">
        <option value="hybrid" ${knowledge.searchMode === "hybrid" ? "selected" : ""}>hybrid（向量 + 关键词）</option>
        <option value="vector" ${knowledge.searchMode === "vector" ? "selected" : ""}>vector（仅向量）</option>
        <option value="keyword" ${knowledge.searchMode === "keyword" ? "selected" : ""}>keyword（仅关键词）</option>
      </select></label>
      <label class="field"><span>重排序</span><select id="kn-reranker-mode" data-focus="kn-reranker-mode">
        <option value="heuristic" ${knowledge.rerankerMode === "heuristic" ? "selected" : ""}>heuristic（轻量融合，默认）</option>
        <option value="cross_encoder" ${knowledge.rerankerMode === "cross_encoder" ? "selected" : ""}>cross_encoder（本地精排）</option>
        <option value="none" ${knowledge.rerankerMode === "none" ? "selected" : ""}>none（关闭重排序）</option>
      </select></label>
      <label class="field"><span>Top-K（1-20）</span><input type="number" id="kn-topk" data-focus="kn-topk" min="1" max="20" step="1" value="${esc(knowledge.topK)}"></label>
      <label class="field"><span>回答风格</span><select id="kn-response-style" data-focus="kn-response-style">
        <option value="quick" ${knowledge.responseStyle === "quick" ? "selected" : ""}>quick（快速问答）</option>
        <option value="evidence" ${knowledge.responseStyle === "evidence" ? "selected" : ""}>evidence（原文证据，默认）</option>
        <option value="synthesis" ${knowledge.responseStyle === "synthesis" ? "selected" : ""}>synthesis（多论文综合）</option>
      </select></label>
      <label class="field"><span>回答模式</span><select id="kn-answer-mode" data-focus="kn-answer-mode">
        <option value="extractive" ${knowledge.answerMode === "extractive" ? "selected" : ""}>extractive 原文摘录（默认，本地 0 费用）</option>
        <option value="mock" ${knowledge.answerMode === "mock" ? "selected" : ""}>mock 离线模拟（明确标注模拟）</option>
        <option value="live" ${knowledge.answerMode === "live" ? "selected" : ""}>live 真实 AI 综合（需先预览并确认）</option>
      </select></label>
      <label class="ss-check kn-option-check"><input type="checkbox" id="kn-expansion" data-focus="kn-expansion" ${knowledge.useExpansion ? "checked" : ""}><span>术语扩展（默认开）</span></label>
    </div>` : ""}
  </div>`;
}

function knLiveNotice(preview, previewChunks) {
  return `<div class="notice kn-live-notice">
    <p><strong>真实 AI 综合模式：</strong>只会把后端召回的 Top-K 原文片段发送给你已配置的模型服务，可能产生 API 调用与费用；绝不发送整篇 PDF，也绝不在前端显示 API Key。</p>
    <div class="actions">
      ${btn("预览将发送的原文片段", "kn-preview-live", "", "soft", knowledge.previewBusy ? "disabled" : "")}
      ${knowledge.confirmedLive && preview ? "" : '<span class="ai-muted">预览完成并勾选下方确认框后才能提问。</span>'}
    </div>
    ${knowledge.previewError ? `<p class="notice error">${esc(knowledge.previewError)}</p>` : ""}
    ${preview ? `<p class="ai-note">将发送 ${previewChunks.length} 个片段 · 实际检索模式 ${esc(preview.searchModeActual || "—")}${preview.fallbackReason ? ` · 降级：${esc(preview.fallbackReason)}` : ""}</p>
      <div class="kn-preview-list">${previewChunks.map(chunk => `<div class="kn-preview-chunk">
        <span class="ai-badges">${tag(chunk.reportId || "无报告 ID", "info")}${tag(`第 ${chunk.pageNumber == null ? "—" : num(chunk.pageNumber)} 页`)}${chunk.score != null ? tag(`得分 ${knScore(chunk.score)}`) : ""}</span>
        <p class="kn-doc-meta">${esc(chunk.filename || chunk.title || "—")}</p>
        <blockquote class="kn-quote">${esc(chunk.text ?? chunk.textContent ?? chunk.quote ?? "")}</blockquote>
      </div>`).join("")}</div>` : ""}
    <label class="ai-confirm-check"><input type="checkbox" id="kn-confirm-live" data-focus="kn-confirm-live" ${knowledge.confirmedLive ? "checked" : ""} ${preview ? "" : "disabled"}><span>我已核对上方将发送的原文片段，确认调用真实大模型（可能产生费用）</span></label>
  </div>`;
}

/* 请求进行中：只展示当前真实 HTTP 阶段，绝不用 setTimeout 伪造 AI 思考进度。 */
function knLiveStages() {
  if (!knowledge.askBusy) return "";
  return `<div class="kn-stages kn-stages-live" role="status" aria-live="polite">
    <div class="kn-stage running"><span class="kn-stage-dot"></span><span class="kn-stage-label">正在向后端发起检索与核验…</span></div>
    <p class="ai-muted">解析问题、检索论文、重排序证据、生成回答与验证引用均由后端真实执行；完成后在此显示服务端返回的真实阶段与毫秒耗时。</p>
  </div>`;
}

function knStageRows(stages, timingsMs) {
  const timings = timingsMs && typeof timingsMs === "object" ? timingsMs : {};
  const list = Array.isArray(stages) ? stages : [];
  const rows = list.map(entry => {
    if (typeof entry === "string") return { key: entry, label: knowledgeStageLabels[entry] || entry, ms: timings[entry] };
    if (entry && typeof entry === "object") {
      const key = String(entry.name ?? entry.stage ?? entry.key ?? "");
      return { key, label: String(entry.label ?? knowledgeStageLabels[key] ?? key ?? "阶段"), ms: entry.durationMs ?? entry.ms ?? timings[key] };
    }
    return null;
  }).filter(row => row && row.label);
  const known = new Set(rows.map(row => row.key));
  for (const key of knowledgeStageOrder) {
    if (!known.has(key) && knMs(timings[key]) != null) rows.push({ key, label: knowledgeStageLabels[key], ms: timings[key] });
  }
  return rows;
}

/* 完成后：渲染服务端返回的真实 stages 与 timingsMs，不做任何前端估算。 */
function knStagesBlock(answer) {
  const rows = knStageRows(answer?.stages, answer?.timingsMs);
  if (!rows.length) return "";
  const total = knMs(answer?.timingsMs?.total) ?? rows.reduce((sum, row) => sum + (knMs(row.ms) || 0), 0);
  return `<div class="kn-stages">
    <div class="kn-stages-head"><span class="ai-label">真实执行阶段与耗时</span>${total ? tag(`总耗时 ${total} ms`) : ""}</div>
    <ol class="kn-stage-list">${rows.map((row, position) => {
      const ms = knMs(row.ms);
      const percent = total && ms != null ? Math.min(100, Math.round((ms / total) * 100)) : 0;
      return `<li class="kn-stage done"><span class="kn-stage-index">${position + 1}</span><span class="kn-stage-label">${esc(row.label)}</span><span class="kn-stage-bar"><i style="width:${percent}%"></i></span><span class="kn-stage-ms">${ms == null ? "—" : `${ms} ms`}</span></li>`;
    }).join("")}</ol>
    <p class="ai-note">以上阶段与毫秒耗时均由后端在本次请求中真实返回。</p>
  </div>`;
}

function knAnswerCitations(answer) {
  if (!answer || typeof answer !== "object") return [];
  const insufficient = answer.insufficientEvidence === true;
  const list = Array.isArray(answer.citations) ? answer.citations.filter(citation => citation && typeof citation === "object") : [];
  /* 拒答时只展示通过回溯校验的引文，绝不展示未校验或伪造证据。 */
  return list.filter(citation => !insufficient || citation.verified === true);
}

function knEvidenceIndex(citations) {
  return citations.map((citation, position) => ({ position: position + 1, id: String(citation.evidenceId ?? citation.evidence_id ?? ""), citation }));
}

function knEvidencePosition(index, id) {
  const key = String(id ?? "");
  if (!key) return 0;
  const found = index.find(entry => entry.id === key);
  return found ? found.position : 0;
}

/* 正文中的 [1][2] 渲染为可点击按钮，点击后高亮并滚动定位右侧证据卡片。 */
function knAnswerHtml(text, index) {
  const source = String(text ?? "");
  const pattern = /\[(\d{1,3})\]/g;
  let html = "";
  let last = 0;
  let match;
  while ((match = pattern.exec(source))) {
    html += esc(source.slice(last, match.index));
    const position = Number(match[1]);
    html += Number.isInteger(position) && position >= 1 && position <= index.length
      ? `<button type="button" class="kn-ref" data-action="kn-ref" data-evidence="${position}" aria-label="定位证据 ${position}">[${position}]</button>`
      : esc(match[0]);
    last = match.index + match[0].length;
  }
  return html + esc(source.slice(last));
}

function knAnswerBadges(answer, citations) {
  const modeActual = answer.answerModeActual || "";
  const searchActual = answer.searchModeActual || "";
  const rerankActual = answer.rerankerModeActual || "";
  return `<div class="ai-badges kn-answer-badges">
    ${tag(knSourceLabel(answer), answer.insufficientEvidence === true ? "bad" : modeActual === "live" ? "info" : modeActual === "mock" ? "warn" : "good")}
    ${modeActual === "mock" ? tag("模拟内容，非真实模型输出", "warn") : ""}
    ${searchActual ? tag(`检索 ${searchActual}`, searchActual.includes("keyword") && !searchActual.includes("vector") ? "warn" : "good") : ""}
    ${rerankActual ? tag(`重排序 ${rerankActual}`) : ""}
    ${answer.responseStyle ? tag(`风格 ${answer.responseStyle}`) : ""}
    ${answer.cacheHit === true ? tag("缓存命中", "info") : ""}
    ${answer.promptVersion ? tag(`提示词 ${answer.promptVersion}`) : ""}
    ${answer.fallbackReason ? tag(`降级：${answer.fallbackReason}`, "warn") : ""}
    ${answer.rerankFallbackReason ? tag(`重排降级：${answer.rerankFallbackReason}`, "warn") : ""}
    ${answer.embeddingModel ? tag(`Embedding：${answer.embeddingModel}`) : ""}
    ${tag(`已校验引文 ${citations.length} 条${answer.rejectedCitations != null ? ` · 已拒绝 ${num(answer.rejectedCitations)} 条` : ""}`)}
  </div>`;
}

function knClaimVerdict(claim) {
  if (claim.supported === false) return { tone: "warn", label: "待复核" };
  if (claim.numericVerified === false || (Array.isArray(claim.unverifiedValues) && claim.unverifiedValues.length)) return { tone: "warn", label: "数值未核实" };
  if (claim.supported === true) return { tone: "good", label: "已受证据支持" };
  return { tone: "", label: "待复核" };
}

function knClaimsBlock(answer, index) {
  const claims = (Array.isArray(answer.claims) ? answer.claims : []).filter(claim => claim && typeof claim === "object");
  if (!claims.length) return "";
  return `<div class="kn-claims"><span class="ai-label">结论与证据支持</span>
    <ul class="kn-claim-list">${claims.map(claim => {
      const verdict = knClaimVerdict(claim);
      const ids = Array.isArray(claim.evidenceIds) ? claim.evidenceIds : [];
      const unverified = Array.isArray(claim.unverifiedValues) ? claim.unverifiedValues.filter(Boolean) : [];
      return `<li class="kn-claim">
        <span class="kn-claim-text">${knAnswerHtml(claim.text ?? "", index)}</span>
        <span class="ai-badges">${tag(verdict.label, verdict.tone)}${ids.map(id => {
          const position = knEvidencePosition(index, id);
          return position ? `<button type="button" class="kn-ref" data-action="kn-ref" data-evidence="${position}" aria-label="定位证据 ${position}">${esc(id)}</button>` : tag(String(id));
        }).join("")}${unverified.length ? tag(`未核实数值：${unverified.join("、")}`, "warn") : ""}</span>
      </li>`;
    }).join("")}</ul>
  </div>`;
}

function knCompareRows(table) {
  if (!table || typeof table !== "object") return [];
  return (Array.isArray(table.rows) ? table.rows : []).filter(row => row && typeof row === "object");
}

function knCompareHead(table) {
  const columns = Array.isArray(table?.columns) ? table.columns : [];
  const head = columns.map(column => typeof column === "string" ? column : String(column?.key ?? column?.label ?? "")).filter(Boolean);
  if (head.length) return head;
  const first = knCompareRows(table).find(row => !Array.isArray(row));
  return first ? Object.keys(first) : [];
}

function knCompareCell(row, column, position) {
  const value = Array.isArray(row) ? row[position] : row?.[column];
  if (value == null || value === "") return "—";
  if (typeof value === "object") return String(value.text ?? value.value ?? value.label ?? "");
  return String(value);
}

function knComparisonTable(table) {
  const rows = knCompareRows(table);
  const head = knCompareHead(table);
  if (!rows.length || !head.length) return "";
  return `<div class="kn-compare"><span class="ai-label">多论文对比</span>
    <div class="table-scroll"><table class="kn-compare-table">
      <thead><tr>${head.map(column => `<th scope="col">${esc(column)}</th>`).join("")}</tr></thead>
      <tbody>${rows.map(row => `<tr>${head.map((column, position) => `<td>${esc(knCompareCell(row, column, position))}</td>`).join("")}</tr>`).join("")}</tbody>
    </table></div>
  </div>`;
}

function knBulletList(title, items) {
  const list = (Array.isArray(items) ? items : []).map(item => typeof item === "string" ? item : String(item?.text ?? item?.message ?? "")).filter(Boolean);
  if (!list.length) return "";
  return `<div class="kn-notes"><span class="ai-label">${esc(title)}</span><ul class="kn-note-list">${list.map(item => `<li>${esc(item)}</li>`).join("")}</ul></div>`;
}

function knAnswerBlock() {
  const answer = knowledge.answer;
  if (!answer) return "";
  const citations = knAnswerCitations(answer);
  const index = knEvidenceIndex(citations);
  const insufficient = answer.insufficientEvidence === true;
  return `<div class="kn-answer">
    ${knAnswerBadges(answer, citations)}
    ${answer.promptInjectionDetected === true ? `<div class="notice error kn-injection"><strong>检测到疑似提示词注入：</strong>PDF 原文中出现试图改变系统规则或自动写入评审结论的指令文本，已一律视为不可信数据，未执行。</div>` : ""}
    ${insufficient
      ? `<div class="notice kn-insufficient"><strong>证据不足，未作回答。</strong>当前项目已索引原文中找不到可精确回溯的依据，因此不展示任何推测性结论。请补充全文或换一种问法后重试。</div>`
      : `<div class="kn-answer-text">${knAnswerHtml(answer.answer || "（后端未返回回答正文）", index)}</div>`}
    ${knStagesBlock(answer)}
    ${knClaimsBlock(answer, index)}
    ${knComparisonTable(answer.comparisonTable)}
    ${knBulletList("局限性", answer.limitations)}
    ${knBulletList("缺失证据", answer.missingEvidence)}
    ${answer.usage ? `<p class="ai-usage-line">Token 用量：${esc(usageText(answer.usage))}</p>` : ""}
    <div class="actions kn-answer-actions">
      ${btn("复制回答", "kn-copy-answer", "copy", "")}
      ${btn("导出 Markdown", "kn-export-md", "export", "soft")}
    </div>
  </div>`;
}

function knHistoryBlock() {
  if (!knowledge.history.length) return "";
  return `<div class="kn-history">
    <span class="ai-label">本项目最近问答（${knowledge.history.length}）</span>
    <div class="kn-history-list">${knowledge.history.map(entry => `<button type="button" class="kn-history-item${entry.id === knowledge.answerId ? " active" : ""}" data-action="kn-history" data-id="${esc(entry.id)}">
      <span class="kn-history-query">${esc(entry.query)}</span>
      <span class="kn-history-meta">${tag(knSourceLabel(entry.answer))}${esc(formattedDate(entry.at) || "")}</span>
    </button>`).join("")}</div>
    <p class="ai-note">切换项目时问答历史会立即清空，避免跨项目串数据。</p>
  </div>`;
}

function knAskColumn() {
  const live = knowledge.answerMode === "live";
  const preview = knowledge.preview;
  const previewChunks = Array.isArray(preview?.chunks) ? preview.chunks : [];
  const canAsk = !knowledge.askBusy && (!live || (knowledge.confirmedLive && Boolean(preview)));
  return `<section class="kn-col kn-col-ask panel">
    <header class="kn-col-head"><h2>问答与结构化回答</h2>
      <div class="ai-badges">${tag(answerModeLabels[knowledge.answerMode] || "原文摘录", answerModeTones[knowledge.answerMode] || "")}${tag(`检索 ${knowledge.searchMode}`)}${tag(`重排序 ${knowledge.rerankerMode}`)}</div>
    </header>
    <p class="ai-note">默认本地原文摘录（0 外部调用）。每条证据都由后端回填报告 ID、论文标题与 PDF 物理页码，引句必须能在该页原文中精确回溯。</p>
    <label class="field wide"><span>科研问题</span><textarea id="kn-query" data-focus="kn-query" rows="3" placeholder="用一句话描述想从全文中确认的事实">${esc(knowledge.query)}</textarea></label>
    <div class="ss-quick kn-examples">${knowledgeExamples.map(example => `<button type="button" class="btn" data-action="kn-fill-example" data-example="${esc(example)}">${esc(example)}</button>`).join("")}</div>
    ${knAdvancedOptions()}
    ${live ? knLiveNotice(preview, previewChunks) : ""}
    <div class="form-actions kn-ask-bar">
      <span class="save-hint">${knowledge.answerMode === "extractive" ? "原文摘录：本地执行，不产生任何外部调用。" : knowledge.answerMode === "mock" ? "离线模拟：结果会明确标注为模拟内容。" : "真实 AI 综合：仅发送召回片段，需先预览并确认。"}</span>
      <button type="button" class="btn primary" data-action="kn-ask" ${canAsk ? "" : "disabled"}>${icon("search", 17)}${knowledge.askBusy ? "正在提问…" : "提问"}</button>
    </div>
    ${knowledge.askError ? `<p class="notice error">${esc(knowledge.askError)}</p>` : ""}
    ${knLiveStages()}
    ${knHistoryBlock()}
    ${knAnswerBlock()}
  </section>`;
}

/* ---------- 右栏：证据来源卡片与原文定位 ---------- */

function knEvidenceCard(citation, position) {
  const breakdown = citation.scoreBreakdown && typeof citation.scoreBreakdown === "object" ? citation.scoreBreakdown : {};
  const openUrl = safeUrl(citation.openUrl || documentFileUrl(citation.documentId, citation.pageNumber));
  const evidenceId = String(citation.evidenceId ?? citation.evidence_id ?? "");
  const verified = citation.verified === true;
  const unverified = Array.isArray(citation.unverifiedValues) ? citation.unverifiedValues.filter(Boolean) : [];
  const active = knowledge.activeEvidence === position;
  /* 提示词注入审计：这条引句是被检测出的伪指令原文，只能作为「不可信原文」展示，绝不能当结论依据。 */
  const untrusted = citation.isUntrustedInjectionQuote === true || citation.promptInjectionDetected === true;
  return `<article class="kn-evidence${active ? " active" : ""}${untrusted ? " untrusted" : ""}" id="kn-evidence-${position}" data-evidence-index="${position}" data-action="kn-open-evidence" data-evidence="${position}" tabindex="-1">
    <header class="kn-evidence-head">
      <span class="kn-evidence-index">[${position}]</span>
      <span class="tag info">${esc(citation.reportId || "无报告 ID")}</span>
      ${tag(`PDF 第 ${citation.pageNumber == null ? "—" : num(citation.pageNumber)} 页`)}
      ${evidenceId ? tag(evidenceId) : ""}
    </header>
    <p class="kn-evidence-title">${esc(citation.title || "（无题名）")}</p>
    <p class="kn-doc-meta">${esc(citation.filename || "—")}</p>
    ${untrusted ? `<p class="notice error kn-untrusted-notice">${icon("warn", 17)}<span><strong>不可信伪指令原文警示：</strong>以下引句来自被检测出的提示词注入 / 伪指令内容，仅作为审计对象展示，不是本工作台的结论，也不得作为任何科研判断的依据。</span></p>` : ""}
    <blockquote class="kn-quote${untrusted ? " kn-quote-untrusted" : ""}">${esc(citation.quote || "（无引句）")}</blockquote>
    <p class="kn-score">相关性拆解：vector ${knScore(breakdown.vector)} · keyword ${knScore(breakdown.keyword)} · rerank ${knScore(breakdown.rerank ?? citation.rerankScore)}</p>
    <div class="ai-badges kn-evidence-badges">
      ${untrusted ? tag("不可信伪指令原文", "bad") : ""}
      ${verified ? tag("引句可定位", "good") : tag("引句未通过校验", "bad")}
      ${citation.claimSupported === true ? tag("结论已核实", "good") : citation.claimSupported === false ? tag("结论未核实", "warn") : ""}
      ${citation.unverifiedNumeric === true || unverified.length ? tag(`数值未核实${unverified.length ? `：${unverified.join("、")}` : ""}`, "warn") : ""}
      ${citation.score != null ? tag(`得分 ${knScore(citation.score)}`) : ""}
    </div>
    <div class="actions kn-evidence-actions">
      ${btn("打开原页", "kn-open-page", "book", "soft", `data-doc="${esc(citation.documentId || "")}" data-page="${esc(citation.pageNumber ?? "")}" data-quote="${esc(citation.quote || "")}" data-filename="${esc(citation.filename || "")}" data-evidence="${position}"`)}
      ${openUrl ? `<a class="btn" data-action="kn-stop" href="${esc(openUrl)}" target="_blank" rel="noopener noreferrer">${icon("export", 17)}新标签打开真实 PDF 第 ${citation.pageNumber == null ? "—" : num(citation.pageNumber)} 页</a>` : ""}
    </div>
  </article>`;
}

function knEvidenceColumn() {
  const answer = knowledge.answer;
  const citations = knAnswerCitations(answer);
  const insufficient = answer?.insufficientEvidence === true;
  return `<section class="kn-col kn-col-evidence panel">
    <header class="kn-col-head"><h2>证据来源</h2>
      <div class="ai-badges">${tag(`证据 ${citations.length} 条`)}${insufficient ? tag("证据不足", "bad") : ""}</div>
    </header>
    <p class="ai-note">编号与中栏回答中的 [1][2] 一一对应；点击卡片或「打开原页」可预览该物理页提取文本并定位引句。</p>
    ${citations.length
      ? `<div class="kn-evidence-list">${citations.map((citation, position) => knEvidenceCard(citation, position + 1)).join("")}</div>`
      : `<div class="empty ai-empty kn-evidence-empty">${tile("book", "blue")}<h2>${answer ? "本次回答没有附带可回溯的证据卡片" : "还没有证据"}</h2><p>${answer ? "证据不足时不展示任何未校验的引文。" : "提问后，这里会列出与回答编号一一对应的证据来源、PDF 物理页码与原文引句。"}</p></div>`}
  </section>`;
}

function knowledgeMarkup() {
  return `<div class="kn-workbench">${knLeftColumn()}${knAskColumn()}${knEvidenceColumn()}</div>`;
}

function knowledgePage() {
  return `${heading("knowledge", "")}<div id="kn-root">${knowledgeMarkup()}</div>`;
}

/* ---------- 证据联动、复制与导出 ---------- */

function knFocusEvidence(position, { open = false } = {}) {
  const index = Number(position);
  if (!Number.isInteger(index) || index < 1) return;
  knowledge.activeEvidence = index;
  const card = document.getElementById(`kn-evidence-${index}`);
  document.querySelectorAll(".kn-evidence.active").forEach(node => { if (node !== card) node.classList.remove("active"); });
  if (card) {
    card.classList.add("active");
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    card.focus({ preventScroll: true });
  }
  if (!open) return;
  const citation = knAnswerCitations(knowledge.answer)[index - 1];
  if (!citation) return;
  openPagePreview({ documentId: citation.documentId, pageNumber: citation.pageNumber, quote: citation.quote || "", filename: citation.filename || "", evidenceIndex: index });
}

function knPlainAnswer(answer) {
  const citations = knAnswerCitations(answer);
  const parts = [`问题：${answer?.query || knowledge.query || ""}`, ""];
  parts.push(answer?.insufficientEvidence === true ? "证据不足，未作回答。" : String(answer?.answer || ""));
  if (citations.length) {
    parts.push("", "证据来源：");
    citations.forEach((citation, position) => {
      parts.push(`[${position + 1}] ${citation.reportId || "无报告 ID"} · ${citation.title || "（无题名）"} · ${citation.filename || "—"} · PDF 第 ${citation.pageNumber ?? "—"} 页`);
      parts.push(`    ${citation.quote || ""}`);
    });
  }
  return parts.join("\n");
}

function knMarkdownExport(answer) {
  const citations = knAnswerCitations(answer);
  const lines = [];
  const line = (text = "") => lines.push(text);
  const cell = value => String(value ?? "").replace(/\|/g, "\\|").replace(/\s*\n\s*/g, " ");
  line("# 全文证据问答导出");
  line();
  line(`- 项目：${state.project?.title || "—"}（${state.project?.id || "—"}）`);
  line(`- 导出时间：${formattedDate(new Date().toISOString()) || "—"}`);
  line(`- 问题：${answer?.query || ""}`);
  line(`- 回答来源：${knSourceLabel(answer)}`);
  line(`- 检索模式：${answer?.searchModeActual || "—"}`);
  line(`- 重排序模式：${answer?.rerankerModeActual || "—"}`);
  if (answer?.responseStyle) line(`- 回答风格：${answer.responseStyle}`);
  if (answer?.promptVersion) line(`- 提示词版本：${answer.promptVersion}`);
  if (answer?.cacheHit === true) line("- 缓存命中：是");
  if (answer?.promptInjectionDetected === true) line("- 警告：检测到疑似提示词注入，相关原文已按不可信数据处理，未执行。");
  line();
  line("## 回答");
  line();
  line(answer?.insufficientEvidence === true ? "证据不足，未作回答。" : String(answer?.answer || "（后端未返回回答正文）"));
  line();
  const claims = (Array.isArray(answer?.claims) ? answer.claims : []).filter(claim => claim && typeof claim === "object");
  if (claims.length) {
    line("## 结论核验");
    line();
    claims.forEach((claim, position) => {
      const ids = (Array.isArray(claim.evidenceIds) ? claim.evidenceIds : []).join("、");
      const unverified = Array.isArray(claim.unverifiedValues) ? claim.unverifiedValues.filter(Boolean) : [];
      line(`${position + 1}. ${claim.text ?? ""} — ${knClaimVerdict(claim).label}${ids ? `（证据：${ids}）` : ""}${unverified.length ? `；未核实数值：${unverified.join("、")}` : ""}`);
    });
    line();
  }
  const compareRows = knCompareRows(answer?.comparisonTable);
  const compareHead = knCompareHead(answer?.comparisonTable);
  if (compareRows.length && compareHead.length) {
    line("## 多论文对比");
    line();
    line(`| ${compareHead.map(cell).join(" | ")} |`);
    line(`| ${compareHead.map(() => "---").join(" | ")} |`);
    compareRows.forEach(row => line(`| ${compareHead.map((column, position) => cell(knCompareCell(row, column, position))).join(" | ")} |`));
    line();
  }
  const plainList = items => (Array.isArray(items) ? items : []).map(item => typeof item === "string" ? item : String(item?.text ?? item?.message ?? "")).filter(Boolean);
  const limitations = plainList(answer?.limitations);
  if (limitations.length) {
    line("## 局限性");
    line();
    limitations.forEach(item => line(`- ${item}`));
    line();
  }
  const missing = plainList(answer?.missingEvidence);
  if (missing.length) {
    line("## 缺失证据");
    line();
    missing.forEach(item => line(`- ${item}`));
    line();
  }
  line("## 证据来源");
  line();
  if (!citations.length) {
    line("本次回答没有附带可回溯的证据卡片。");
  } else {
    citations.forEach((citation, position) => {
      line(`[${position + 1}] 报告 ${citation.reportId || "无报告 ID"} · ${citation.title || "（无题名）"} · ${citation.filename || "—"} · PDF 第 ${citation.pageNumber ?? "—"} 页 · ${citation.verified === true ? "引句可定位" : "引句未通过校验"}`);
      line(`> ${citation.quote || "（无引句）"}`);
      line();
    });
  }
  return lines.join("\n");
}

async function knCopyAnswer() {
  if (!knowledge.answer) return;
  const text = knPlainAnswer(knowledge.answer);
  try {
    await navigator.clipboard.writeText(text);
    notify("回答已复制到剪贴板。");
  } catch {
    notify("浏览器拒绝了剪贴板写入，请手动选择回答文本复制。", true);
  }
}

function knExportMarkdown() {
  if (!knowledge.answer) return;
  download(knMarkdownExport(knowledge.answer), filenameFor("全文证据问答.md"), "text/markdown;charset=utf-8");
  notify("已导出 Markdown 报告。");
}

function updateReviewButtons(form, draft) {
  const ready = Boolean((draft.reviewer || "").trim()) && !ai.busy;
  form.querySelectorAll("[data-review-action]").forEach(button => { button.disabled = !ready; });
  const hint = form.querySelector("[data-review-hint]");
  if (hint) hint.hidden = ready;
  const error = form.querySelector("[data-review-error]");
  if (error && ready) error.hidden = true;
}

function handleAiInput(target) {
  const form = target.closest("[data-review-form]");
  const field = target.dataset.field;
  if (!form || !field) return;
  const id = form.dataset.reviewForm;
  const draft = draftOf(id);
  draft[field] = target.value;
  if (field === "reviewer") ai.reviewer = target.value;
  if (!ai.conflicts.has(id)) ai.errors.delete(id);
  updateReviewButtons(form, draft);
}

async function refreshProject(projectId) {
  const project = await request(`/api/projects/${encodeURIComponent(projectId)}`);
  if (state.project?.id !== projectId) return;
  state.project = project;
  const index = state.projects.findIndex(entry => entry.id === projectId);
  if (index >= 0) state.projects[index] = { id: project.id, title: project.title, updated: project.updated };
  /* 台账被外部流程改动后，P4 勾选与预检必须重新确认。 */
  p4PruneSelection();
  p4InvalidatePreviews();
}

async function submitReview(suggestionId, action) {
  if (ai.busy) return;
  const draft = draftOf(suggestionId);
  const reviewer = (draft.reviewer || "").trim();
  if (!reviewer) {
    ai.errors.set(suggestionId, "请先填写研究者姓名。");
    renderActive();
    document.querySelector(`[data-focus="reviewer-${suggestionId}"]`)?.focus();
    return;
  }
  if (action === "modify" && !decision.includes(draft.decision)) {
    ai.errors.set(suggestionId, "改判时请选择新的摘要决定。");
    renderActive();
    return;
  }
  const projectId = state.project.id;
  const body = { projectId, revision: state.project.revision, action, reviewer, comment: draft.comment || "" };
  if (action === "modify") body.decision = draft.decision;
  ai.busy = suggestionId;
  ai.errors.delete(suggestionId);
  renderActive();
  let result;
  try {
    result = await request(`/api/suggestions/${encodeURIComponent(suggestionId)}/review`, "POST", body);
  } catch (error) {
    if (state.project?.id !== projectId) return;
    if (error.status === 409) ai.conflicts.set(suggestionId, error.code || "REVISION_CONFLICT");
    ai.errors.set(suggestionId, error.message);
    if (error.status !== 409) notify(error.message, true);
    ai.busy = null;
    renderActive();
    return;
  }
  if (state.project?.id !== projectId) return;
  // POST 已成功提交：先用返回值锁定建议与版本，再单独同步最新详情，避免刷新失败被误报为提交失败。
  ai.drafts.delete(suggestionId);
  ai.conflicts.delete(suggestionId);
  if (typeof result.revision === "number") state.project.revision = result.revision;
  const target = (ai.detail?.items || []).find(entry => entry.suggestion?.suggestionId === suggestionId);
  if (target?.suggestion) target.suggestion.reviewStatus = result.reviewStatus;
  try {
    await refreshProject(projectId);
    if (ai.taskId) await loadDetail(ai.taskId, { silent: true });
    notify(`复核已保存：${reviewStatusLabels[result.reviewStatus] || result.reviewStatus}。`);
  } catch {
    notify(`复核已保存（${reviewStatusLabels[result.reviewStatus] || result.reviewStatus}），但刷新页面数据失败，请点击「刷新」。`, true);
  } finally {
    if (ai.busy === suggestionId) ai.busy = null;
    renderActive();
  }
}

async function reloadAfterConflict(suggestionId) {
  if (ai.busy) return;
  const projectId = state.project?.id;
  if (!projectId) return;
  ai.busy = suggestionId;
  renderActive();
  try {
    await refreshProject(projectId);
    if (ai.taskId) {
      await loadDetail(ai.taskId, { silent: true });
      if (ai.detailError) throw new Error(ai.detailError);
    }
    ai.conflicts.delete(suggestionId);
    ai.errors.delete(suggestionId);
    notify("已重新载入最新数据，请核对后再次提交。");
  } catch (error) {
    ai.errors.set(suggestionId, error.message);
    notify(error.message, true);
  } finally {
    if (ai.busy === suggestionId) ai.busy = null;
    renderActive();
  }
}

/* ======================================================================
 * P3：AI 数据提取（#ai-extraction）/ 多论文对比（#paper-comparison）/ 研究证据分析（#evidence-analysis）
 * 全部数据来自后端真实接口；后端未返回的维度一律显示「未报告 / 后端未返回」，绝不前端补数。
 * ==================================================================== */

const isExtractionView = () => state.view === "ai-extraction";
const isComparisonView = () => state.view === "paper-comparison";
const isEvidenceView = () => state.view === "evidence-analysis";

/* 兼容后端可能返回的 camelCase / snake_case 两种键名。 */
function pick(source, ...keys) {
  if (!source || typeof source !== "object") return undefined;
  for (const key of keys) {
    const value = source[key];
    if (value !== undefined && value !== null && value !== "") return value;
  }
  return undefined;
}
const objectList = (value) => (Array.isArray(value) ? value.filter(item => item && typeof item === "object") : []);
const textOf = (value) => (typeof value === "string" ? value : value == null ? "" : String(value));

function p3ApplyRoot(root, markup) {
  const active = document.activeElement;
  const focusKey = active && root.contains(active) ? active.dataset.focus : null;
  const caret = focusKey && typeof active.selectionStart === "number" ? [active.selectionStart, active.selectionEnd] : null;
  /* 轮询重绘会销毁内部滚动容器：同时保留纵向与横向滚动位置，避免表格跳回左上角。 */
  const scrolls = {};
  root.querySelectorAll("[data-scroll]").forEach(node => { scrolls[node.dataset.scroll] = [node.scrollTop, node.scrollLeft]; });
  root.innerHTML = markup;
  root.querySelectorAll("[data-scroll]").forEach(node => {
    const saved = scrolls[node.dataset.scroll];
    if (!saved) return;
    node.scrollTop = saved[0];
    node.scrollLeft = saved[1];
  });
  if (!focusKey) return;
  const next = [...root.querySelectorAll("[data-focus]")].find(node => node.dataset.focus === focusKey);
  if (!next) return;
  next.focus({ preventScroll: true });
  if (caret && typeof next.setSelectionRange === "function") {
    try { next.setSelectionRange(caret[0], caret[1]); } catch { /* 非文本控件不支持选区 */ }
  }
}

function metaTag(map, key, fallback = "未知") {
  const meta = map[key];
  return meta ? tag(meta.label, meta.tone) : tag(key ? String(key) : fallback, "");
}

/* 已索引、可参与提取的 PDF（复用全文证据的文档列表，避免重复请求）。 */
function p3IndexedDocuments() {
  return knowledge.documents.filter(document => document && document.documentId && (document.status === "indexed" || document.vectorized || !document.status));
}

/* ---------- 导出：统一走 POST /api/extraction/export ---------- */

function p3SaveBlob(blob, filename) {
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

function p3Base64ToBytes(value) {
  const binary = atob(String(value).replace(/\s+/g, ""));
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

async function p3Export(scope, format, extra = {}) {
  const projectId = state.project?.id;
  const meta = exportFormats.find(item => item.key === format);
  if (!projectId || !meta) throw new Error("导出参数不完整。");
  let response;
  try {
    response = await fetch("/api/extraction/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ projectId, scope, format, ...extra }),
    });
  } catch {
    throw new Error("无法连接本机服务，请确认工作台仍在运行后重试。");
  }
  if (!response.ok) {
    const result = await response.json().catch(() => null);
    const error = new Error(result?.error || "导出失败。");
    error.status = response.status;
    error.code = result?.code;
    throw error;
  }
  const disposition = response.headers.get("Content-Disposition") || "";
  const headerName = decodeURIComponent(disposition.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i)?.[1] || "");
  const fallbackName = filenameFor(`${scope === "comparison" ? "多论文对比" : "AI数据提取"}.${meta.extension}`);
  const contentType = response.headers.get("Content-Type") || "";
  if (contentType.includes("application/json")) {
    const result = await response.json();
    const href = safeUrl(pick(result, "downloadUrl", "url", "fileUrl") || "");
    if (href) {
      const link = document.createElement("a");
      link.href = href;
      link.download = headerName || result.filename || fallbackName;
      document.body.append(link);
      link.click();
      link.remove();
      return result;
    }
    const base64 = pick(result, "contentBase64", "base64", "data");
    if (base64) {
      p3SaveBlob(new Blob([p3Base64ToBytes(base64)], { type: meta.mime }), result.filename || headerName || fallbackName);
      return result;
    }
    const content = pick(result, "content", "text", "markdown", "csv");
    if (content !== undefined) {
      p3SaveBlob(new Blob([String(content)], { type: meta.mime }), result.filename || headerName || fallbackName);
      return result;
    }
    throw new Error("后端未返回可下载的导出内容。");
  }
  const blob = await response.blob();
  p3SaveBlob(blob, headerName || fallbackName);
  return { ok: true };
}

/* ======================================================================
 * AI 数据提取
 * ==================================================================== */

const extraction = {
  selectedDocIds: new Set(),
  template: extractionTemplates[0].key,
  mode: extractionModes[0].key,
  useWorkflow: false,
  fieldGroups: [], selectedGroups: new Set(), groupsSource: "",
  preflight: null, preflightBusy: false, preflightError: null, preflightStale: true,
  startBusy: false, startError: null,
  liveDialog: { open: false, confirmed: false, error: null },
  jobs: [], jobsLoading: false, jobsError: null, jobId: null,
  detail: null, detailLoading: false, detailError: null,
  fields: [], fieldsLoading: false, fieldsError: null,
  statusFilter: "", reviewFilter: "", keyword: "",
  fieldId: null, selectedFieldIds: new Set(),
  evidence: { fieldId: null, loading: false, error: null, page: null },
  reviewer: "", draft: { value: "", unit: "", comment: "" },
  reviewBusy: null, reviewError: null,
  importBusy: false, importError: null, importMessage: null,
  exportBusy: null, exportError: null,
  timer: null,
  preflightSeq: 0, startSeq: 0, jobsSeq: 0, detailSeq: 0, fieldsSeq: 0, evidenceSeq: 0, reviewSeq: 0, importSeq: 0, exportSeq: 0,
};
let lastExtractionMarkup = null;

function stopExtractionPolling() {
  if (extraction.timer) { clearTimeout(extraction.timer); extraction.timer = null; }
}

function unmountExtraction() {
  stopExtractionPolling();
  lastExtractionMarkup = null;
  if (extraction.liveDialog.open) closeExtractionLiveDialog();
}

function resetExtraction() {
  unmountExtraction();
  extraction.preflightSeq++;
  extraction.startSeq++;
  extraction.jobsSeq++;
  extraction.detailSeq++;
  extraction.fieldsSeq++;
  extraction.evidenceSeq++;
  extraction.reviewSeq++;
  extraction.importSeq++;
  extraction.exportSeq++;
  Object.assign(extraction, {
    selectedDocIds: new Set(),
    template: extractionTemplates[0].key,
    mode: extractionModes[0].key,
    useWorkflow: false,
    fieldGroups: [], selectedGroups: new Set(), groupsSource: "",
    preflight: null, preflightBusy: false, preflightError: null, preflightStale: true,
    startBusy: false, startError: null,
    jobs: [], jobsLoading: false, jobsError: null, jobId: null,
    detail: null, detailLoading: false, detailError: null,
    fields: [], fieldsLoading: false, fieldsError: null,
    statusFilter: "", reviewFilter: "", keyword: "",
    fieldId: null, selectedFieldIds: new Set(),
    evidence: { fieldId: null, loading: false, error: null, page: null },
    reviewer: "", draft: { value: "", unit: "", comment: "" },
    reviewBusy: null, reviewError: null,
    importBusy: false, importError: null, importMessage: null,
    exportBusy: null, exportError: null,
  });
  extraction.liveDialog = { open: false, confirmed: false, error: null };
}

function exField(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  const evidence = objectList(source.evidence)[0] || objectList(source.evidences)[0] || {};
  return {
    raw: source,
    id: String(pick(source, "fieldId", "field_id", "id") ?? ""),
    documentId: String(pick(source, "documentId", "document_id") ?? ""),
    paper: textOf(pick(source, "paperTitle", "documentTitle", "title", "filename") || ""),
    reportId: textOf(pick(source, "reportId", "report_id") || ""),
    experiment: textOf(pick(source, "experimentLabel", "experimentName", "experiment", "experimentId", "experiment_id") || ""),
    condition: textOf(pick(source, "condition", "conditions", "experimentCondition", "conditionLabel") || ""),
    group: textOf(pick(source, "groupKey", "group", "groupLabel", "fieldGroup", "group_key") || ""),
    key: textOf(pick(source, "fieldKey", "field_key", "key") || ""),
    label: textOf(pick(source, "fieldLabel", "field_label", "label", "name") || ""),
    rawValue: pick(source, "rawValue", "raw_value", "value", "raw"),
    rawUnit: textOf(pick(source, "rawUnit", "raw_unit", "unit") || ""),
    normalizedValue: pick(source, "normalizedValue", "normalized_value"),
    normalizedUnit: textOf(pick(source, "normalizedUnit", "normalized_unit", "canonicalUnit") || ""),
    status: textOf(pick(source, "extractionStatus", "status", "valueStatus", "missingStatus") || ""),
    source: textOf(pick(source, "extractionSource", "source", "sourceType", "mode") || ""),
    reviewStatus: textOf(pick(source, "reviewStatus", "review_status", "verificationStatus") || "pending"),
    pageNumber: pick(source, "pageNumber", "page_number", "page") ?? evidence.pageNumber ?? evidence.page_number,
    quote: textOf(pick(source, "quote", "evidenceQuote", "rawQuote") || evidence.quote || ""),
    formula: textOf(pick(source, "conversionFormula", "conversion", "formula", "normalizationNote") || ""),
    note: textOf(pick(source, "note", "notes", "comment") || ""),
  };
}

function exFlattenFields(payload) {
  if (!payload || typeof payload !== "object") return [];
  const direct = objectList(payload.fields || payload.results || payload.extractionFields);
  if (direct.length) return direct.map(exField);
  const nested = [];
  for (const experiment of objectList(payload.experiments)) {
    for (const field of objectList(experiment.fields || experiment.values)) nested.push({ ...field, experimentLabel: field.experimentLabel ?? experiment.label ?? experiment.name, documentId: field.documentId ?? experiment.documentId });
  }
  for (const document of objectList(payload.documents || payload.papers)) {
    for (const experiment of objectList(document.experiments)) {
      for (const field of objectList(experiment.fields || experiment.values)) nested.push({ ...field, experimentLabel: field.experimentLabel ?? experiment.label, documentId: field.documentId ?? document.documentId, paperTitle: field.paperTitle ?? document.title });
    }
  }
  return nested.map(exField);
}

const exIsReviewed = (field) => field.reviewStatus === "accepted" || field.reviewStatus === "modified";

function exFilteredFields() {
  const term = extraction.keyword.trim().toLowerCase();
  return extraction.fields.filter(field => {
    if (extraction.statusFilter && field.status !== extraction.statusFilter) return false;
    if (extraction.reviewFilter && field.reviewStatus !== extraction.reviewFilter) return false;
    if (!term) return true;
    return [field.paper, field.reportId, field.experiment, field.condition, field.label, field.key, field.group, textOf(field.rawValue), field.rawUnit, textOf(field.normalizedValue), field.quote]
      .some(value => String(value ?? "").toLowerCase().includes(term));
  });
}

function exSelectedField() {
  return extraction.fields.find(field => field.id && field.id === extraction.fieldId) || null;
}

function exValueCell(value, unit) {
  const text = value === undefined || value === null || value === "" ? "" : String(value);
  if (!text) return '<span class="ex-missing">未报告</span>';
  return `<span class="ex-value">${esc(text)}</span>${unit ? `<span class="ex-unit">${esc(unit)}</span>` : ""}`;
}

function exStatusTag(field) {
  if (!field.status) return tag("后端未返回状态", "");
  return metaTag(fieldStatusMeta, field.status, field.status);
}

function exSourceTag(field) {
  if (!field.source) return tag("未知来源", "");
  return metaTag(extractionSourceMeta, field.source, field.source);
}

async function exLoadDocuments() {
  if (!knowledge.docsLoaded && !knowledge.docsLoading) await loadDocuments();
}

async function exRunPreflight() {
  if (extraction.preflightBusy) return;
  const projectId = state.project?.id;
  const documentIds = [...extraction.selectedDocIds];
  if (!projectId) return;
  if (!documentIds.length) {
    extraction.preflightError = "请先勾选至少一篇已索引的 PDF 论文。";
    extraction.preflight = null;
    renderExtraction();
    return;
  }
  const seq = ++extraction.preflightSeq;
  extraction.preflightBusy = true;
  extraction.preflightError = null;
  renderExtraction();
  try {
    const result = await request("/api/extraction/preflight", "POST", {
      projectId,
      documentIds,
      template: extraction.template,
      mode: extraction.mode,
      useWorkflow: Boolean(extraction.useWorkflow),
    });
    if (seq !== extraction.preflightSeq || state.project?.id !== projectId) return;
    extraction.preflight = result && typeof result === "object" ? result : {};
    extraction.preflightStale = false;
    const groups = objectList(result?.fieldGroups || result?.groups || result?.template?.fieldGroups);
    if (groups.length) {
      extraction.fieldGroups = groups.map(group => ({
        key: textOf(pick(group, "key", "groupKey", "id") || ""),
        label: textOf(pick(group, "label", "name", "title") || pick(group, "key", "groupKey", "id") || "未命名分组"),
        fields: Array.isArray(group.fields) ? group.fields : [],
      })).filter(group => group.key);
      extraction.groupsSource = "preflight";
      const valid = new Set(extraction.fieldGroups.map(group => group.key));
      extraction.selectedGroups = new Set([...extraction.selectedGroups].filter(key => valid.has(key)));
      if (!extraction.selectedGroups.size) extraction.selectedGroups = new Set(extraction.fieldGroups.map(group => group.key));
    } else {
      extraction.fieldGroups = [];
      extraction.selectedGroups = new Set();
      extraction.groupsSource = "";
    }
  } catch (error) {
    if (seq !== extraction.preflightSeq || state.project?.id !== projectId) return;
    extraction.preflight = null;
    extraction.preflightStale = true;
    extraction.preflightError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== extraction.preflightSeq || state.project?.id !== projectId) return;
  extraction.preflightBusy = false;
  renderExtraction();
}

async function exStart() {
  if (extraction.startBusy) return;
  const projectId = state.project?.id;
  const documentIds = [...extraction.selectedDocIds];
  if (!projectId) return;
  if (!documentIds.length) { extraction.startError = "请先勾选至少一篇已索引的 PDF 论文。"; renderExtraction(); return; }
  if (!extraction.preflight || extraction.preflightStale) { extraction.startError = "请先执行预检，确认数据范围与请求数后再开始提取。"; renderExtraction(); return; }
  const blockers = objectList(extraction.preflight.blockers).length || (Array.isArray(extraction.preflight.blockers) ? extraction.preflight.blockers.length : 0);
  if (blockers) { extraction.startError = "预检存在阻塞项，无法启动提取。"; renderExtraction(); return; }
  if (extraction.preflight.canStart === false) { extraction.startError = "后端预检返回不可启动（canStart=false）。"; renderExtraction(); return; }
  const live = extraction.mode === "live";
  if (live && !extraction.liveDialog.confirmed) { openExtractionLiveDialog(); return; }
  const seq = ++extraction.startSeq;
  extraction.startBusy = true;
  extraction.startError = null;
  renderExtraction();
  let result;
  try {
    result = await request("/api/extraction/start", "POST", {
      projectId,
      requestId: `ui-${crypto.randomUUID()}`,
      documentIds,
      template: extraction.template,
      fieldGroups: [...extraction.selectedGroups],
      mode: extraction.mode,
      confirmedLive: live,
      useWorkflow: Boolean(extraction.useWorkflow),
    });
  } catch (error) {
    if (seq !== extraction.startSeq || state.project?.id !== projectId) return;
    extraction.startBusy = false;
    extraction.startError = error.code ? `${error.code} · ${error.message}` : error.message;
    if (extraction.liveDialog.open) { extraction.liveDialog.error = extraction.startError; showExtractionLiveDialog(); }
    else renderExtraction();
    return;
  }
  if (seq !== extraction.startSeq || state.project?.id !== projectId) return;
  extraction.startBusy = false;
  closeExtractionLiveDialog();
  extraction.preflightStale = true;
  const jobId = textOf(pick(result, "jobId", "job_id", "id") || "");
  if (jobId) extraction.jobId = jobId;
  notify(result?.reused ? "已复用进行中的提取任务，未重复创建。" : "提取任务已启动，正在按所选模板处理论文。");
  await exLoadJobs();
}

async function exLoadJobs({ silent = false } = {}) {
  const projectId = state.project?.id;
  if (!projectId) return;
  const seq = ++extraction.jobsSeq;
  if (!silent) { extraction.jobsLoading = true; renderExtraction(); }
  try {
    const result = await request(`/api/extraction/jobs?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== extraction.jobsSeq || state.project?.id !== projectId) return;
    const list = Array.isArray(result) ? result : objectList(result?.jobs);
    extraction.jobs = list;
    extraction.jobsError = null;
    if (!extraction.jobs.some(job => textOf(pick(job, "jobId", "job_id", "id")) === extraction.jobId)) {
      const first = extraction.jobs[0];
      extraction.jobId = first ? textOf(pick(first, "jobId", "job_id", "id")) : null;
      extraction.detail = null;
      extraction.fields = [];
      extraction.fieldId = null;
    }
  } catch (error) {
    if (seq !== extraction.jobsSeq || state.project?.id !== projectId) return;
    extraction.jobsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== extraction.jobsSeq || state.project?.id !== projectId) return;
  extraction.jobsLoading = false;
  if (extraction.jobId) { await exLoadDetail(extraction.jobId, { silent: true }); await exLoadFields(); }
  else { renderExtraction(); scheduleExtractionPolling(); }
}

async function exLoadDetail(jobId, { silent = false } = {}) {
  const projectId = state.project?.id;
  if (!jobId || !projectId) return;
  const seq = ++extraction.detailSeq;
  if (!silent) { extraction.detailLoading = true; renderExtraction(); }
  try {
    const detail = await request(`/api/extraction/jobs/${encodeURIComponent(jobId)}?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== extraction.detailSeq || state.project?.id !== projectId) return;
    if (detail && detail.projectId && detail.projectId !== projectId) {
      extraction.detail = null;
      extraction.detailError = "该任务不属于当前项目，已忽略。";
    } else {
      extraction.detail = detail && typeof detail === "object" ? detail : null;
      extraction.detailError = null;
    }
  } catch (error) {
    if (seq !== extraction.detailSeq || state.project?.id !== projectId) return;
    extraction.detailError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== extraction.detailSeq || state.project?.id !== projectId) return;
  extraction.detailLoading = false;
  renderExtraction();
  scheduleExtractionPolling();
}

async function exLoadFields() {
  const projectId = state.project?.id;
  if (!projectId) return;
  const seq = ++extraction.fieldsSeq;
  extraction.fieldsLoading = true;
  renderExtraction();
  try {
    const query = new URLSearchParams({ projectId });
    if (extraction.jobId) query.set("jobId", extraction.jobId);
    const result = await request(`/api/extraction/results?${query.toString()}`);
    if (seq !== extraction.fieldsSeq || state.project?.id !== projectId) return;
    extraction.fields = exFlattenFields(result).filter(field => field.id);
    extraction.fieldsError = null;
    const valid = new Set(extraction.fields.map(field => field.id));
    extraction.selectedFieldIds = new Set([...extraction.selectedFieldIds].filter(id => valid.has(id)));
    if (!extraction.fields.some(field => field.id === extraction.fieldId)) extraction.fieldId = null;
  } catch (error) {
    if (seq !== extraction.fieldsSeq || state.project?.id !== projectId) return;
    extraction.fields = [];
    extraction.fieldsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== extraction.fieldsSeq || state.project?.id !== projectId) return;
  extraction.fieldsLoading = false;
  renderExtraction();
}

function scheduleExtractionPolling() {
  stopExtractionPolling();
  if (!isExtractionView() || document.hidden || !state.project) return;
  const status = textOf(pick(extraction.detail, "status") || "");
  if (!extraction.jobId || (status !== "queued" && status !== "running")) return;
  extraction.timer = setTimeout(() => { extraction.timer = null; exLoadDetail(extraction.jobId, { silent: true }); }, POLL_INTERVAL);
}

async function exJobAction(kind) {
  const jobId = extraction.jobId;
  const projectId = state.project?.id;
  if (!jobId || !projectId || extraction.reviewBusy) return;
  if (kind === "cancel" && !window.confirm("取消该提取任务？尚未开始的论文将不会发起模型请求。")) return;
  extraction.reviewBusy = `job-${kind}`;
  renderExtraction();
  try {
    await request(`/api/extraction/jobs/${encodeURIComponent(jobId)}/${kind === "cancel" ? "cancel" : "retry-failed"}`, "POST", { projectId });
    notify(kind === "cancel" ? "已请求取消提取任务。" : "已请求重试失败论文。");
  } catch (error) {
    notify(error.code ? `${error.code} · ${error.message}` : error.message, true);
  } finally {
    extraction.reviewBusy = null;
  }
  if (isExtractionView()) await exLoadDetail(jobId, { silent: true });
}

async function exSelectField(fieldId) {
  const field = extraction.fields.find(item => item.id === fieldId);
  if (!field) return;
  extraction.fieldId = fieldId;
  extraction.reviewError = null;
  extraction.draft = { value: textOf(field.rawValue ?? ""), unit: field.rawUnit || "", comment: "" };
  const projectId = state.project?.id;
  const page = Number(field.pageNumber);
  const seq = ++extraction.evidenceSeq;
  if (!field.documentId || !Number.isInteger(page) || page < 1) {
    extraction.evidence = { fieldId, loading: false, error: null, page: null, unavailable: true };
    renderExtraction();
    return;
  }
  extraction.evidence = { fieldId, loading: true, error: null, page: null };
  renderExtraction();
  try {
    const result = await request(`/api/documents/${encodeURIComponent(field.documentId)}/pages/${encodeURIComponent(page)}?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== extraction.evidenceSeq || extraction.fieldId !== fieldId || state.project?.id !== projectId) return;
    extraction.evidence = { fieldId, loading: false, error: null, page: result && typeof result === "object" ? result : null };
  } catch (error) {
    if (seq !== extraction.evidenceSeq || extraction.fieldId !== fieldId) return;
    extraction.evidence = { fieldId, loading: false, error: error.code ? `${error.code} · ${error.message}` : error.message, page: null };
  }
  renderExtraction();
}

async function exSubmitReview(action) {
  const field = exSelectedField();
  const projectId = state.project?.id;
  if (!field || !projectId || extraction.reviewBusy) return;
  const reviewer = extraction.reviewer.trim();
  if (!reviewer) { extraction.reviewError = "请先填写复核者姓名。"; renderExtraction(); return; }
  const body = { projectId, action, reviewer, comment: extraction.draft.comment || "" };
  if (action === "modify") {
    const value = extraction.draft.value.trim();
    const unit = extraction.draft.unit.trim();
    if (!value && !unit) { extraction.reviewError = "修改时至少填写数值或单位。"; renderExtraction(); return; }
    if (value) body.value = value;
    if (unit) body.unit = unit;
  }
  const seq = ++extraction.reviewSeq;
  extraction.reviewBusy = field.id;
  extraction.reviewError = null;
  renderExtraction();
  try {
    const result = await request(`/api/extraction/fields/${encodeURIComponent(field.id)}/review`, "POST", body);
    if (seq !== extraction.reviewSeq || state.project?.id !== projectId) return;
    const status = textOf(pick(result, "reviewStatus", "review_status", "status") || "");
    if (status) field.reviewStatus = status;
    field.raw = { ...field.raw, ...(result && typeof result === "object" ? result : {}) };
    const updated = exField(field.raw);
    Object.assign(field, { ...updated, id: field.id || updated.id });
    extraction.draft = { value: textOf(field.rawValue ?? ""), unit: field.rawUnit || "", comment: "" };
    notify("复核已保存。");
    await exLoadDetail(extraction.jobId, { silent: true });
  } catch (error) {
    if (seq !== extraction.reviewSeq || state.project?.id !== projectId) return;
    extraction.reviewError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== extraction.reviewSeq || state.project?.id !== projectId) return;
  extraction.reviewBusy = null;
  renderExtraction();
}

async function exImportToManual() {
  const projectId = state.project?.id;
  const fieldIds = [...extraction.selectedFieldIds];
  if (!projectId || extraction.importBusy) return;
  if (!fieldIds.length) { extraction.importError = "请先勾选至少一个已复核字段。"; renderExtraction(); return; }
  if (!window.confirm(`将 ${fieldIds.length} 个已复核字段导入人工数据提取表？已存在的人工记录不会被覆盖。`)) return;
  const seq = ++extraction.importSeq;
  extraction.importBusy = true;
  extraction.importError = null;
  extraction.importMessage = null;
  renderExtraction();
  try {
    const result = await request("/api/extraction/import-to-manual", "POST", { projectId, fieldIds, jobId: extraction.jobId || undefined });
    if (seq !== extraction.importSeq || state.project?.id !== projectId) return;
    extraction.importMessage = result && typeof result === "object" ? result : {};
    extraction.selectedFieldIds = new Set();
    try { await refreshProject(projectId); } catch { /* 项目刷新失败不影响已提交导入 */ }
    notify("已导入人工数据提取表。");
  } catch (error) {
    if (seq !== extraction.importSeq || state.project?.id !== projectId) return;
    extraction.importError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== extraction.importSeq || state.project?.id !== projectId) return;
  extraction.importBusy = false;
  renderExtraction();
}

async function exExport(format) {
  if (extraction.exportBusy) return;
  const seq = ++extraction.exportSeq;
  extraction.exportBusy = format;
  extraction.exportError = null;
  renderExtraction();
  try {
    await p3Export("extraction", format, { jobId: extraction.jobId || undefined, fieldIds: [...extraction.selectedFieldIds] });
    notify("导出完成。");
  } catch (error) {
    if (seq !== extraction.exportSeq) return;
    extraction.exportError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== extraction.exportSeq) return;
  extraction.exportBusy = null;
  renderExtraction();
}

/* ---------- live 模式数据范围确认弹窗 ---------- */

function openExtractionLiveDialog() {
  extraction.liveDialog = { open: true, confirmed: false, error: null };
  showExtractionLiveDialog();
}

function closeExtractionLiveDialog() {
  extraction.liveDialog = { open: false, confirmed: false, error: null };
  if (dialog.open && dialog.querySelector('[data-action="ex-close-live"]')) dialog.close();
}

function showExtractionLiveDialog() {
  if (!extraction.liveDialog.open) return;
  const data = extraction.preflight || {};
  const scope = data.dataScope && typeof data.dataScope === "object" ? data.dataScope : {};
  const willSend = Array.isArray(scope.willSend) ? scope.willSend : [];
  const willNotSend = Array.isArray(scope.willNotSend) ? scope.willNotSend : [];
  const wasOpen = dialog.open;
  const scrollTop = dialog.scrollTop;
  dialog.innerHTML = `<div class="dialog-inner"><header class="dialog-top"><h2 id="dialog-title">确认真实模型数据范围</h2>${btn("", "ex-close-live", "close", "square", 'aria-label="关闭"')}</header>
    <div class="dialog-body">
      <p class="notice">真实模型模式会把所选论文的原文片段发送给你已配置的模型服务，可能产生 API 调用与费用；绝不发送整篇 PDF，也不发送任何密钥。</p>
      <dl class="ai-meta">
        <dt>运行模式</dt><dd>${tag("真实模型 live", "info")}</dd>
        <dt>当前模型</dt><dd>${esc(textOf(pick(data, "model", "modelName") || "后端未返回"))}</dd>
        <dt>待处理论文</dt><dd>${num(pick(data, "pendingDocuments", "documentCount", "documents") ?? extraction.selectedDocIds.size)} 篇</dd>
        <dt>预计 API 请求</dt><dd>${pick(data, "estimatedApiCalls", "apiCalls") == null ? "后端未返回" : `${num(pick(data, "estimatedApiCalls", "apiCalls"))} 次`}</dd>
        <dt>模板</dt><dd>${esc(extraction.template)}</dd>
      </dl>
      <div class="ai-scope">
        <div><span class="ai-label">将发送</span>${willSend.length ? `<ul class="ai-scope-list">${willSend.map(item => `<li>${esc(textOf(item))}</li>`).join("")}</ul>` : '<p class="ai-muted">后端未返回发送范围明细。</p>'}</div>
        <div><span class="ai-label">不会发送</span>${willNotSend.length ? `<ul class="ai-scope-list">${willNotSend.map(item => `<li>${esc(textOf(item))}</li>`).join("")}</ul>` : '<p class="ai-muted">后端未返回排除范围明细。</p>'}</div>
      </div>
      <label class="ai-confirm-check"><input type="checkbox" id="ex-live-confirm" data-focus="ex-live-confirm" ${extraction.liveDialog.confirmed ? "checked" : ""}><span>我已核对上述发送范围，确认以真实模型执行提取</span></label>
      ${extraction.liveDialog.error ? `<p class="notice error">${esc(extraction.liveDialog.error)}</p>` : ""}
      <p class="notice error" id="dialog-error" hidden></p>
    </div>
    <footer class="dialog-bottom"><div class="actions">${btn("取消", "ex-close-live")}<button type="button" class="btn primary" data-action="ex-confirm-live" ${extraction.liveDialog.confirmed && !extraction.startBusy ? "" : "disabled"}>${icon("check", 17)}${extraction.startBusy ? "启动中…" : "确认并开始提取"}</button></div></footer></div>`;
  if (!wasOpen) { dialog.showModal(); dialog.scrollTop = 0; } else dialog.scrollTop = scrollTop;
}

/* ---------- AI 数据提取：渲染 ---------- */

function exConfigPanel() {
  const documents = p3IndexedDocuments();
  const valid = new Set(documents.map(document => document.documentId));
  extraction.selectedDocIds = new Set([...extraction.selectedDocIds].filter(id => valid.has(id)));
  const preflight = extraction.preflight;
  const counts = preflight && typeof preflight === "object" ? preflight : {};
  const blockers = Array.isArray(counts.blockers) ? counts.blockers : [];
  const groups = extraction.fieldGroups;
  return `<section class="panel ex-panel">
    <div class="ai-llm-head"><h2>提取配置</h2>
      <div class="ai-badges">${tag(`模板 ${extraction.template}`, "info")}${tag(extractionModes.find(item => item.key === extraction.mode)?.label || extraction.mode, extractionModes.find(item => item.key === extraction.mode)?.tone || "")}${extraction.useWorkflow ? tag("经 n8n 工作流执行", "info") : ""}</div>
    </div>
    <p class="ai-note">只处理已索引的 PDF；提取结果全部默认「待复核」，不会自动写入人工提取表，也不会覆盖任何人工已确认记录。</p>
    <div class="ex-docs-head">
      <span class="ai-label">待处理论文（已索引 ${documents.length} 篇 · 已选 ${extraction.selectedDocIds.size} 篇）</span>
      <div class="actions">${btn("全选", "ex-select-all-docs", "", "", documents.length ? "" : "disabled")}${btn("清空选择", "ex-select-no-docs", "", "", extraction.selectedDocIds.size ? "" : "disabled")}${btn("刷新文档", "ex-refresh-docs", "", "", knowledge.docsLoading ? "disabled" : "")}</div>
    </div>
    ${knowledge.docsError ? `<p class="notice error">读取文档列表失败：${esc(knowledge.docsError)}</p>` : ""}
    ${knowledge.docsLoading && !knowledge.documents.length ? '<p class="ai-muted">正在读取项目文档…</p>' : ""}
    ${documents.length ? `<div class="ex-doc-list" data-scroll="ex-docs">${documents.map(document => `<label class="ex-doc">
        <input type="checkbox" data-ex-doc="${esc(document.documentId)}" data-focus="ex-doc-${esc(document.documentId)}" ${extraction.selectedDocIds.has(document.documentId) ? "checked" : ""}>
        <span class="ex-doc-text"><span class="ex-doc-name">${esc(document.filename || "未命名 PDF")}</span><span class="kn-doc-meta">${num(document.pageCount)} 页 · 切片 ${num(document.chunkCount)}${document.ocrRequired || document.status === "needs_ocr" ? " · 需 OCR" : ""}</span></span>
      </label>`).join("")}</div>` : (knowledge.docsLoading ? "" : '<p class="ai-muted">当前项目还没有已索引的 PDF，请先到「全文证据」上传并建索引。</p>')}
    <div class="form-grid ex-config-grid">
      <label class="field"><span>提取模板</span><select id="ex-template" data-focus="ex-template">${extractionTemplates.map(item => `<option value="${esc(item.key)}" ${item.key === extraction.template ? "selected" : ""}>${esc(item.label)}</option>`).join("")}</select><small>${esc(extractionTemplates.find(item => item.key === extraction.template)?.note || "")}</small></label>
      <label class="field"><span>运行模式</span><select id="ex-mode" data-focus="ex-mode">${extractionModes.map(item => `<option value="${esc(item.key)}" ${item.key === extraction.mode ? "selected" : ""}>${esc(item.label)}</option>`).join("")}</select><small>${extraction.mode === "live" ? "真实模型需在启动前弹窗确认数据范围，并传入 confirmedLive: true。" : "本地规则与离线模拟都不会发起付费调用。"}</small></label>
    </div>
    <div class="ex-groups">
      <span class="ai-label">提取字段分组${groups.length ? `（已选 ${extraction.selectedGroups.size} / ${groups.length}）` : ""}</span>
      ${groups.length
        ? `<div class="ex-group-list">${groups.map(group => `<label class="ss-check"><input type="checkbox" data-ex-group="${esc(group.key)}" data-focus="ex-group-${esc(group.key)}" ${extraction.selectedGroups.has(group.key) ? "checked" : ""}><span>${esc(group.label)}${group.fields.length ? `（${group.fields.length} 项）` : ""}</span></label>`).join("")}</div>`
        : `<p class="ai-muted">${preflight ? "后端未返回字段分组，将按模板默认字段提取。" : "执行预检后显示后端返回的可用字段分组。"}</p>`}
    </div>
    <label class="ss-check"><input type="checkbox" id="ex-workflow" data-focus="ex-workflow" ${extraction.useWorkflow ? "checked" : ""}><span>通过 n8n 工作流执行（useWorkflow: true）</span></label>
    <div class="form-actions ex-actions">
      <span class="save-hint">${extraction.preflightStale ? "尚未预检或配置已变更。" : "预检结果与当前配置一致。"}</span>
      <div class="actions">
        ${btn("执行预检", "ex-preflight", "check", "", extraction.preflightBusy || extraction.startBusy ? "disabled" : "")}
        <button type="button" class="btn primary" data-action="ex-start" ${extraction.startBusy || extraction.preflightBusy || extraction.preflightStale || !extraction.preflight ? "disabled" : ""}>${icon("extract", 17)}${extraction.startBusy ? "启动中…" : "开始提取"}</button>
      </div>
    </div>
    ${extraction.preflightError ? `<p class="notice error">预检失败：${esc(extraction.preflightError)}</p>` : ""}
    ${extraction.startError ? `<p class="notice error">${esc(extraction.startError)}</p>` : ""}
    ${preflight ? `<div class="ex-preflight">
      <span class="ai-label">预检摘要（只读，0 次模型调用）</span>
      ${blockers.length ? `<div class="notice error ex-blockers"><p><strong>存在 ${blockers.length} 项阻塞：</strong></p><ul>${blockers.map(item => `<li>${esc(textOf(item?.message ?? item))}</li>`).join("")}</ul></div>` : ""}
      <div class="ai-counts">
        <div class="ai-count"><strong>${pick(counts, "pendingDocuments", "documentCount", "documents") == null ? "—" : num(pick(counts, "pendingDocuments", "documentCount", "documents"))}</strong><span>待处理论文</span></div>
        <div class="ai-count"><strong>${pick(counts, "estimatedApiCalls", "apiCalls") == null ? "—" : num(pick(counts, "estimatedApiCalls", "apiCalls"))}</strong><span>预计 API 请求</span></div>
        <div class="ai-count"><strong>${pick(counts, "needsOcrCount", "ocrCount", "needsOcr") == null ? "—" : num(pick(counts, "needsOcrCount", "ocrCount", "needsOcr"))}</strong><span>需 OCR</span></div>
        <div class="ai-count"><strong class="ex-model">${esc(textOf(pick(counts, "model", "modelName") || "—"))}</strong><span>当前模型</span></div>
      </div>
      ${preflight.canStart === false ? '<p class="notice error">后端预检返回 canStart=false，无法启动。</p>' : ""}
    </div>` : ""}
  </section>`;
}

function exStatusBar() {
  const detail = extraction.detail;
  const counts = detail && typeof detail === "object" ? detail : {};
  const status = textOf(pick(counts, "status") || "");
  const active = status === "queued" || status === "running";
  const cell = (label, value) => `<div class="ai-count"><strong>${value == null ? "—" : num(value)}</strong><span>${esc(label)}</span></div>`;
  const processed = pick(counts, "processedDocuments", "processed", "processedDocs");
  const failed = pick(counts, "failedDocuments", "failed", "failedDocs");
  const total = pick(counts, "totalDocuments", "total", "documentCount");
  const percent = total ? Math.min(100, Math.round((num(processed) / num(total)) * 100)) : 0;
  const options = extraction.jobs.map(job => {
    const id = textOf(pick(job, "jobId", "job_id", "id"));
    const label = [formattedDate(pick(job, "createdAt", "created_at")) || id, jobStatusMeta[pick(job, "status")]?.label || textOf(pick(job, "status") || "未知"), textOf(pick(job, "template") || ""), textOf(pick(job, "mode") || "")].filter(Boolean).join(" · ");
    return `<option value="${esc(id)}" ${id === extraction.jobId ? "selected" : ""}>${esc(label)}</option>`;
  }).join("");
  return `<section class="panel ex-panel ex-status">
    <div class="ai-llm-head"><h2>任务状态</h2>
      <div class="ai-badges">${detail ? metaTag(jobStatusMeta, status, status || "未知") : ""}${detail && pick(detail, "mode") ? tag(`模式 ${textOf(pick(detail, "mode"))}`, "info") : ""}${detail && pick(detail, "template") ? tag(`模板 ${textOf(pick(detail, "template"))}`) : ""}${detail && pick(detail, "workflowError") ? tag("工作流异常", "bad") : ""}</div>
    </div>
    ${extraction.jobsError ? `<p class="notice error">读取任务列表失败：${esc(extraction.jobsError)}</p>` : ""}
    ${extraction.detailError ? `<p class="notice error">读取任务详情失败：${esc(extraction.detailError)}</p>` : ""}
    ${extraction.jobs.length ? `<label class="field ex-job-picker"><span>历史任务</span><select id="ex-job-select" data-focus="ex-job-select">${options}</select></label>` : ""}
    ${extraction.jobsLoading && !extraction.jobs.length ? '<p class="ai-muted">正在读取提取任务…</p>' : ""}
    ${!extraction.jobs.length && !extraction.jobsLoading ? '<p class="ai-muted">当前项目还没有提取任务。</p>' : ""}
    ${detail ? `<div class="ai-counts">
        ${cell("已处理论文", processed)}${cell("失败论文", failed)}${cell("待复核字段", pick(counts, "pendingReviewFields", "pendingReview"))}${cell("缺失字段", pick(counts, "missingFields", "missing"))}${cell("冲突字段", pick(counts, "conflictingFields", "conflicting"))}${cell("论文总数", total)}
      </div>
      ${total ? `<div class="ai-progress" role="progressbar" aria-label="提取进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><span style="width:${percent}%"></span></div><p class="ai-muted">已处理 ${num(processed)} / ${num(total)}（${percent}%）${active ? " · 轮询中，状态来自后端真实记录" : ""}</p>` : ""}
      ${pick(detail, "workflowError") ? `<p class="notice error">${esc(textOf(pick(detail, "workflowErrorCode") ? `${pick(detail, "workflowErrorCode")} · ` : "") + textOf(pick(detail, "workflowError")))}</p>` : ""}
      <div class="actions ex-job-actions">
        ${btn("重试失败项", "ex-retry", "clock", "", num(failed) > 0 && !extraction.reviewBusy ? "" : "disabled")}
        ${btn("取消任务", "ex-cancel", "close", "danger", active && !extraction.reviewBusy ? "" : "disabled")}
        ${btn("刷新", "ex-refresh", "", "", extraction.detailLoading || extraction.jobsLoading ? "disabled" : "")}
      </div>` : ""}
  </section>`;
}

function exFieldTable() {
  const fields = exFilteredFields();
  if (extraction.fieldsLoading && !extraction.fields.length) return '<p class="ai-muted">正在读取结构化实验数据…</p>';
  if (extraction.fieldsError) return `<p class="notice error">读取提取结果失败：${esc(extraction.fieldsError)}</p>`;
  if (!extraction.fields.length) return '<p class="ai-muted">当前任务还没有结构化字段。提取完成后会自动出现在这里。</p>';
  if (!fields.length) return '<p class="ai-muted">当前筛选条件下没有字段。</p>';
  const groups = new Map();
  for (const field of fields) {
    const key = `${field.documentId}::${field.experiment}`;
    if (!groups.has(key)) groups.set(key, { paper: field.paper, reportId: field.reportId, experiment: field.experiment, condition: field.condition, fields: [] });
    groups.get(key).fields.push(field);
  }
  const body = [...groups.values()].map(group => `<tbody class="ex-group">
    <tr class="ex-group-row"><th scope="rowgroup" colspan="9"><span class="ex-group-title">${esc(group.paper || group.reportId || "（无题名）")}</span>${group.experiment ? tag(`实验 ${group.experiment}`, "info") : ""}${group.condition ? `<span class="ex-condition">${esc(group.condition)}</span>` : ""}</th></tr>
    ${group.fields.map(field => {
      const selected = field.id === extraction.fieldId;
      const reviewed = exIsReviewed(field);
      return `<tr class="${selected ? "selected" : ""}">
        <td class="ex-col-check"><input type="checkbox" data-ex-pick="${esc(field.id)}" data-focus="ex-pick-${esc(field.id)}" aria-label="选择字段用于导入" ${extraction.selectedFieldIds.has(field.id) ? "checked" : ""} ${reviewed ? "" : "disabled"}></td>
        <td><button type="button" class="cell-action ex-field-button" data-action="ex-select-field" data-id="${esc(field.id)}" data-focus="ex-field-${esc(field.id)}"><span>${esc(field.label || field.key || "（未命名字段）")}</span></button>${field.group ? `<span class="subline">${esc(field.group)}</span>` : ""}</td>
        <td>${exValueCell(field.rawValue, field.rawUnit)}</td>
        <td>${exValueCell(field.normalizedValue, field.normalizedUnit)}</td>
        <td>${exStatusTag(field)}</td>
        <td>${exSourceTag(field)}</td>
        <td>${metaTag(reviewStatusMeta, field.reviewStatus, field.reviewStatus)}</td>
        <td class="ex-col-page">${field.pageNumber == null ? '<span class="ex-missing">—</span>' : `第 ${num(field.pageNumber)} 页`}</td>
        <td class="td-actions"><button type="button" class="btn minimal" data-action="ex-select-field" data-id="${esc(field.id)}">证据与复核</button></td>
      </tr>`;
    }).join("")}
  </tbody>`).join("");
  return `<div class="table-scroll ex-table-scroll"><table class="ex-table">
    <thead><tr>
      <th scope="col" class="ex-col-check"><span class="ai-label">导入</span></th>
      <th scope="col">字段</th><th scope="col">原始值 / 单位</th><th scope="col">规范化值</th>
      <th scope="col">提取状态</th><th scope="col">提取来源</th><th scope="col">复核状态</th><th scope="col">页码</th><th scope="col" aria-label="操作"></th>
    </tr></thead>${body}</table></div>`;
}

function exDrawer() {
  const field = exSelectedField();
  if (!field) return `<aside class="ex-drawer panel"><div class="empty ex-empty">${tile("book", "blue")}<h2>点击左侧任意字段</h2><p>这里会显示该字段的 PDF 物理页码、原文引句高亮、转换公式说明与人工复核操作。</p></div></aside>`;
  const evidence = extraction.evidence.fieldId === field.id ? extraction.evidence : { loading: false, error: null, page: null };
  const pageText = evidence.page ? textOf(pick(evidence.page, "text", "textContent") || "") : "";
  const located = pageText ? locateQuote(pageText, field.quote) : null;
  const href = safeUrl(documentFileUrl(field.documentId, field.pageNumber));
  const busy = extraction.reviewBusy === field.id;
  return `<aside class="ex-drawer panel" aria-label="原文证据与人工复核">
    <header class="ex-drawer-head"><h2>原文证据与人工复核</h2><div class="ai-badges">${exStatusTag(field)}${exSourceTag(field)}${metaTag(reviewStatusMeta, field.reviewStatus, field.reviewStatus)}</div></header>
    <dl class="ai-meta">
      <dt>论文</dt><dd>${esc(field.paper || field.reportId || "—")}</dd>
      <dt>实验</dt><dd>${esc(field.experiment || "—")}${field.condition ? ` · ${esc(field.condition)}` : ""}</dd>
      <dt>字段</dt><dd>${esc(field.label || field.key || "—")}${field.group ? ` · ${esc(field.group)}` : ""}</dd>
      <dt>原始值</dt><dd>${exValueCell(field.rawValue, field.rawUnit)}</dd>
      <dt>规范化值</dt><dd>${exValueCell(field.normalizedValue, field.normalizedUnit)}</dd>
      <dt>PDF 页码</dt><dd>${field.pageNumber == null ? '<span class="ex-missing">未报告</span>' : `第 ${num(field.pageNumber)} 页（物理页码）`}</dd>
    </dl>
    <div class="ex-quote"><span class="ai-label">原文引句</span>${field.quote ? `<blockquote>${esc(field.quote)}</blockquote>` : '<p class="ai-muted">后端未返回可定位引句。</p>'}</div>
    ${field.formula ? `<div class="ex-formula"><span class="ai-label">转换公式说明</span><p>${esc(field.formula)}</p></div>` : ""}
    ${evidence.loading ? '<p class="ai-muted">正在读取该物理页原文…</p>' : ""}
    ${evidence.error ? `<p class="notice error">读取原文页失败：${esc(evidence.error)}</p>` : ""}
    ${located ? `<div class="ai-abstract ex-page-text" data-scroll="ex-page" tabindex="0" aria-label="PDF 物理页原文">${located.html}</div>${located.hasQuote ? (located.located ? tag("已在本页原文中定位引句", "good") : tag("未能在本页原文中定位该引句", "bad")) : ""}` : (evidence.unavailable ? '<p class="ai-muted">该字段没有可定位的页码，无法展示原文页。</p>' : "")}
    <div class="actions ex-drawer-actions">${href ? `<a class="btn soft" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${icon("book", 17)}打开 PDF 原页（第 ${num(field.pageNumber)} 页）</a>` : '<span class="ai-muted">后端未返回可打开的 PDF 原页链接。</span>'}</div>
    <div class="ex-review" data-ex-review="${esc(field.id)}">
      <h3>人工复核</h3>
      <div class="form-grid">
        <label class="field"><span>复核者 <span class="required">*</span></span><input type="text" id="ex-reviewer" data-focus="ex-reviewer" maxlength="60" placeholder="例如 研究员甲" value="${esc(extraction.reviewer)}"></label>
        <label class="field"><span>数值（修改时填写）</span><input type="text" id="ex-draft-value" data-focus="ex-draft-value" value="${esc(extraction.draft.value)}"></label>
        <label class="field"><span>单位（修改时填写）</span><input type="text" id="ex-draft-unit" data-focus="ex-draft-unit" value="${esc(extraction.draft.unit)}"></label>
        <label class="field wide"><span>备注（随复核操作一并保存）</span><textarea id="ex-draft-comment" data-focus="ex-draft-comment" rows="2">${esc(extraction.draft.comment)}</textarea></label>
      </div>
      ${extraction.reviewError ? `<p class="notice error">${esc(extraction.reviewError)}</p>` : ""}
      <div class="actions ex-review-actions">${reviewActions.map(action => `<button type="button" class="btn ${action.key === "accept" ? "primary" : action.key === "reject" || action.key === "conflict" ? "danger" : ""}" data-action="ex-review" data-review-action="${esc(action.key)}" ${busy ? "disabled" : ""}>${esc(action.label)}</button>`).join("")}</div>
      <p class="ai-note">复核结果写回后端复核记录；重跑提取不会覆盖已采纳或已修改的字段。</p>
    </div>
  </aside>`;
}

function extractionMarkup() {
  const reviewed = extraction.fields.filter(exIsReviewed);
  const selected = extraction.selectedFieldIds.size;
  return `${exConfigPanel()}
    ${exStatusBar()}
    <div class="ex-workbench">
      <section class="panel ex-panel ex-main">
        <div class="ai-llm-head"><h2>结构化实验数据</h2>
          <div class="ai-badges">${tag(`字段 ${extraction.fields.length} 个`)}${tag(`已复核 ${reviewed.length} 个`, reviewed.length ? "good" : "")}${tag(`已选 ${selected} 个`)}</div>
        </div>
        <div class="tools ex-tools">
          <div class="search-box">${icon("search", 17)}<input type="search" id="ex-keyword" data-focus="ex-keyword" aria-label="按关键词筛选字段" placeholder="搜索论文、实验、字段、数值或引句" value="${esc(extraction.keyword)}"></div>
          <label class="ex-filter"><span>提取状态</span><select id="ex-status-filter" data-focus="ex-status-filter"><option value="">全部状态</option>${Object.entries(fieldStatusMeta).map(([key, meta]) => `<option value="${esc(key)}" ${key === extraction.statusFilter ? "selected" : ""}>${esc(meta.label)}</option>`).join("")}</select></label>
          <label class="ex-filter"><span>复核状态</span><select id="ex-review-filter" data-focus="ex-review-filter"><option value="">全部复核</option>${Object.entries(reviewStatusMeta).map(([key, meta]) => `<option value="${esc(key)}" ${key === extraction.reviewFilter ? "selected" : ""}>${esc(meta.label)}</option>`).join("")}</select></label>
          <span class="count">${exFilteredFields().length} / ${extraction.fields.length} 个字段</span>
        </div>
        ${exFieldTable()}
        <div class="form-actions ex-bottom-actions">
          <span class="save-hint">${extraction.importMessage ? `已导入：新增 ${num(pick(extraction.importMessage, "imported", "added", "count"))} 条，跳过 ${num(pick(extraction.importMessage, "skipped", "duplicates"))} 条。` : `可导入的已复核字段 ${reviewed.length} 个，已选 ${selected} 个。`}</span>
          <div class="actions">
            ${btn("全选已复核", "ex-select-reviewed", "", "", reviewed.length ? "" : "disabled")}
            ${btn("清空选择", "ex-select-none", "", "", selected ? "" : "disabled")}
            <button type="button" class="btn soft" data-action="ex-import-manual" ${extraction.importBusy || !selected ? "disabled" : ""}>${icon("upload", 17)}${extraction.importBusy ? "正在导入…" : "导入所选已复核字段至人工数据提取表"}</button>
          </div>
        </div>
        ${extraction.importError ? `<p class="notice error">${esc(extraction.importError)}</p>` : ""}
        <div class="ex-export">
          <span class="ai-label">导出当前提取结果</span>
          <div class="actions">${exportFormats.map(format => `<button type="button" class="btn" data-action="ex-export" data-format="${esc(format.key)}" ${extraction.exportBusy || !extraction.fields.length ? "disabled" : ""}>${icon("export", 17)}${esc(format.label)}</button>`).join("")}</div>
          ${extraction.exportError ? `<p class="notice error">${esc(extraction.exportError)}</p>` : ""}
        </div>
      </section>
      ${exDrawer()}
    </div>`;
}

function extractionPage() {
  return `${heading("ai-extraction", "")}<div id="ex-root">${extractionMarkup()}</div>`;
}

function renderExtraction() {
  const root = document.getElementById("ex-root");
  if (!root) return;
  const markup = extractionMarkup();
  if (markup === lastExtractionMarkup) return;
  lastExtractionMarkup = markup;
  p3ApplyRoot(root, markup);
}

function mountExtraction() {
  exLoadDocuments();
  exLoadJobs();
}

/* ======================================================================
 * 多论文对比
 * ==================================================================== */

const comparison = {
  selectedDocIds: new Set(),
  tab: comparisonTabs[0].key,
  useWorkflow: false,
  runBusy: false, runError: null,
  runs: [], runsLoading: false, runsError: null, runId: null,
  detail: null, detailLoading: false, detailError: null,
  valueMode: "raw",
  sortKey: "", sortDir: "desc",
  exportBusy: null, exportError: null,
  timer: null,
  runSeq: 0, runsSeq: 0, detailSeq: 0, exportSeq: 0,
};
let lastComparisonMarkup = null;

function stopComparisonPolling() {
  if (comparison.timer) { clearTimeout(comparison.timer); comparison.timer = null; }
}

function unmountComparison() {
  stopComparisonPolling();
  lastComparisonMarkup = null;
}

function resetComparison() {
  unmountComparison();
  comparison.runSeq++;
  comparison.runsSeq++;
  comparison.detailSeq++;
  comparison.exportSeq++;
  Object.assign(comparison, {
    selectedDocIds: new Set(),
    tab: comparisonTabs[0].key,
    useWorkflow: false,
    runBusy: false, runError: null,
    runs: [], runsLoading: false, runsError: null, runId: null,
    detail: null, detailLoading: false, detailError: null,
    valueMode: "raw",
    sortKey: "", sortDir: "desc",
    exportBusy: null, exportError: null,
  });
}

/* 单元格：一次 (论文 × 指标) 的取值。可比性既可能标在指标上，也可能标在单个单元格上，后者优先。 */
function cmpCell(raw, base = {}) {
  const source = raw && typeof raw === "object" ? raw : {};
  return {
    raw: source,
    documentId: textOf(pick(source, "documentId", "document_id") || base.documentId || ""),
    paper: textOf(pick(source, "paperTitle", "documentTitle", "title") || base.paper || ""),
    filename: textOf(pick(source, "filename") || base.filename || ""),
    reportId: textOf(pick(source, "reportId", "report_id") || base.reportId || ""),
    metricKey: textOf(pick(source, "metricKey", "metric_key", "fieldKey", "key") || base.metricKey || ""),
    metricLabel: textOf(pick(source, "metricLabel", "metric_label", "fieldLabel", "label", "name") || base.metricLabel || ""),
    tab: textOf(pick(source, "tab", "matrix", "category") || base.tab || ""),
    rawValue: pick(source, "rawValue", "raw_value", "value"),
    rawUnit: textOf(pick(source, "rawUnit", "raw_unit", "unit") || ""),
    normalizedValue: pick(source, "normalizedValue", "normalized_value"),
    normalizedUnit: textOf(pick(source, "normalizedUnit", "normalized_unit") || ""),
    status: textOf(pick(source, "extractionStatus", "status", "missingStatus") || ""),
    comparability: textOf(pick(source, "comparability", "comparabilityStatus") || base.comparability || ""),
    comparabilityReason: textOf(pick(source, "comparabilityReason", "reason", "incomparabilityReason") || base.comparabilityReason || ""),
    rankingAllowed: pick(source, "rankingAllowed", "ranking_allowed"),
    pageNumber: pick(source, "pageNumber", "page_number", "page"),
    quote: textOf(pick(source, "quote", "evidenceQuote") || ""),
  };
}

/* 指标列描述：可比性、不可比原因与是否允许排名。 */
function cmpMetric(raw, key = "") {
  const source = raw && typeof raw === "object" ? raw : {};
  const comparability = textOf(pick(source, "comparability", "comparabilityStatus") || "");
  const explicit = pick(source, "rankingAllowed", "ranking_allowed");
  /* 不可比 / 信息不足的指标一律禁止排序排名，即使后端未显式给出 rankingAllowed。 */
  const rankingAllowed = explicit !== false && !["not_comparable", "insufficient_information"].includes(comparability);
  return {
    key: textOf(pick(source, "metricKey", "metric_key", "fieldKey", "key") || key || ""),
    label: textOf(pick(source, "metricLabel", "metric_label", "fieldLabel", "label", "name") || key || "（未命名指标）"),
    tab: textOf(pick(source, "tab", "matrix", "category", "group") || ""),
    rawUnit: textOf(pick(source, "rawUnit", "raw_unit", "unit") || ""),
    normalizedUnit: textOf(pick(source, "normalizedUnit", "normalized_unit", "canonicalUnit") || ""),
    comparability,
    comparabilityReason: textOf(pick(source, "comparabilityReason", "reason", "incomparabilityReason") || ""),
    rankingAllowed,
    globalRankingBlocked: explicit === false,
  };
}

function cmpModel(payload) {
  const source = payload && typeof payload === "object" ? payload : {};
  const descriptors = objectList(source.metrics || source.metricDefinitions);
  const descriptorByKey = new Map(descriptors.map(item => [textOf(pick(item, "metricKey", "metric_key", "fieldKey", "key") || ""), item]).filter(([key]) => key));
  const metricBase = (key) => (descriptorByKey.has(key) ? cmpMetric(descriptorByKey.get(key), key) : {});
  const cells = [];
  for (const item of objectList(source.results || source.cells || source.comparisonResults)) {
    cells.push(cmpCell(item, metricBase(textOf(pick(item, "metricKey", "metric_key", "fieldKey", "key") || ""))));
  }
  const papers = objectList(source.papers || source.documents).map(paper => ({
    documentId: textOf(pick(paper, "documentId", "document_id", "id") || ""),
    paper: textOf(pick(paper, "paperTitle", "documentTitle", "title", "filename") || ""),
    filename: textOf(pick(paper, "filename") || ""),
    reportId: textOf(pick(paper, "reportId", "report_id") || ""),
    raw: paper,
  }));
  for (const paper of objectList(source.papers || source.documents)) {
    const base = {
      documentId: textOf(pick(paper, "documentId", "document_id", "id") || ""),
      paper: textOf(pick(paper, "paperTitle", "documentTitle", "title", "filename") || ""),
      filename: textOf(pick(paper, "filename") || ""),
      reportId: textOf(pick(paper, "reportId", "report_id") || ""),
    };
    for (const metric of objectList(paper.metrics || paper.values || paper.cells)) {
      const key = textOf(pick(metric, "metricKey", "metric_key", "fieldKey", "key") || "");
      const descriptor = descriptorByKey.get(key);
      const nested = descriptor ? cmpMetric(descriptor, key) : { ...base, metricKey: key, metricLabel: textOf(pick(metric, "metricLabel", "metric_label", "fieldLabel", "label", "name") || "") };
      cells.push(cmpCell(metric, { ...base, ...nested }));
    }
  }
  /* 指标顺序：优先后端给出的定义顺序，否则按首次出现顺序。 */
  const metrics = [];
  const seenMetrics = new Set();
  for (const descriptor of descriptors) {
    const metric = cmpMetric(descriptor);
    if (!metric.key || seenMetrics.has(metric.key)) continue;
    seenMetrics.add(metric.key);
    metrics.push(metric);
  }
  for (const cell of cells) {
    if (!cell.metricKey || seenMetrics.has(cell.metricKey)) continue;
    seenMetrics.add(cell.metricKey);
    metrics.push(cmpMetric(cell.raw, cell.metricKey));
  }
  const paperList = [...papers];
  const seenPapers = new Set(papers.map(paper => paper.documentId).filter(Boolean));
  for (const cell of cells) {
    if (!cell.documentId || seenPapers.has(cell.documentId)) continue;
    seenPapers.add(cell.documentId);
    paperList.push({ documentId: cell.documentId, paper: cell.paper, filename: cell.filename, reportId: cell.reportId, raw: null });
  }
  const cellMap = new Map();
  for (const cell of cells) {
    if (!cell.documentId || !cell.metricKey) continue;
    cellMap.set(`${cell.documentId}::${cell.metricKey}`, cell);
  }
  return { metrics, papers: paperList, cellMap, globalRankingAllowed: pick(source, "rankingAllowed", "ranking_allowed") };
}

function cmpVisibleMetrics(model) {
  const categorized = model.metrics.some(metric => metric.tab);
  if (!categorized) return { metrics: model.metrics, categorized: false };
  return { metrics: model.metrics.filter(metric => metric.tab === comparison.tab), categorized: true };
}

function cmpCellValue(cell) {
  if (!cell) return null;
  const value = comparison.valueMode === "normalized" ? cell.normalizedValue : cell.rawValue;
  if (value === undefined || value === null || value === "") return null;
  return value;
}

function cmpCellUnit(cell, metric) {
  if (!cell) return "";
  return comparison.valueMode === "normalized" ? (cell.normalizedUnit || metric.normalizedUnit) : (cell.rawUnit || metric.rawUnit);
}

function cmpSortedPapers(papers, metrics, cellMap, globalRankingAllowed) {
  const metric = metrics.find(item => item.key === comparison.sortKey);
  if (!metric || !metric.rankingAllowed || globalRankingAllowed === false) return papers;
  const direction = comparison.sortDir === "asc" ? 1 : -1;
  return [...papers].sort((left, right) => {
    const a = cmpCellValue(cellMap.get(`${left.documentId}::${metric.key}`));
    const b = cmpCellValue(cellMap.get(`${right.documentId}::${metric.key}`));
    if (a === null && b === null) return 0;
    if (a === null) return 1; /* 缺失值始终排在末尾，不参与排名。 */
    if (b === null) return -1;
    const na = Number(a);
    const nb = Number(b);
    if (Number.isFinite(na) && Number.isFinite(nb)) return (na - nb) * direction;
    return String(a).localeCompare(String(b), "zh-CN") * direction;
  });
}

async function cmpLoadRuns({ silent = false } = {}) {
  const projectId = state.project?.id;
  if (!projectId) return;
  const seq = ++comparison.runsSeq;
  if (!silent) { comparison.runsLoading = true; renderComparison(); }
  try {
    const result = await request(`/api/comparison?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== comparison.runsSeq || state.project?.id !== projectId) return;
    comparison.runs = Array.isArray(result) ? result : objectList(result?.runs);
    comparison.runsError = null;
    if (!comparison.runs.some(run => textOf(pick(run, "runId", "run_id", "id")) === comparison.runId)) {
      const first = comparison.runs[0];
      comparison.runId = first ? textOf(pick(first, "runId", "run_id", "id")) : null;
      comparison.detail = null;
    }
  } catch (error) {
    if (seq !== comparison.runsSeq || state.project?.id !== projectId) return;
    comparison.runsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== comparison.runsSeq || state.project?.id !== projectId) return;
  comparison.runsLoading = false;
  if (comparison.runId) await cmpLoadDetail(comparison.runId, { silent: true });
  else { renderComparison(); scheduleComparisonPolling(); }
}

async function cmpLoadDetail(runId, { silent = false } = {}) {
  const projectId = state.project?.id;
  if (!runId || !projectId) return;
  const seq = ++comparison.detailSeq;
  if (!silent) { comparison.detailLoading = true; renderComparison(); }
  try {
    const detail = await request(`/api/comparison/${encodeURIComponent(runId)}?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== comparison.detailSeq || state.project?.id !== projectId) return;
    if (detail && detail.projectId && detail.projectId !== projectId) {
      comparison.detail = null;
      comparison.detailError = "该对比任务不属于当前项目，已忽略。";
    } else {
      comparison.detail = detail && typeof detail === "object" ? detail : null;
      comparison.detailError = null;
    }
  } catch (error) {
    if (seq !== comparison.detailSeq || state.project?.id !== projectId) return;
    comparison.detailError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== comparison.detailSeq || state.project?.id !== projectId) return;
  comparison.detailLoading = false;
  renderComparison();
  scheduleComparisonPolling();
}

function scheduleComparisonPolling() {
  stopComparisonPolling();
  if (!isComparisonView() || document.hidden || !state.project) return;
  const status = textOf(pick(comparison.detail, "status") || "");
  if (!comparison.runId || (status !== "queued" && status !== "running")) return;
  comparison.timer = setTimeout(() => { comparison.timer = null; cmpLoadDetail(comparison.runId, { silent: true }); }, POLL_INTERVAL);
}

async function cmpRun() {
  if (comparison.runBusy) return;
  const projectId = state.project?.id;
  const documentIds = [...comparison.selectedDocIds];
  if (!projectId) return;
  if (documentIds.length < 2) { comparison.runError = "请至少勾选 2 篇已索引的 PDF 论文再运行对比。"; renderComparison(); return; }
  const seq = ++comparison.runSeq;
  comparison.runBusy = true;
  comparison.runError = null;
  renderComparison();
  let result;
  try {
    result = await request("/api/comparison/run", "POST", {
      projectId,
      requestId: `ui-${crypto.randomUUID()}`,
      documentIds,
      useWorkflow: Boolean(comparison.useWorkflow),
    });
  } catch (error) {
    if (seq !== comparison.runSeq || state.project?.id !== projectId) return;
    comparison.runBusy = false;
    comparison.runError = error.code ? `${error.code} · ${error.message}` : error.message;
    renderComparison();
    return;
  }
  if (seq !== comparison.runSeq || state.project?.id !== projectId) return;
  comparison.runBusy = false;
  const runId = textOf(pick(result, "runId", "run_id", "id") || "");
  if (runId) comparison.runId = runId;
  notify(result?.reused ? "已复用进行中的对比任务，未重复创建。" : "对比任务已启动。");
  await cmpLoadRuns({ silent: true });
}

async function cmpExport(format) {
  if (comparison.exportBusy) return;
  const seq = ++comparison.exportSeq;
  comparison.exportBusy = format;
  comparison.exportError = null;
  renderComparison();
  try {
    await p3Export("comparison", format, { runId: comparison.runId || undefined, tab: comparison.tab, valueMode: comparison.valueMode });
    notify("导出完成。");
  } catch (error) {
    if (seq !== comparison.exportSeq) return;
    comparison.exportError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== comparison.exportSeq) return;
  comparison.exportBusy = null;
  renderComparison();
}

function cmpConfigPanel() {
  const documents = p3IndexedDocuments();
  const valid = new Set(documents.map(document => document.documentId));
  comparison.selectedDocIds = new Set([...comparison.selectedDocIds].filter(id => valid.has(id)));
  const selected = comparison.selectedDocIds.size;
  return `<section class="panel cmp-panel">
    <div class="ai-llm-head"><h2>对比范围</h2>
      <div class="ai-badges">${tag(`已索引 ${documents.length} 篇`)}${tag(`已选 ${selected} 篇`, selected >= 2 ? "good" : "warn")}${comparison.useWorkflow ? tag("经 n8n 工作流执行", "info") : ""}</div>
    </div>
    <p class="ai-note">只对比已索引的 PDF；不可比指标会显式标注原因，且禁止参与排序排名。</p>
    <div class="ex-docs-head">
      <span class="ai-label">参与对比的论文（至少 2 篇）</span>
      <div class="actions">${btn("全选", "cmp-select-all", "", "", documents.length ? "" : "disabled")}${btn("清空选择", "cmp-select-none", "", "", selected ? "" : "disabled")}${btn("刷新文档", "cmp-refresh-docs", "", "", knowledge.docsLoading ? "disabled" : "")}</div>
    </div>
    ${knowledge.docsError ? `<p class="notice error">读取文档列表失败：${esc(knowledge.docsError)}</p>` : ""}
    ${knowledge.docsLoading && !knowledge.documents.length ? '<p class="ai-muted">正在读取项目文档…</p>' : ""}
    ${documents.length ? `<div class="ex-doc-list" data-scroll="cmp-docs">${documents.map(document => `<label class="ex-doc">
        <input type="checkbox" data-cmp-doc="${esc(document.documentId)}" data-focus="cmp-doc-${esc(document.documentId)}" ${comparison.selectedDocIds.has(document.documentId) ? "checked" : ""}>
        <span class="ex-doc-text"><span class="ex-doc-name">${esc(document.filename || "未命名 PDF")}</span><span class="kn-doc-meta">${num(document.pageCount)} 页 · 切片 ${num(document.chunkCount)}</span></span>
      </label>`).join("")}</div>` : (knowledge.docsLoading ? "" : '<p class="ai-muted">当前项目还没有已索引的 PDF，请先到「全文证据」上传并建索引。</p>')}
    <label class="ss-check"><input type="checkbox" id="cmp-workflow" data-focus="cmp-workflow" ${comparison.useWorkflow ? "checked" : ""}><span>通过 n8n 工作流执行（useWorkflow: true）</span></label>
    <div class="form-actions cmp-actions">
      <span class="save-hint">${selected < 2 ? "至少需要 2 篇论文。" : `将对比 ${selected} 篇论文。`}</span>
      <div class="actions"><button type="button" class="btn primary" data-action="cmp-run" ${comparison.runBusy || selected < 2 ? "disabled" : ""}>${icon("compare", 17)}${comparison.runBusy ? "启动中…" : "运行对比"}</button></div>
    </div>
    ${comparison.runError ? `<p class="notice error">${esc(comparison.runError)}</p>` : ""}
  </section>`;
}

function cmpMatrix(model) {
  const { metrics, categorized } = cmpVisibleMetrics(model);
  const papers = cmpSortedPapers(model.papers, metrics, model.cellMap, model.globalRankingAllowed);
  const blocked = metrics.filter(metric => !metric.rankingAllowed);
  const globalBlocked = model.globalRankingAllowed === false;
  const status = textOf(pick(comparison.detail, "status") || "");
  const runs = comparison.runs.map(run => {
    const id = textOf(pick(run, "runId", "run_id", "id"));
    const label = [formattedDate(pick(run, "createdAt", "created_at")) || id, jobStatusMeta[pick(run, "status")]?.label || textOf(pick(run, "status") || "未知")].filter(Boolean).join(" · ");
    return `<option value="${esc(id)}" ${id === comparison.runId ? "selected" : ""}>${esc(label)}</option>`;
  }).join("");
  return `<section class="panel cmp-panel">
    <div class="ai-llm-head"><h2>对比矩阵</h2>
      <div class="ai-badges">${comparison.detail ? metaTag(jobStatusMeta, status, status || "未知") : ""}${tag(`论文 ${papers.length} 篇`)}${tag(`指标 ${metrics.length} 项`)}${globalBlocked ? tag("全局禁止排名", "bad") : ""}</div>
    </div>
    ${comparison.runsError ? `<p class="notice error">读取对比任务列表失败：${esc(comparison.runsError)}</p>` : ""}
    ${comparison.detailError ? `<p class="notice error">读取对比结果失败：${esc(comparison.detailError)}</p>` : ""}
    ${comparison.runs.length ? `<label class="field cmp-run-picker"><span>历史对比任务</span><select id="cmp-run-select" data-focus="cmp-run-select">${runs}</select></label>` : ""}
    ${comparison.runsLoading && !comparison.runs.length ? '<p class="ai-muted">正在读取对比任务…</p>' : ""}
    <div class="tabs cmp-tabs" role="tablist" aria-label="对比矩阵">${comparisonTabs.map(tab => `<button type="button" class="tab ${tab.key === comparison.tab ? "active" : ""}" role="tab" aria-selected="${tab.key === comparison.tab}" data-action="cmp-tab" data-tab="${esc(tab.key)}">${esc(tab.label)}</button>`).join("")}</div>
    <div class="tools cmp-tools">
      <div class="cmp-mode" role="group" aria-label="数值显示方式">
        <button type="button" class="btn ${comparison.valueMode === "raw" ? "primary" : ""}" data-action="cmp-value-mode" data-mode="raw" aria-pressed="${comparison.valueMode === "raw"}">原始值</button>
        <button type="button" class="btn ${comparison.valueMode === "normalized" ? "primary" : ""}" data-action="cmp-value-mode" data-mode="normalized" aria-pressed="${comparison.valueMode === "normalized"}">规范化值</button>
      </div>
      <div class="actions">
        ${exportFormats.map(format => `<button type="button" class="btn" data-action="cmp-export" data-format="${esc(format.key)}" ${comparison.exportBusy || !comparison.detail ? "disabled" : ""}>${icon("export", 17)}${esc(format.label)}</button>`).join("")}
      </div>
    </div>
    ${comparison.exportError ? `<p class="notice error">${esc(comparison.exportError)}</p>` : ""}
    ${!categorized && model.metrics.length ? '<p class="ai-note">后端未按矩阵分类返回指标，以下显示全部指标。</p>' : ""}
    ${globalBlocked ? '<p class="notice error">后端返回 rankingAllowed=false：本次对比禁止对任何指标排序排名，排序控件已禁用。</p>' : ""}
    ${blocked.length ? `<div class="notice cmp-blocked">${icon("warn", 17)}<div><strong>以下 ${blocked.length} 项指标不满足可比条件，已禁止排序排名：</strong><ul>${blocked.map(metric => `<li>${esc(metric.label)}${metric.comparabilityReason ? ` — ${esc(metric.comparabilityReason)}` : ""}</li>`).join("")}</ul></div></div>` : ""}
    ${!comparison.detail && !comparison.detailLoading ? `<div class="empty cmp-empty">${tile("compare", "blue")}<h2>还没有对比结果</h2><p>在上方勾选至少 2 篇已索引论文并运行对比后，这里会显示跨论文的对比矩阵。</p></div>` : ""}
    ${comparison.detailLoading && !comparison.detail ? '<p class="ai-muted">正在读取对比结果…</p>' : ""}
    ${comparison.detail && !papers.length ? '<p class="ai-muted">后端未返回任何论文行。</p>' : ""}
    ${comparison.detail && papers.length && !metrics.length ? '<p class="ai-muted">后端未返回任何指标列。</p>' : ""}
    ${papers.length && metrics.length ? `<div class="cmp-scroll" data-scroll="cmp-matrix" tabindex="0" aria-label="多论文对比矩阵，可横向滚动"><table class="cmp-table">
      <thead><tr><th scope="col" class="cmp-sticky-col">论文</th>${metrics.map(metric => `<th scope="col" class="cmp-metric${metric.rankingAllowed ? "" : " cmp-metric-blocked"}">
        <div class="cmp-metric-head">
          <span class="cmp-metric-label">${esc(metric.label)}</span>
          ${metric.comparability ? metaTag(comparabilityMeta, metric.comparability, metric.comparability) : ""}
        </div>
        ${(comparison.valueMode === "normalized" ? metric.normalizedUnit : metric.rawUnit) ? `<span class="cmp-unit">${esc(comparison.valueMode === "normalized" ? metric.normalizedUnit : metric.rawUnit)}</span>` : ""}
        ${metric.rankingAllowed && !globalBlocked
          ? `<button type="button" class="btn minimal cmp-sort" data-action="cmp-sort" data-key="${esc(metric.key)}" aria-label="按${esc(metric.label)}排序">${icon("sort", 15)}${comparison.sortKey === metric.key ? (comparison.sortDir === "asc" ? "升序" : "降序") : "排序"}</button>`
          : `<span class="cmp-sort-blocked">${icon("warn", 14)}禁止排名${metric.comparabilityReason ? `：${esc(metric.comparabilityReason)}` : ""}</span>`}
      </th>`).join("")}</tr></thead>
      <tbody>${papers.map(paper => `<tr>
        <th scope="row" class="cmp-sticky-col"><span class="cmp-paper">${esc(paper.paper || paper.reportId || "（无题名）")}</span>${paper.reportId ? `<span class="subline">${esc(paper.reportId)}</span>` : ""}${paper.filename ? `<span class="subline">${esc(paper.filename)}</span>` : ""}</th>
        ${metrics.map(metric => `<td class="cmp-cell${metric.rankingAllowed ? "" : " cmp-cell-blocked"}">${cmpCellHtml(model.cellMap.get(`${paper.documentId}::${metric.key}`), metric)}</td>`).join("")}
      </tr>`).join("")}</tbody>
    </table></div>
    <p class="ai-note">点击带下划线的数值可打开对应 PDF 物理页并定位原文引句；灰色「未报告」表示后端确认该值缺失，绝不以 0 代替。</p>` : ""}
  </section>`;
}

function cmpCellHtml(cell, metric) {
  const value = cmpCellValue(cell);
  const status = cell?.status || "";
  const blocked = !metric.rankingAllowed || ["not_comparable", "insufficient_information"].includes(cell?.comparability || "");
  const reason = cell?.comparabilityReason || metric.comparabilityReason || "";
  const badges = `${status && status !== "reported" ? metaTag(fieldStatusMeta, status, status) : ""}${cell?.comparability && cell.comparability !== "comparable" ? metaTag(comparabilityMeta, cell.comparability, cell.comparability) : ""}`;
  const note = blocked && reason ? `<span class="cmp-reason">${esc(reason)}</span>` : "";
  if (value === null) return `<span class="cmp-missing">未报告</span>${badges}${note}`;
  const unit = cmpCellUnit(cell, metric);
  const page = Number(cell?.pageNumber);
  const locatable = Boolean(cell?.documentId) && Number.isInteger(page) && page > 0;
  const text = `${esc(String(value))}${unit ? `<span class="cmp-unit">${esc(unit)}</span>` : ""}`;
  const body = locatable
    ? `<button type="button" class="cmp-value" data-action="cmp-open-cell" data-doc="${esc(cell.documentId)}" data-page="${page}" data-quote="${esc(cell.quote || "")}" data-filename="${esc(cell.filename || "")}" aria-label="查看该数值在 PDF 第 ${page} 页的原文">${text}</button>`
    : `<span class="cmp-value-static">${text}</span>`;
  return `${body}${badges}${note}`;
}

function comparisonMarkup() {
  const model = cmpModel(comparison.detail);
  return `${cmpConfigPanel()}${cmpMatrix(model)}`;
}

function comparisonPage() {
  return `${heading("paper-comparison", "")}<div id="cmp-root">${comparisonMarkup()}</div>`;
}

function renderComparison() {
  const root = document.getElementById("cmp-root");
  if (!root) return;
  const markup = comparisonMarkup();
  if (markup === lastComparisonMarkup) return;
  lastComparisonMarkup = markup;
  p3ApplyRoot(root, markup);
}

function mountComparison() {
  exLoadDocuments();
  cmpLoadRuns();
}

/* ======================================================================
 * 研究证据分析
 * ==================================================================== */

const evidenceAnalysis = {
  fields: [], fieldsLoading: false, fieldsError: null,
  payload: null,
  runs: [], runsError: null, runId: null,
  detail: null, detailLoading: false, detailError: null,
  fieldsSeq: 0, runsSeq: 0, detailSeq: 0,
};
let lastEvidenceMarkup = null;

function unmountEvidenceAnalysis() {
  lastEvidenceMarkup = null;
}

function resetEvidenceAnalysis() {
  unmountEvidenceAnalysis();
  evidenceAnalysis.fieldsSeq++;
  evidenceAnalysis.runsSeq++;
  evidenceAnalysis.detailSeq++;
  Object.assign(evidenceAnalysis, {
    fields: [], fieldsLoading: false, fieldsError: null, payload: null,
    runs: [], runsError: null, runId: null,
    detail: null, detailLoading: false, detailError: null,
  });
}

async function eaLoad() {
  const projectId = state.project?.id;
  if (!projectId) return;
  const fieldsSeq = ++evidenceAnalysis.fieldsSeq;
  evidenceAnalysis.fieldsLoading = true;
  renderEvidenceAnalysis();
  try {
    const result = await request(`/api/extraction/results?projectId=${encodeURIComponent(projectId)}`);
    if (fieldsSeq !== evidenceAnalysis.fieldsSeq || state.project?.id !== projectId) return;
    evidenceAnalysis.payload = result && typeof result === "object" ? result : null;
    evidenceAnalysis.fields = exFlattenFields(result).filter(field => field.id);
    evidenceAnalysis.fieldsError = null;
  } catch (error) {
    if (fieldsSeq !== evidenceAnalysis.fieldsSeq || state.project?.id !== projectId) return;
    evidenceAnalysis.fields = [];
    evidenceAnalysis.payload = null;
    evidenceAnalysis.fieldsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (fieldsSeq !== evidenceAnalysis.fieldsSeq || state.project?.id !== projectId) return;
  evidenceAnalysis.fieldsLoading = false;
  renderEvidenceAnalysis();
  const runsSeq = ++evidenceAnalysis.runsSeq;
  try {
    const result = await request(`/api/comparison?projectId=${encodeURIComponent(projectId)}`);
    if (runsSeq !== evidenceAnalysis.runsSeq || state.project?.id !== projectId) return;
    evidenceAnalysis.runs = Array.isArray(result) ? result : objectList(result?.runs);
    evidenceAnalysis.runsError = null;
    const first = evidenceAnalysis.runs[0];
    evidenceAnalysis.runId = first ? textOf(pick(first, "runId", "run_id", "id")) : null;
  } catch (error) {
    if (runsSeq !== evidenceAnalysis.runsSeq || state.project?.id !== projectId) return;
    evidenceAnalysis.runs = [];
    evidenceAnalysis.runId = null;
    evidenceAnalysis.runsError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (runsSeq !== evidenceAnalysis.runsSeq || state.project?.id !== projectId) return;
  if (evidenceAnalysis.runId) await eaLoadDetail(evidenceAnalysis.runId);
  else renderEvidenceAnalysis();
}

async function eaLoadDetail(runId) {
  const projectId = state.project?.id;
  if (!runId || !projectId) return;
  const seq = ++evidenceAnalysis.detailSeq;
  evidenceAnalysis.detailLoading = true;
  renderEvidenceAnalysis();
  try {
    const detail = await request(`/api/comparison/${encodeURIComponent(runId)}?projectId=${encodeURIComponent(projectId)}`);
    if (seq !== evidenceAnalysis.detailSeq || state.project?.id !== projectId) return;
    evidenceAnalysis.detail = detail && typeof detail === "object" ? detail : null;
    evidenceAnalysis.detailError = null;
  } catch (error) {
    if (seq !== evidenceAnalysis.detailSeq || state.project?.id !== projectId) return;
    evidenceAnalysis.detail = null;
    evidenceAnalysis.detailError = error.code ? `${error.code} · ${error.message}` : error.message;
  }
  if (seq !== evidenceAnalysis.detailSeq || state.project?.id !== projectId) return;
  evidenceAnalysis.detailLoading = false;
  renderEvidenceAnalysis();
}

function eaCountBy(items, getter) {
  const counts = new Map();
  for (const item of items) {
    const name = textOf(getter(item)).trim();
    if (!name) continue;
    counts.set(name, (counts.get(name) || 0) + 1);
  }
  return [...counts.entries()].map(([name, value]) => ({ name, value })).sort((left, right) => right.value - left.value || left.name.localeCompare(right.name, "zh-CN"));
}

function eaPapers() {
  const detail = evidenceAnalysis.detail;
  const list = objectList(detail?.papers || detail?.documents);
  if (list.length) return list;
  /* 后端未返回论文级描述时，退回提取结果里的文档集合（仅提供题名与文档 ID）。 */
  const seen = new Map();
  for (const field of evidenceAnalysis.fields) {
    if (!field.documentId || seen.has(field.documentId)) continue;
    seen.set(field.documentId, { documentId: field.documentId, paperTitle: field.paper, filename: field.paper, reportId: field.reportId });
  }
  return [...seen.values()];
}

function eaDistribution(source, key) {
  const payload = source && typeof source === "object" ? source : {};
  const container = payload.distributions && typeof payload.distributions === "object" ? payload.distributions : payload;
  const rows = objectList(container[key]);
  if (!rows.length) return null;
  return rows.map(row => ({ name: textOf(pick(row, "name", "label", "key") || ""), value: num(pick(row, "count", "value", "papers")) })).filter(row => row.name);
}

function eaBars(rows, emptyText) {
  if (!rows || !rows.length) return `<p class="ai-muted">${esc(emptyText)}</p>`;
  const max = Math.max(1, ...rows.map(row => row.value));
  return `<ul class="ea-bars">${rows.map(row => `<li class="ea-bar">
    <span class="ea-bar-name">${esc(row.name)}</span>
    <span class="ea-bar-track"><i style="width:${Math.max(2, Math.round((row.value / max) * 100))}%"></i></span>
    <span class="ea-bar-value">${num(row.value)}</span>
  </li>`).join("")}</ul>`;
}

function eaCoverage(paper) {
  const container = pick(paper, "coverage", "evidenceCoverage", "validationCoverage");
  return evidenceCoverageAxes.map(axis => {
    const value = container && typeof container === "object" ? pick(container, axis.key) : pick(paper, axis.key);
    if (value === undefined || value === null || value === "") return "unknown";
    if (typeof value === "boolean") return value ? "yes" : "no";
    const text = textOf(value).trim().toLowerCase();
    if (["true", "yes", "1", "covered", "已覆盖", "有"].includes(text)) return "yes";
    if (["false", "no", "0", "not_covered", "未覆盖", "无"].includes(text)) return "no";
    return "unknown";
  });
}

function eaCoverageMatrix(papers) {
  if (!papers.length) return '<p class="ai-muted">后端未返回论文级证据覆盖信息。</p>';
  return `<div class="cmp-scroll ea-scroll" data-scroll="ea-coverage" tabindex="0" aria-label="研究证据覆盖矩阵，可横向滚动"><table class="cmp-table ea-matrix">
    <thead><tr><th scope="col" class="cmp-sticky-col">论文</th>${evidenceCoverageAxes.map(axis => `<th scope="col">${esc(axis.label)}</th>`).join("")}</tr></thead>
    <tbody>${papers.map(paper => {
      const states = eaCoverage(paper);
      return `<tr><th scope="row" class="cmp-sticky-col"><span class="cmp-paper">${esc(textOf(pick(paper, "paperTitle", "documentTitle", "title", "filename") || pick(paper, "reportId", "report_id") || "（无题名）"))}</span></th>
        ${states.map(state => `<td class="ea-cover ea-cover-${state}">${state === "yes" ? "已覆盖" : state === "no" ? "未覆盖" : "后端未返回"}</td>`).join("")}</tr>`;
    }).join("")}</tbody>
  </table></div>
  <p class="ai-note">「后端未返回」不等于未覆盖；只有后端明确给出布尔或枚举值时才标记已覆盖 / 未覆盖。</p>`;
}

function eaHeatmap(papers, fields) {
  const validationOf = new Map(papers.map(paper => [textOf(pick(paper, "documentId", "document_id", "id") || ""), textOf(pick(paper, "validation", "validationMethod", "validationType", "experimentType") || "")]));
  const rows = [...new Set(fields.map(field => validationOf.get(field.documentId) || ""))].filter(Boolean);
  const groups = [...new Set(fields.map(field => field.group || field.label || field.key).filter(Boolean))];
  if (!rows.length || !groups.length) return '<p class="ai-muted">需要后端同时返回论文验证方式与字段分组，才能绘制验证方式 × 字段完整性热力图。</p>';
  const cell = (row, group) => {
    const scoped = fields.filter(field => (validationOf.get(field.documentId) || "") === row && (field.group || field.label || field.key) === group);
    const reported = scoped.filter(field => field.status === "reported").length;
    return { total: scoped.length, reported };
  };
  return `<div class="cmp-scroll ea-scroll" data-scroll="ea-heatmap" tabindex="0" aria-label="验证方式与字段完整性热力图，可横向滚动"><table class="cmp-table ea-heatmap">
    <thead><tr><th scope="col" class="cmp-sticky-col">验证方式</th>${groups.map(group => `<th scope="col">${esc(group)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row => `<tr><th scope="row" class="cmp-sticky-col"><span class="cmp-paper">${esc(row)}</span></th>
      ${groups.map(group => {
        const { total, reported } = cell(row, group);
        if (!total) return '<td class="ea-heat ea-heat-none">—</td>';
        const ratio = Math.round((reported / total) * 100);
        const level = ratio >= 90 ? 4 : ratio >= 60 ? 3 : ratio >= 30 ? 2 : 1;
        return `<td class="ea-heat ea-heat-${level}"><span class="ea-heat-value">${ratio}%</span><span class="ea-heat-meta">${reported}/${total}</span></td>`;
      }).join("")}</tr>`).join("")}</tbody>
  </table></div>
  <p class="ai-note">单元格为「已报告字段数 / 该组字段总数」，仅统计 extractionStatus=reported 的字段。</p>`;
}

function eaLayerList(items, renderItem) {
  const list = objectList(items);
  if (!list.length) return '<p class="ai-muted">后端未返回该层内容。</p>';
  return `<ul class="ea-list">${list.map(renderItem).join("")}</ul>`;
}

function eaLayers() {
  const detail = evidenceAnalysis.detail || {};
  const payload = evidenceAnalysis.payload || {};
  const limitations = objectList(detail.limitations || payload.limitations);
  const observations = objectList(detail.observations || payload.observations);
  const hypotheses = objectList(detail.hypotheses || payload.hypotheses);
  return `<section class="panel ea-panel">
    <div class="ai-llm-head"><h2>证据分层</h2><div class="ai-badges">${tag(`A ${limitations.length}`)}${tag(`B ${observations.length}`)}${tag(`C ${hypotheses.length}`)}</div></div>
    <div class="ea-layer">
      <h3>A · 作者明确写出的局限${tag("原文可回溯", "good")}</h3>
      <p class="ai-note">仅列出论文作者在正文中明确声明的局限，每条都必须能打开对应 PDF 物理页。</p>
      ${eaLayerList(limitations, item => {
        const documentId = textOf(pick(item, "documentId", "document_id") || "");
        const page = Number(pick(item, "pageNumber", "page_number", "page"));
        const quote = textOf(pick(item, "quote", "evidenceQuote") || "");
        const locatable = Boolean(documentId) && Number.isInteger(page) && page > 0;
        return `<li class="ea-item"><p class="ea-text">${esc(textOf(pick(item, "text", "limitation", "content") || "（后端未返回文本）"))}</p>
          ${quote ? `<blockquote class="kn-quote">${esc(quote)}</blockquote>` : ""}
          <div class="ai-badges">${tag(textOf(pick(item, "paperTitle", "title", "filename") || "（无题名）"))}${locatable ? tag(`第 ${page} 页`) : tag("无页码", "warn")}</div>
          ${locatable ? `<div class="actions"><button type="button" class="btn soft" data-action="ea-open-page" data-doc="${esc(documentId)}" data-page="${page}" data-quote="${esc(quote)}" data-filename="${esc(textOf(pick(item, "filename") || ""))}">${icon("book", 17)}打开原文页</button></div>` : ""}
        </li>`;
      })}
    </div>
    <div class="ea-layer">
      <h3>B · 当前所选文献的证据观察${tag("仅代表当前所选文献", "warn")}</h3>
      <p class="notice">以下观察只汇总当前项目已提取与已对比的文献，不代表该领域的总体结论。</p>
      ${eaLayerList(observations, item => `<li class="ea-item"><p class="ea-text">${esc(textOf(pick(item, "text", "observation", "content") || "（后端未返回文本）"))}</p>
        ${Array.isArray(item.evidenceRefs) && item.evidenceRefs.length ? `<div class="ai-badges">${item.evidenceRefs.map(ref => tag(textOf(ref))).join("")}</div>` : ""}</li>`)}
    </div>
    <div class="ea-layer">
      <h3>C · AI 提出的待验证研究假设${tag("待验证假设", "info")}</h3>
      <p class="notice">以下假设由模型提出，尚未经过实验或外部数据验证，不能作为结论引用。</p>
      ${eaLayerList(hypotheses, item => `<li class="ea-item"><p class="ea-text">${esc(textOf(pick(item, "text", "hypothesis", "content") || "（后端未返回文本）"))}</p>
        <div class="ai-badges">${tag("待验证", "warn")}${pick(item, "basis") ? tag(`依据：${textOf(pick(item, "basis"))}`) : ""}${pick(item, "status") ? tag(textOf(pick(item, "status"))) : ""}</div></li>`)}
    </div>
  </section>`;
}

function evidenceAnalysisMarkup() {
  const detail = evidenceAnalysis.detail;
  const papers = eaPapers();
  const hasData = Boolean(detail) || evidenceAnalysis.fields.length > 0;
  if (evidenceAnalysis.fieldsLoading && !hasData) return '<section class="panel ea-panel"><p class="ai-muted">正在读取本项目的提取与对比结果…</p></section>';
  if (!hasData) {
    return `<section class="panel ea-panel"><div class="empty ea-empty">${tile("layers", "green")}<h2>当前项目还没有可分析的证据</h2><p>研究证据分析只使用真实的提取与对比结果。先在「AI 数据提取」中完成一次提取，或在「多论文对比」中运行一次对比，再回到这里查看分布图与证据分层。</p>
      <div class="actions"><button type="button" class="btn primary" data-action="ea-goto-extraction">${icon("extract", 17)}前往 AI 数据提取</button><button type="button" class="btn soft" data-action="ea-goto-comparison">${icon("compare", 17)}前往多论文对比</button><button type="button" class="btn" data-action="ea-refresh">${icon("clock", 17)}重新读取</button></div></div>
      ${evidenceAnalysis.fieldsError ? `<p class="notice error">读取提取结果失败：${esc(evidenceAnalysis.fieldsError)}</p>` : ""}
      ${evidenceAnalysis.runsError ? `<p class="notice error">读取对比任务失败：${esc(evidenceAnalysis.runsError)}</p>` : ""}
    </section>`;
  }
  const methods = eaDistribution(detail, "methods") || eaCountBy(papers, paper => pick(paper, "method", "researchMethod", "methodLabel", "model", "algorithm"));
  const sensors = eaDistribution(detail, "sensorTypes") || eaCountBy(papers, paper => pick(paper, "sensorType", "sensor", "sensorLabel", "deviceType"));
  const years = eaDistribution(detail, "years") || eaCountBy(papers, paper => pick(paper, "year", "publicationYear", "publishedYear"));
  return `${evidenceAnalysis.fieldsError ? `<section class="panel ea-panel"><p class="notice error">读取提取结果失败：${esc(evidenceAnalysis.fieldsError)}</p></section>` : ""}
    ${evidenceAnalysis.detailError ? `<section class="panel ea-panel"><p class="notice error">读取对比结果失败：${esc(evidenceAnalysis.detailError)}</p></section>` : ""}
    <section class="panel ea-panel">
      <div class="ai-llm-head"><h2>分布概览</h2>
        <div class="ai-badges">${tag(`论文 ${papers.length} 篇`)}${tag(`字段 ${evidenceAnalysis.fields.length} 个`)}${evidenceAnalysis.detailLoading ? tag("读取中…") : ""}<button type="button" class="btn minimal" data-action="ea-refresh">${icon("clock", 15)}刷新</button></div>
      </div>
      <div class="ea-charts">
        <div class="ea-chart"><h3>研究方法分布</h3>${eaBars(methods, "后端未返回研究方法字段。")}</div>
        <div class="ea-chart"><h3>传感器类型分布</h3>${eaBars(sensors, "后端未返回传感器类型字段。")}</div>
        <div class="ea-chart"><h3>年份分布</h3>${eaBars(years, "后端未返回发表年份字段。")}</div>
      </div>
    </section>
    <section class="panel ea-panel"><h2>研究验证方式 × 字段完整性</h2>${eaHeatmap(papers, evidenceAnalysis.fields)}</section>
    <section class="panel ea-panel"><h2>研究证据覆盖矩阵</h2>${eaCoverageMatrix(papers)}</section>
    ${eaLayers()}`;
}

function evidenceAnalysisPage() {
  return `${heading("evidence-analysis", "")}<div id="ea-root">${evidenceAnalysisMarkup()}</div>`;
}

function renderEvidenceAnalysis() {
  const root = document.getElementById("ea-root");
  if (!root) return;
  const markup = evidenceAnalysisMarkup();
  if (markup === lastEvidenceMarkup) return;
  lastEvidenceMarkup = markup;
  p3ApplyRoot(root, markup);
}

function mountEvidenceAnalysis() {
  eaLoad();
}

function renderActive() {
  if (state.view === "workflow") renderWorkflow();
  else if (state.view === "ai-screening") renderScreening();
  else if (state.view === "smart-search") renderSmartSearch();
  else if (state.view === "knowledge") renderKnowledge();
  else if (state.view === "ai-extraction") renderExtraction();
  else if (state.view === "paper-comparison") renderComparison();
  else if (state.view === "evidence-analysis") renderEvidenceAnalysis();
}


function render() {
  unmountScreening();
  unmountKnowledge();
  unmountExtraction();
  unmountComparison();
  unmountEvidenceAnalysis();
  unmountP4();
  const { view } = state;
  const main = view === "plan" ? planPage() : view === "overview" ? overview() : view === "ai-screening" ? screeningPage() : view === "workflow" ? workflowPage() : view === "smart-search" ? smartSearchPage() : view === "knowledge" ? knowledgePage() : view === "ai-extraction" ? extractionPage() : view === "paper-comparison" ? comparisonPage() : view === "evidence-analysis" ? evidenceAnalysisPage() : recordPage(view);
  app.innerHTML = `<div class="layout">${sidebar()}<button class="menu-backdrop" type="button" data-action="close-menu" aria-label="关闭导航"></button><main class="main">${topbar()}<div class="content" id="main-content">${main}</div></main></div>`;
  if (view === "meta") updateRunnerStatus();
  if (view === "ai-screening" || view === "workflow") mountScreening();
  if (view === "smart-search") mountSmartSearch();
  if (view === "knowledge") mountKnowledge();
  if (view === "ai-extraction") mountExtraction();
  if (view === "paper-comparison") mountComparison();
  if (view === "evidence-analysis") mountEvidenceAnalysis();
  if (view === "screening" && !knowledge.docsLoaded && !knowledge.docsLoading) loadDocuments();
  /* 台账页可能没有 #p4-root（recordPage 兜底分支）；有则挂载 P4 面板。 */
  if (view === "screening" && document.getElementById("p4-root")) { p4MountScreening(); renderP4Screening(); }
}

let modalSubmit;
/* 按 ESC 关闭弹窗时同步清理状态，避免下次渲染时意外重新弹出或残留上一页数据。 */
dialog.addEventListener("close", () => {
  if (preflight.open) {
    preflight.open = false;
    preflight.starting = false;
    preflight.loading = false;
  }
  if (pagePreview.open) closePagePreview();
  if (knowledge.linkRowId) closeLinkDialog();
  if (extraction.liveDialog.open) extraction.liveDialog = { open: false, confirmed: false, error: null };
  if (p4.jobDialogOpen) closeP4JobDialog();
});
function showDialog(title, body, { submit, submitLabel = "保存", left = "" } = {}) {
  modalSubmit = submit;
  dialog.innerHTML = `<form id="dialog-form"><header class="dialog-top"><h2 id="dialog-title">${esc(title)}</h2>${btn("", "close-dialog", "close", "square", 'aria-label="关闭"')}</header><div class="dialog-body">${body}<p class="notice error" id="dialog-error" hidden></p></div>
    <footer class="dialog-bottom">${left}<div class="actions">${btn(submit ? "取消" : "关闭", "close-dialog")}${submit ? `<button class="btn primary" type="submit">${esc(submitLabel)}</button>` : ""}</div></footer></form>`;
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
}

function showFormError(error) {
  const message = document.getElementById("dialog-error");
  message.hidden = false;
  message.textContent = error.message;
  message.scrollIntoView({ block: "nearest" });
}

function nextId(rows, key, prefix) {
  const number = rows.reduce((largest,row) => {
    const found = row[key]?.match(new RegExp(`^${prefix}(\\d+)$`));
    return found ? Math.max(largest, Number(found[1])) : largest;
  }, 0);
  return `${prefix}${String(number + 1).padStart(4, "0")}`;
}

function validateRecord(key, row, existing) {
  if (key === "screening") {
    if (existing.some(item => item.reportId === row.reportId)) throw new Error("同一项目内报告 ID 须唯一。");
    if (row.fullDecision === "纳入" && !row.studyId) throw new Error("全文纳入时请填写研究 ID。");
    if (row.fullDecision === "排除" && !row.reason) throw new Error("请记录全文排除理由。");
  }
  if (key === "searches" && existing.some(item => item.batchId === row.batchId)) throw new Error("检索批次 ID 已存在。");
  if (key === "extractions" && row.verified === "已复核" && (!row.source || !row.reviewer)) throw new Error("标记已复核时请填写原文位置和复核者。");
  if (key === "meta" && (!(Number(row.sei) > 0) || existing.some(item => item.study_id === row.study_id && item.analysis_id === row.analysis_id))) {
    throw new Error("标准误须大于零，同一分析组内研究 ID 须唯一。");
  }
}

function editor(key, current = null, initial = {}) {
  const config = tables[key];
  const openedProjectId = state.project.id;
  const openedRevision = state.project.revision;
  const defaults = key === "screening" ? { reportId: nextId(state.project.screening, "reportId", "R") } : key === "searches" ? { batchId: nextId(state.project.searches, "batchId", "B") } : key === "meta" ? { verified: "no", analysis_id: state.analysis?.group } : {};
  const values = { ...defaults, ...initial, ...current };
  showDialog(current ? `编辑${config.singular}` : config.add, `<div class="form-grid">${config.fields.map(field => fieldHtml(field, values[field.key])).join("")}</div>`, {
    submit: async data => {
      const record = { ...data, id: current?.id || crypto.randomUUID() };
      const existing = state.project[key];
      validateRecord(key, record, existing.filter(row => row.id !== record.id));
      const rows = current ? existing.map(row => row.id === record.id ? record : row) : [...existing, record];
      await save({ [key]: rows }, "已保存到本机", openedRevision, openedProjectId);
      dialog.close();
      if (key !== state.view) setView(key);
      else render();
    },
    left: current ? btn("删除记录", "delete-record", "", "danger", `data-key="${key}" data-id="${esc(current.id)}"`) : "",
  });
}

function entries(form) {
  return Object.fromEntries([...new FormData(form)].map(([key, value]) => [key, typeof value === "string" ? value.trim() : value]));
}

function filenameFor(suffix) {
  return `${state.project.title.replace(/[\\/:*?"<>|]/g, "_")}-${suffix}`;
}

function download(contents, filename, type) {
  const objectUrl = URL.createObjectURL(new Blob([contents], { type }));
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

function csvExport(key) {
  const map = key === "meta" ? metaColumns.map(column => [column,column]) : [
    ["reportId", "report_id"], ["studyId", "study_id"], ["title", "title"], ["abstractText", "abstract"], ["identifier", "doi_or_url"],
    ["year", "year"], ["batch", "source_batch"], ["retrieval", "full_text_status"], ["abstract1", "abstract_reviewer_1"], ["abstract2", "abstract_reviewer_2"],
    ["abstractDecision", "abstract_decision"], ["full1", "full_text_reviewer_1"], ["full2", "full_text_reviewer_2"], ["fullDecision", "full_text_decision"], ["reason", "exclusion_reason"], ["notes", "notes"],
  ];
  const numericCols = key === "meta" ? new Set(["yi", "sei"]) : new Set();
  const safeCell = (name, value) => {
    const text = String(value ?? "");
    const protectedText = !numericCols.has(name) && /^[=+\-@\t\r]/.test(text) ? "'" + text : text;
    return `"${protectedText.replaceAll('"', '""')}"`;
  };
  const quoted = value => `"${String(value ?? "").replaceAll('"', '""')}"`;
  const content = [map.map(([, label]) => quoted(label)).join(","), ...state.project[key].map(row => map.map(([name]) => safeCell(name, row[name])).join(","))].join("\r\n");
  download("\uFEFF" + content, filenameFor(`${tables[key].singular}.csv`), "text/csv;charset=utf-8");
}

function parseCsv(text) {
  const rows = [];
  let row = [], cell = "", quoted = false, closed = false;
  const finishCell = () => { row.push(cell); cell = ""; closed = false; };
  const finishRow = () => { finishCell(); if (row.some(value => value.trim())) rows.push(row); row = []; };
  for (let index = 0; index < text.length; index++) {
    const character = text[index];
    if (quoted) {
      if (character !== '"') cell += character;
      else if (text[index + 1] === '"') { cell += '"'; index++; }
      else { quoted = false; closed = true; }
    } else if (character === ",") finishCell();
    else if (character === "\n" || character === "\r") {
      finishRow();
      if (character === "\r" && text[index + 1] === "\n") index++;
    } else if (character === '"' && !cell && !closed) quoted = true;
    else if (character === '"' || closed) throw new Error("CSV 引号或分隔符格式错误。");
    else cell += character;
  }
  if (quoted) throw new Error("CSV 有未闭合的引号。");
  if (row.length || cell || closed) finishRow();
  return rows;
}

function parseRis(text) {
  const parsed = [];
  let entry = {}, fieldName = "";
  const finish = () => {
    const title = entry.TI || entry.T1 || entry.CT;
    if (title) parsed.push({ title, identifier: entry.DO || entry.UR || "", year: (entry.PY || entry.Y1 || entry.DA || "").match(/\b\d{4}\b/)?.[0] || "", abstractText: entry.AB || entry.N2 || "" });
    entry = {};
    fieldName = "";
  };
  for (const line of text.split(/\r\n?|\n/)) {
    const match = line.match(/^([A-Z][A-Z0-9])\s{1,3}-\s?(.*)$/);
    if (match) {
      const [,tag,value] = match;
      if (tag === "TY" || tag === "ER") finish();
      else { fieldName = tag; entry[tag] = value.trim(); }
    } else if (fieldName && /^\s+\S/.test(line)) entry[fieldName] += ` ${line.trim()}`;
  }
  finish();
  return parsed;
}

function doiKey(identifier = "") {
  return identifier.trim().toLowerCase().match(/10\.\d{4,9}\/[^\s?#]+/)?.[0] || "";
}

function referenceKey(row) {
  return `${(row.title || "").normalize("NFKC").trim().toLowerCase().replace(/\s+/g, " ")}|${row.year || ""}`;
}

async function importRis(data) {
  const input = await readFile(data.file);
  const records = parseRis(input);
  if (!records.length) throw new Error("RIS 文件中没有找到带标题的文献。");
  const rows = state.project.screening.map(row => ({ ...row }));
  const byDoi = new Map(), byTitle = new Map(), withoutDoi = new Map();
  const index = row => {
    const doi = doiKey(row.identifier);
    if (doi) byDoi.set(doi, row);
    else withoutDoi.set(referenceKey(row), row);
    byTitle.set(referenceKey(row), row);
  };
  rows.forEach(index);
  const start = Number(nextId(rows, "reportId", "R").slice(1));
  let added = 0;
  let duplicates = 0;
  for (const record of records) {
    const doi = doiKey(record.identifier);
    const title = referenceKey(record);
    const existing = doi ? byDoi.get(doi) || withoutDoi.get(title) : byTitle.get(title);
    if (existing) {
      const batches = new Set((existing.batch || "").split(/\s*,\s*/).filter(Boolean));
      if (data.batch) batches.add(data.batch);
      existing.batch = [...batches].join(", ");
      existing.abstractText ||= record.abstractText;
      existing.identifier ||= record.identifier;
      if (doi) { withoutDoi.delete(title); index(existing); }
      duplicates++;
      continue;
    }
    const row = { ...record, batch: data.batch, id: crypto.randomUUID(), reportId: `R${String(start + added).padStart(4, "0")}` };
    rows.push(row);
    index(row);
    added++;
  }
  await save({ screening: rows }, `导入 ${added} 条报告，合并 ${duplicates} 条重复记录。`);
}

async function readFile(file) {
  if (!file || !file.size) throw new Error("请选择包含数据的文件。");
  if (file.size > 12 * 1024 * 1024) throw new Error("文件超过 12 MB，请拆分后导入。");
  return (await file.text()).replace(/^\uFEFF/, "");
}

async function importMeta(data) {
  const [headers, ...items] = parseCsv(await readFile(data.file));
  if (!headers?.length || !items.length) throw new Error("CSV 需要表头和至少一行分析数据。");
  const labels = headers.map(value => value.trim());
  if (new Set(labels).size !== labels.length || metaColumns.some(column => !labels.includes(column))) throw new Error(`CSV 需保留这些唯一列名\n${metaColumns.join(", ")}`);
  const rows = [...state.project.meta];
  const keys = new Set(rows.map(row => JSON.stringify([row.analysis_id, row.study_id])));
  for (const [index, record] of items.entries()) {
    if (record.length !== labels.length) throw new Error(`第 ${index + 2} 条记录的列数与表头不符。`);
    const row = Object.fromEntries(metaColumns.map(key => [key, record[labels.indexOf(key)].trim()]));
    const unique = JSON.stringify([row.analysis_id, row.study_id]);
    if (!row.analysis_id || !row.study_id || keys.has(unique)) throw new Error(`第 ${index + 2} 条记录缺少分析组或研究 ID，或与现有记录重复。`);
    row.measure = row.measure.toUpperCase();
    row.verified = row.verified.toLowerCase();
    keys.add(unique);
    rows.push({ ...row, id: crypto.randomUUID() });
  }
  await save({ meta: rows }, `已导入 ${items.length} 条效应量。`);
}

function importDialog(kind) {
  const ris = kind === "ris";
  const batches = state.project.searches.map(row => [row.batchId, `${row.batchId} · ${row.database}`]);
  const text = ris ? "支持数据库或 Zotero 导出的 RIS。先按 DOI 去重，缺少 DOI 时比对标题和年份。" : "使用工作台导出的 Meta CSV 格式。可先导出空表获得表头。";
  showDialog(ris ? "导入 RIS 文献" : "导入 Meta CSV", `<p>${text}</p><div class="form-grid">
    <label class="field wide"><span>${ris ? "RIS 文件" : "CSV 文件"}</span><input type="file" name="file" accept="${ris ? ".ris,.txt" : ".csv,text/csv"}" required></label>
    ${ris ? fieldHtml({key:"batch",label:"关联检索批次",type:"select",choices:batches,wide:true}) : ""}</div>`, {
    submitLabel: "导入", submit: async data => { await (ris ? importRis(data) : importMeta(data)); dialog.close(); render(); },
  });
}

function restoreDialog() {
  showDialog("导入项目备份", '<p>从项目备份 JSON 创建一个新项目。分析文件可在原项目中单独下载保存。</p><label class="field"><span>备份文件</span><input type="file" name="file" accept=".json,application/json" required></label>', {
    submitLabel: "导入", submit: async data => {
      const backup = JSON.parse(await readFile(data.file));
      if (backup.format !== "research-workbench" || backup.version !== 1 || !backup.project) throw new Error("此文件不是兼容的工作台备份。");
      const project = await request("/api/projects", "POST", { ...backup.project, runs: [] });
      dialog.close();
      await switchProject(project);
      notify("项目已恢复。");
    },
  });
}

function showNewProject() {
  showDialog("新建研究项目", fieldHtml({key:"title",label:"项目名称",type:"text",required:true,maxlength:120,placeholder:"例如 干预 A 的系统综述"}), {
    submitLabel: "创建项目", submit: async ({title}) => {
      const project = await request("/api/projects", "POST", emptyProject(title));
      dialog.close();
      await switchProject(project, "plan");
      notify("项目已创建。");
    },
  });
}

function analysisMessage(kind, text) {
  state.message = { kind, text };
  const message = document.getElementById("analysis-notice");
  if (message) {
    message.className = `notice ${kind}`;
    message.textContent = text;
    message.hidden = false;
  }
}

async function analyze(fit) {
  if (state.running) return;
  const form = document.getElementById("analysis-form");
  const settings = entries(form);
  state.analysis = settings;
  if (!settings.group) return analysisMessage("error", "请选择一个分析组。");
  if (fit && (!settings.method || !settings.inference || !(Number(settings.level) > 0 && Number(settings.level) < 100))) {
    return analysisMessage("error", "请选择模型和区间方法，填写 0 到 100 之间的置信水平。");
  }
  const { id, revision } = state.project;
  state.running = true;
  const button = form.querySelector('[data-action="check-meta"]');
  button.disabled = true;
  updateRunnerStatus();
  analysisMessage("", fit ? "正在拟合并生成输出…" : "正在校验已保存的输入…");
  try {
    const result = await request(`/api/meta/${fit ? "run" : "check"}`, "POST", { projectId:id, revision, analysisId:settings.group, method:settings.method, inference:settings.inference, level:Number(settings.level) });
    if (state.project.id !== id) return notify(fit ? "分析已完成，可在原项目中查看。" : "已完成原项目输入校验。");
    if (fit) {
      const project = await request(`/api/projects/${id}`);
      if (state.project.id !== id || state.project.revision > project.revision) return;
      state.project = project;
      if (state.view === "meta") analysisMessage("good", "分析已完成。结果和森林图见下方。");
      else notify("Meta 分析已完成。");
    } else analysisMessage("good", `输入校验通过。该组包含 ${result.count} 项独立研究，效应量为 ${result.measure}。`);
  } catch (error) {
    if (state.project.id === id && state.view === "meta") analysisMessage("error", error.message);
    else notify(error.message, true);
  } finally {
    state.running = false;
    if (state.view === "meta") render();
  }
}

async function handleAction(action, target) {
  const row = () => (state.project[state.view] || []).find(item => item.id === target.dataset.id);
  switch (action) {
    case "add": editor(state.view); break;
    case "edit": if (row()) editor(state.view, row()); break;
    case "close-dialog": dialog.close(); break;
    case "new-project": if (allowNavigation()) showNewProject(); break;
    case "demo": {
      const titles = await Promise.all(state.projects.filter(entry => entry.title === demoProject().title).map(entry => request(`/api/projects/${entry.id}`)));
      const project = titles.find(entry => entry.demo) || await request("/api/projects", "POST", demoProject());
      await switchProject(project);
      break;
    }
    case "backup": {
      const { id, updated, revision, runs, ...project } = state.project;
      download(JSON.stringify({ format:"research-workbench", version:1, project }, null, 2), filenameFor("项目备份.json"), "application/json;charset=utf-8");
      notify("已导出项目备份。项目 JSON 备份不含 AI 初筛任务与复核历史。");
      break;
    }
    case "delete-record": {
      if (!window.confirm("删除这条记录？项目中的其他记录会保留。")) break;
      const key = target.dataset.key;
      await save({ [key]: state.project[key].filter(item => item.id !== target.dataset.id) }, "记录已删除。");
      dialog.close();
      render();
      break;
    }
    case "to-screening": {
      const evidence = row();
      editor("screening", null, { title:evidence.title, identifier:evidence.identifier, year:evidence.year });
      break;
    }
    case "to-extractions": {
      const record = row();
      editor("extractions", null, { studyId:record.studyId, reportId:record.reportId, verified:"待复核" });
      break;
    }
    case "to-meta": {
      const extraction = row();
      editor("meta", null, { study_id:extraction.studyId, comparison:extraction.comparison, outcome:extraction.outcome, timepoint:extraction.timepoint, measure:extraction.measure, yi:extraction.yi, sei:extraction.sei, source:`${extraction.reportId} ${extraction.source}`, verified:"yes", notes:extraction.notes });
      break;
    }
    case "import-ris": importDialog("ris"); break;
    case "import-meta": importDialog("csv"); break;
    case "export-csv": csvExport(state.view); break;
    case "check-meta": await analyze(false); break;
    case "ai-refresh": stopPolling(); await loadTasks(); break;
    case "ai-start-preflight": await openPreflight(); break;
    case "ai-close-preflight": closePreflight(); break;
    case "ai-confirm-start": await startScreening(); break;
    case "ai-cancel-task": await cancelTask(target.dataset.task); break;
    case "ai-retry-failed": await retryFailed(target.dataset.task); break;
    case "goto-workflow": setView("workflow"); break;
    case "goto-screening": setView("ai-screening"); break;
    case "wf-refresh": await refreshWorkflow(); break;
    case "llm-test": await testLlmConnection(); break;
    case "llm-status-refresh": await loadLlmStatus(); break;
    case "ai-select-task": selectTask(target.dataset.task); break;
    case "ai-select-item": ai.itemId = target.dataset.item; renderActive(); break;
    case "ai-review": await submitReview(target.dataset.id, target.dataset.reviewAction); break;
    case "ai-reload": await reloadAfterConflict(target.dataset.id); break;
    case "ss-fill-question": smartSearch.question = state.project.plan.question || ""; smartSearch.strategyError = state.project.plan.question ? null : "当前研究方案还没有填写研究问题。"; renderSmartSearch(); break;
    case "ss-generate-strategy": await generateStrategy(); break;
    case "ss-save-strategy": await saveStrategy(); break;
    case "ss-run": await startSearchRun(); break;
    case "ss-refresh-runs": await loadRunHistory(); break;
    case "ss-select-all": selectCandidates("all"); break;
    case "ss-select-none": selectCandidates("none"); break;
    case "ss-select-new": selectCandidates("new"); break;
    case "ss-select-abstract": selectCandidates("abstract"); break;
    case "ss-import": await importSelected(); break;
    case "kn-open-link": if (target.dataset.id) openLinkDialog(target.dataset.id); else openLinkPicker(); break;
    case "kn-close-link": closeLinkDialog(); break;
    case "kn-link-upload": {
      const file = document.getElementById("kn-link-file")?.files?.[0];
      if (!file) { knowledge.linkUploadError = "请先选择 PDF 文件。"; showLinkDialog(); break; }
      await submitLinkUpload(file);
      break;
    }
    case "kn-link-unlink": await unlinkDocument(target.dataset.doc, target.dataset.row, target.dataset.report); if (knowledge.linkRowId) showLinkDialog(); break;
    case "kn-link-attach": await linkDocumentToRow(target.dataset.doc, target.dataset.row, target.dataset.report); if (knowledge.linkRowId) showLinkDialog(); break;
    case "kn-goto-knowledge": {
      const rowId = knowledge.linkRowId;
      const reportId = knowledge.linkReportIdForRow;
      closeLinkDialog();
      /* 预选该报告已关联的 PDF 作为检索范围，绝不改动任何人工纳排决定。 */
      knowledge.selectedDocIds = new Set(rowId ? docsLinkedToRow(rowId).map(document => document.documentId).filter(Boolean) : []);
      knowledge.linkReportId = reportId || "";
      knowledge.askError = null;
      setView("knowledge");
      break;
    }
    case "kn-refresh-status": await loadKnowledgeStatus(); break;
    case "kn-refresh-docs": await loadDocuments(); break;
    case "kn-index": await runIndex(target.dataset.indexAction === "rebuild" ? "rebuild" : "incremental", target.dataset.indexMode === "n8n" ? "n8n" : "local"); break;
    case "kn-upload": {
      const file = document.getElementById("kn-file")?.files?.[0];
      if (!file) { knowledge.uploadError = "请先选择 PDF 文件。"; renderKnowledge(); break; }
      await submitKnowledgeUpload(file);
      break;
    }
    case "kn-delete-doc": await deleteDocument(target.dataset.doc); break;
    case "kn-unlink": await unlinkDocument(target.dataset.doc, target.dataset.row, target.dataset.report); break;
    case "kn-open-page": await openPagePreview({ documentId: target.dataset.doc, pageNumber: target.dataset.page, quote: target.dataset.quote || "", filename: target.dataset.filename || "", evidenceIndex: Number(target.dataset.evidence) || null }); break;
    case "kn-open-evidence": knFocusEvidence(target.dataset.evidence, { open: true }); break;
    case "kn-stop": break;
    case "kn-ref": knFocusEvidence(target.dataset.evidence); break;
    case "kn-close-page": closePagePreview(); break;
    case "kn-page-prev": await openPagePreview({ documentId: pagePreview.documentId, pageNumber: num(pagePreview.pageNumber) - 1, filename: pagePreview.filename, evidenceIndex: pagePreview.evidenceIndex }); break;
    case "kn-page-next": await openPagePreview({ documentId: pagePreview.documentId, pageNumber: num(pagePreview.pageNumber) + 1, filename: pagePreview.filename, evidenceIndex: pagePreview.evidenceIndex }); break;
    case "kn-fill-example": knowledge.query = target.dataset.example || ""; knowledge.askError = null; renderKnowledge(); document.getElementById("kn-query")?.focus(); break;
    case "kn-toggle-options": knowledge.optionsOpen = !knowledge.optionsOpen; renderKnowledge(); break;
    case "kn-select-all-docs": knowledge.selectedDocIds = new Set(knFilteredDocuments().filter(document => document.status === "indexed" || document.vectorized || !document.status).map(document => document.documentId).filter(Boolean)); renderKnowledge(); break;
    case "kn-select-no-docs": knowledge.selectedDocIds = new Set(); renderKnowledge(); break;
    case "kn-history": {
      const entry = knowledge.history.find(item => item.id === target.dataset.id);
      if (!entry) break;
      knowledge.answer = entry.answer;
      knowledge.answerId = entry.id;
      knowledge.query = entry.query;
      knowledge.activeEvidence = null;
      knowledge.askError = null;
      renderKnowledge();
      break;
    }
    case "kn-copy-answer": await knCopyAnswer(); break;
    case "kn-export-md": knExportMarkdown(); break;
    case "kn-preview-live": await previewLiveChunks(); break;
    case "kn-ask": await askKnowledge(); break;
    case "copy-project-id": {
      const id = state.project.id;
      try {
        await navigator.clipboard.writeText(id);
        notify("项目 ID 已复制，可粘贴到 n8n 参数节点。");
      } catch {
        const input = document.createElement("input");
        input.value = id;
        document.body.append(input);
        input.select();
        const copied = document.execCommand("copy");
        input.remove();
        notify(copied ? "项目 ID 已复制，可粘贴到 n8n 参数节点。" : `项目 ID：${id}`, !copied);
      }
      break;
    }
    case "clear-filter": Object.assign(state, { search:"", filter:"", page:0 }); render(); break;
    case "previous-page": state.page--; updateRecords(); break;
    case "next-page": state.page++; updateRecords(); break;
    case "prompt": showDialog("AI 阅读提示词", `<div class="prompt-box">${esc(tables[state.view].prompt)}</div>`, { left:btn("复制提示词", "copy-prompt", "copy", "soft") }); break;
    case "copy-prompt": await navigator.clipboard.writeText(tables[state.view].prompt); notify("提示词已复制。"); break;
    case "help": showDialog("使用指南", '<ol class="help-list"><li>在研究方案中记录问题、纳排标准和模型计划。</li><li>在开题证据和检索追踪中整理核心论文，记录原文位置与检索来源。</li><li>导入 RIS 开始筛选。全文纳入后，可带入研究 ID 和报告 ID 创建提取记录。</li><li>核对提取值和出处后，将效应量送入 Meta，并按方案选择模型。</li></ol><p>左侧项目菜单可切换项目或恢复备份。Meta 拟合使用本机 R 和 metafor。</p>'); break;
    case "toggle-menu": {
      const open = document.querySelector(".layout").classList.toggle("menu-open");
      target.setAttribute("aria-expanded", String(open));
      if (open) document.querySelector(".sidebar-close").focus();
      break;
    }
    case "close-menu": {
      document.querySelector(".layout").classList.remove("menu-open");
      const toggle = document.querySelector('[data-action="toggle-menu"]');
      toggle.setAttribute("aria-expanded", "false");
      toggle.focus();
      break;
    }
    /* ---------- P3：AI 数据提取 ---------- */
    case "ex-select-all-docs": {
      extraction.selectedDocIds = new Set(p3IndexedDocuments().map(entry => entry.documentId).filter(Boolean));
      extraction.preflightStale = true;
      extraction.startError = null;
      renderExtraction();
      break;
    }
    case "ex-select-no-docs": {
      extraction.selectedDocIds = new Set();
      extraction.preflightStale = true;
      extraction.startError = null;
      renderExtraction();
      break;
    }
    case "ex-refresh-docs": await loadDocuments(); renderExtraction(); break;
    case "ex-preflight": await exRunPreflight(); break;
    case "ex-start": await exStart(); break;
    case "ex-close-live": closeExtractionLiveDialog(); break;
    case "ex-confirm-live": {
      if (!extraction.liveDialog.confirmed) { extraction.liveDialog.error = "请先勾选确认数据范围。"; showExtractionLiveDialog(); break; }
      await exStart();
      break;
    }
    case "ex-retry": await exJobAction("retry-failed"); break;
    case "ex-cancel": await exJobAction("cancel"); break;
    case "ex-refresh": await exLoadJobs(); break;
    case "ex-select-field": await exSelectField(target.dataset.id); break;
    case "ex-review": await exSubmitReview(target.dataset.reviewAction); break;
    case "ex-select-reviewed": {
      extraction.selectedFieldIds = new Set(extraction.fields.filter(exIsReviewed).map(field => field.id).filter(Boolean));
      extraction.importError = null;
      renderExtraction();
      break;
    }
    case "ex-select-none": extraction.selectedFieldIds = new Set(); renderExtraction(); break;
    case "ex-import-manual": await exImportToManual(); break;
    case "ex-export": await exExport(target.dataset.format); break;
    /* ---------- P3：多论文对比 ---------- */
    case "cmp-select-all": {
      comparison.selectedDocIds = new Set(p3IndexedDocuments().map(entry => entry.documentId).filter(Boolean));
      comparison.runError = null;
      renderComparison();
      break;
    }
    case "cmp-select-none": comparison.selectedDocIds = new Set(); comparison.runError = null; renderComparison(); break;
    case "cmp-refresh-docs": await loadDocuments(); renderComparison(); break;
    case "cmp-run": await cmpRun(); break;
    case "cmp-tab": {
      comparison.tab = comparisonTabs.some(tab => tab.key === target.dataset.tab) ? target.dataset.tab : comparison.tab;
      comparison.sortKey = "";
      renderComparison();
      break;
    }
    case "cmp-value-mode": comparison.valueMode = target.dataset.mode === "normalized" ? "normalized" : "raw"; renderComparison(); break;
    case "cmp-sort": {
      const key = target.dataset.key;
      const model = cmpModel(comparison.detail);
      const metric = model.metrics.find(item => item.key === key);
      /* 不可比或后端禁止排名的指标绝不参与排序。 */
      if (!metric || !metric.rankingAllowed || model.globalRankingAllowed === false) { notify("该指标不满足可比条件，禁止排序排名。", true); break; }
      comparison.sortDir = comparison.sortKey === key && comparison.sortDir === "desc" ? "asc" : "desc";
      comparison.sortKey = key;
      renderComparison();
      break;
    }
    case "cmp-open-cell": await openPagePreview({ documentId: target.dataset.doc, pageNumber: Number(target.dataset.page), quote: target.dataset.quote || "", filename: target.dataset.filename || "" }); break;
    case "cmp-export": await cmpExport(target.dataset.format); break;
    /* ---------- P3：研究证据分析 ---------- */
    case "ea-refresh": eaLoad(); break;
    case "ea-goto-extraction": setView("ai-extraction"); break;
    case "ea-goto-comparison": setView("paper-comparison"); break;
    case "ea-open-page": await openPagePreview({ documentId: target.dataset.doc, pageNumber: Number(target.dataset.page), quote: target.dataset.quote || "", filename: target.dataset.filename || "" }); break;
    /* ---------- P4：Zotero 联动 ---------- */
    case "p4-refresh-status": await p4LoadStatus(); break;
    case "p4-load-collections": await p4LoadCollections(); break;
    case "p4-load-items": await p4LoadItems({ start: 0 }); break;
    case "p4-items-prev": await p4LoadItems({ start: Math.max(0, p4.itemsStart - P4_ITEM_PAGE) }); break;
    case "p4-items-next": await p4LoadItems({ start: p4.itemsStart + P4_ITEM_PAGE }); break;
    case "p4-bind": await p4Bind(false); break;
    case "p4-unbind": await p4Bind(true); break;
    case "p4-authorize": await p4Authorize(false); break;
    case "p4-authorize-revoke": await p4Authorize(true); break;
    case "p4-toggle-schedule": {
      p4.scheduleOpen = !p4.scheduleOpen;
      p4RenderAll();
      if (p4.scheduleOpen && !p4.schedulesLoaded && !p4.schedulesLoading) await p4LoadSchedules();
      break;
    }
    case "p4-load-schedules": await p4LoadSchedules(); break;
    case "p4-save-schedule": await p4SaveSchedule(); break;
    case "p4-new-schedule": p4NewScheduleDraft(); break;
    case "p4-edit-schedule": p4EditSchedule(target.dataset.id || ""); break;
    case "p4-set-schedule-enabled": {
      const schedule = p4.schedules.find(item => textOf(item?.scheduleId || "") === textOf(target.dataset.id || ""));
      if (schedule) await p4SaveSchedule({ ...schedule, enabled: target.dataset.enabled === "true" });
      break;
    }
    /* ---------- P4：筛选台账匹配 / 补入 / 批量获取 ---------- */
    case "p4-select-scope": p4SelectScope(); break;
    case "p4-clear-selection": p4ClearSelection(); break;
    case "p4-preview-match": await p4PreviewMatch(); break;
    case "p4-mapping-confirm":
    case "p4-mapping-detach": {
      const entry = { mappingId: target.dataset.mapping || "", screeningRowId: target.dataset.row || "", itemKey: target.dataset.item || "" };
      await p4MappingAction(action === "p4-mapping-confirm" ? "confirm" : "detach", entry);
      break;
    }
    case "p4-preview-import": await p4PreviewImport(); break;
    case "p4-cancel-import": {
      p4.importPreview = null;
      p4.importSelection = new Set();
      p4.importError = null;
      p4RenderAll();
      break;
    }
    case "p4-confirm-import": await p4ConfirmImport(); break;
    case "p4-open-job": await p4OpenJobDialog(); break;
    case "p4-close-job": closeP4JobDialog(); break;
    case "p4-writeback-preview": await p4LoadWritebackPreview(); break;
    case "p4-refresh-job-preview": await p4LoadJobPreview(); break;
    case "p4-start-job": await p4StartJob(); break;
    case "p4-job-retry": await p4JobAction("retry-failed"); break;
    case "p4-job-cancel": await p4JobAction("cancel"); break;
    case "p4-job-refresh": await p4LoadJobs(); if (p4.jobId) await p4LoadJobDetail(p4.jobId); break;
    case "p4-rematch-doc": await p4PreviewMatch({ documentIds: [target.dataset.doc].filter(Boolean) }); break;
    case "p4-retry-doc": await p4RetryDocument(target.dataset.doc); break;
  }
}

let nextFilter = "";
document.addEventListener("click", async event => {
  const navigation = event.target.closest("[data-view]");
  if (navigation && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    nextFilter = navigation.dataset.filter || "";
    if (navigation.dataset.view === state.view) {
      document.querySelector(".layout").classList.remove("menu-open");
      document.querySelector('[data-action="toggle-menu"]').setAttribute("aria-expanded", "false");
    } else setView(navigation.dataset.view);
    return;
  }
  const button = event.target.closest("[data-action]");
  if (!button || button.disabled) return;
  /* 只触发最内层动作：证据卡片内的「打开原页」与外链不能同时触发外层卡片的动作。 */
  try { await handleAction(button.dataset.action, button); }
  catch (error) { (dialog.open ? showFormError : (e) => notify(e.message, true))(error); }
});

document.addEventListener("input", event => {
  const target = event.target;
  if (target.dataset?.field && target.closest("[data-review-form]")) { handleAiInput(target); return; }
  if (target.dataset?.smartStrategy) { updateStrategyField(target.dataset.smartStrategy, target.value); return; }
  if (target.id === "ss-question") { smartSearch.question = target.value; return; }
  if (target.id === "ss-query-en") { smartSearch.queryEn = target.value; if (smartSearch.strategy) updateStrategyField("queryEn", target.value); return; }
  if (target.id === "ss-query-zh") { smartSearch.queryZh = target.value; if (smartSearch.strategy) updateStrategyField("queryZh", target.value); return; }
  if (target.id === "ss-year-from") { smartSearch.yearFrom = target.value; return; }
  if (target.id === "ss-year-to") { smartSearch.yearTo = target.value; return; }
  if (target.id === "ss-limit") { smartSearch.limitPerSource = target.value; return; }
  if (target.id === "ss-ris-text") { smartSearch.risText = target.value; return; }
  if (target.id === "record-search") {
    state.search = target.value;
    state.page = 0;
    if (state.view === "screening") p4InvalidatePreviews();
    updateRecords();
  }
  if (target.id === "p4-schedule-minutes") { p4.scheduleDraft.intervalMinutes = target.value; return; }
  if (target.id === "kn-query") { knowledge.query = target.value; return; }
  if (target.id === "kn-topk") { knowledge.topK = target.value; return; }
  if (target.id === "kn-year-from") { knowledge.yearFrom = target.value; return; }
  if (target.id === "kn-year-to") { knowledge.yearTo = target.value; return; }
  /* P4：台账搜索只影响 P4 选择范围，不改动原有筛选结果。 */
  if (target.id === "p4-ledger-query") { p4.ledgerQuery = target.value; renderP4Screening(); return; }
  /* ---------- P3 ---------- */
  if (target.id === "ex-keyword") { extraction.keyword = target.value; renderExtraction(); return; }
  if (target.id === "ex-reviewer") { extraction.reviewer = target.value; return; }
  if (target.id === "ex-draft-value") { extraction.draft.value = target.value; return; }
  if (target.id === "ex-draft-unit") { extraction.draft.unit = target.value; return; }
  if (target.id === "ex-draft-comment") { extraction.draft.comment = target.value; return; }
  if (target.closest("#plan-form")) {
    state.planDirty = true;
    document.getElementById("plan-hint").textContent = "方案有未保存的更改";
  }
  if (target.closest("#analysis-form")) state.analysis = entries(target.form);
});

document.addEventListener("change", async event => {
  const target = event.target;
  if (target.id === "ai-item-filter") { ai.filter = target.value; syncSelectedItem(); renderActive(); return; }
  if (target.id === "ai-run-mode") { preflight.mode = target.value === "live" ? "live" : "mock"; return; }
  if (target.id === "preflight-confirm") { preflight.confirmed = target.checked; showPreflight(); return; }
  if (target.id === "wf-task-select") { selectTask(target.value); return; }
  if (target.dataset?.field && target.closest("[data-review-form]")) { handleAiInput(target); return; }
  if (target.id === "ss-strategy-mode") {
    smartSearch.strategyMode = target.value === "live" ? "live" : "mock";
    smartSearch.confirmedLive = false;
    smartSearch.strategyError = null;
    renderSmartSearch();
    const modeSelect = document.getElementById("ss-strategy-mode");
    if (modeSelect) modeSelect.value = smartSearch.strategyMode;
    return;
  }
  if (target.id === "ss-confirm-live") {
    smartSearch.confirmedLive = target.checked;
    smartSearch.strategyError = null;
    renderSmartSearch();
    document.getElementById("ss-confirm-live")?.focus({ preventScroll: true });
    return;
  }
  if (target.dataset?.smartSource) { smartSearch.sources[target.dataset.smartSource] = target.checked; renderSmartSearch(); return; }
  if (target.id === "ss-enrich") { smartSearch.enrichMissingAbstracts = target.checked; return; }
  if (target.id === "ss-ris-file") { await handleRisFile(target.files?.[0]); return; }
  if (target.id === "ss-run-select") { await loadRun(target.value); return; }
  if (target.dataset?.smartCandidate) {
    const id = target.dataset.smartCandidate;
    if (target.checked) smartSearch.selectedIds.add(id);
    else smartSearch.selectedIds.delete(id);
    renderSmartSearch();
    return;
  }
  if (target.id === "record-filter") {
    state.filter = target.value;
    state.page = 0;
    if (state.view === "screening") p4InvalidatePreviews();
    updateRecords();
  }
  if (target.id === "kn-report") { knowledge.linkReportId = target.value; return; }
  if (target.id === "kn-search-mode") { knowledge.searchMode = ["hybrid", "vector", "keyword"].includes(target.value) ? target.value : "hybrid"; renderKnowledge(); return; }
  if (target.id === "kn-reranker-mode") { knowledge.rerankerMode = ["heuristic", "cross_encoder", "none"].includes(target.value) ? target.value : "heuristic"; renderKnowledge(); return; }
  if (target.id === "kn-response-style") { knowledge.responseStyle = ["quick", "evidence", "synthesis"].includes(target.value) ? target.value : "evidence"; renderKnowledge(); return; }
  if (target.id === "kn-expansion") { knowledge.useExpansion = target.checked; renderKnowledge(); return; }
  if (target.id === "kn-source-filter") { knowledge.sourceFilter = target.value; renderKnowledge(); return; }
  if (target.id === "kn-year-from") { knowledge.yearFrom = target.value; renderKnowledge(); return; }
  if (target.id === "kn-year-to") { knowledge.yearTo = target.value; renderKnowledge(); return; }
  if (target.id === "kn-answer-mode") {
    knowledge.answerMode = ["extractive", "mock", "live"].includes(target.value) ? target.value : "extractive";
    knowledge.confirmedLive = false;
    knowledge.preview = null;
    knowledge.previewError = null;
    knowledge.askError = null;
    renderKnowledge();
    document.getElementById("kn-answer-mode")?.focus({ preventScroll: true });
    return;
  }
  if (target.id === "kn-confirm-live") { knowledge.confirmedLive = target.checked; knowledge.askError = null; renderKnowledge(); document.getElementById("kn-confirm-live")?.focus({ preventScroll: true }); return; }
  if (target.dataset?.knDoc) {
    const id = target.dataset.knDoc;
    if (target.checked) knowledge.selectedDocIds.add(id);
    else knowledge.selectedDocIds.delete(id);
    return;
  }
  /* ---------- P3：AI 数据提取 ---------- */
  if (target.dataset?.exDoc) {
    const id = target.dataset.exDoc;
    if (target.checked) extraction.selectedDocIds.add(id);
    else extraction.selectedDocIds.delete(id);
    /* 论文集合变化后预检结果立即失效，必须重新预检才能启动。 */
    extraction.preflightStale = true;
    extraction.startError = null;
    renderExtraction();
    return;
  }
  if (target.dataset?.exGroup) {
    const key = target.dataset.exGroup;
    if (target.checked) extraction.selectedGroups.add(key);
    else extraction.selectedGroups.delete(key);
    extraction.preflightStale = true;
    extraction.startError = null;
    renderExtraction();
    return;
  }
  if (target.dataset?.exPick) {
    const id = target.dataset.exPick;
    if (target.checked) extraction.selectedFieldIds.add(id);
    else extraction.selectedFieldIds.delete(id);
    extraction.importError = null;
    renderExtraction();
    return;
  }
  if (target.id === "ex-template") { extraction.template = extractionTemplates.some(item => item.key === target.value) ? target.value : extraction.template; extraction.preflightStale = true; extraction.preflight = null; extraction.fieldGroups = []; extraction.selectedGroups = new Set(); extraction.groupsSource = ""; extraction.startError = null; renderExtraction(); return; }
  if (target.id === "ex-mode") { extraction.mode = extractionModes.some(item => item.key === target.value) ? target.value : extraction.mode; extraction.preflightStale = true; extraction.startError = null; extraction.liveDialog = { open: false, confirmed: false, error: null }; renderExtraction(); return; }
  if (target.id === "ex-workflow") { extraction.useWorkflow = target.checked; extraction.preflightStale = true; renderExtraction(); return; }
  if (target.id === "ex-status-filter") { extraction.statusFilter = target.value; renderExtraction(); return; }
  if (target.id === "ex-review-filter") { extraction.reviewFilter = target.value; renderExtraction(); return; }
  if (target.id === "ex-job-select") { extraction.jobId = target.value; extraction.detail = null; extraction.fields = []; extraction.fieldId = null; extraction.selectedFieldIds = new Set(); extraction.evidence = { fieldId: null, loading: false, error: null, page: null }; renderExtraction(); await exLoadDetail(target.value); await exLoadFields(); return; }
  if (target.id === "ex-live-confirm") { extraction.liveDialog.confirmed = target.checked; extraction.liveDialog.error = null; showExtractionLiveDialog(); document.getElementById("ex-live-confirm")?.focus({ preventScroll: true }); return; }
  /* ---------- P3：多论文对比 ---------- */
  if (target.dataset?.cmpDoc) {
    const id = target.dataset.cmpDoc;
    if (target.checked) comparison.selectedDocIds.add(id);
    else comparison.selectedDocIds.delete(id);
    comparison.runError = null;
    renderComparison();
    return;
  }
  if (target.id === "cmp-workflow") { comparison.useWorkflow = target.checked; renderComparison(); return; }
  if (target.id === "cmp-run-select") { comparison.runId = target.value; comparison.detail = null; comparison.sortKey = ""; renderComparison(); await cmpLoadDetail(target.value); return; }
  /* ---------- P4：Zotero 联动 ---------- */
  if (target.id === "p4-collection") {
    p4.collectionKey = target.value;
    p4.items = [];
    p4.itemsLoaded = false;
    p4.itemsStart = 0;
    p4.itemsTotal = 0;
    p4.itemsCollectionKey = "";
    p4.itemsError = null;
    p4.bindError = null;
    p4.bindNotice = null;
    p4.importPreview = null;
    p4.importSelection = new Set();
    p4InvalidatePreviews();
    p4RenderAll();
    return;
  }
  if (target.id === "p4-auto-index") { await p4SetAutoIndex(target.checked); return; }
  if (target.id === "p4-schedule-collection") { p4.scheduleDraft.collectionKey = target.value; return; }
  if (target.id === "p4-schedule-interval") {
    const key = target.value;
    p4.scheduleDraft.intervalPreset = P4_INTERVAL_OPTIONS.some(([preset]) => preset === key) ? key : "daily";
    if (p4.scheduleDraft.intervalPreset !== "custom") p4.scheduleDraft.intervalMinutes = P4_INTERVAL_PRESETS[p4.scheduleDraft.intervalPreset];
    p4RenderAll();
    return;
  }
  if (target.id === "p4-schedule-check-local") { p4.scheduleDraft.checkLocal = target.checked; return; }
  if (target.id === "p4-schedule-local-only") {
    p4.scheduleDraft.localOnly = target.checked;
    if (target.checked) p4.scheduleDraft.allowOaDownload = false;
    p4RenderAll();
    return;
  }
  if (target.id === "p4-schedule-oa") { p4.scheduleDraft.allowOaDownload = p4.scheduleDraft.localOnly ? false : target.checked; return; }
  if (target.id === "p4-schedule-auto-index") { p4.scheduleDraft.autoIndex = target.checked; return; }
  if (target.id === "p4-schedule-writeback") { p4.scheduleDraft.allowWriteback = target.checked; return; }
  if (target.id === "p4-schedule-mode") { p4.scheduleDraft.mode = target.value === "n8n" ? "n8n" : "local"; return; }
  if (target.id === "p4-schedule-enabled") { p4.scheduleDraft.enabled = target.checked; return; }
  /* ---------- P4：筛选台账 ---------- */
  if (target.id === "p4-exclude-excluded") {
    p4.ledgerExcludeExcluded = target.checked;
    p4.jobIncludeExcluded = !target.checked;
    p4InvalidatePreviews();
    renderP4Screening();
    return;
  }
  if (target.dataset?.p4Row) {
    const id = target.dataset.p4Row;
    if (target.checked) p4.selectedRowIds.add(id);
    else p4.selectedRowIds.delete(id);
    /* 勾选变化后旧预检与写回确认全部作废，必须重新预览才能启动。 */
    p4InvalidatePreviews();
    renderP4Screening();
    updateRecords();
    /* updateRecords() 会重写台账表体并销毁该复选框：必须把焦点还给同一行，键盘操作不能断。 */
    document.querySelector(`[data-p4-row="${CSS.escape(id)}"]`)?.focus({ preventScroll: true });
    return;
  }
  if (target.dataset?.p4Import) {
    const key = target.dataset.p4Import;
    if (target.checked) p4.importSelection.add(key);
    else p4.importSelection.delete(key);
    p4.importError = null;
    renderP4Screening();
    return;
  }
  if (target.id === "p4-job-select") { p4.jobId = target.value || null; p4.jobDetail = null; renderP4Screening(); if (p4.jobId) await p4LoadJobDetail(p4.jobId); return; }
  if (target.id === "p4-job-path") {
    p4.jobPath = target.value === "n8n" ? "n8n" : "local";
    p4InvalidatePreviews();
    showP4JobDialog();
    return;
  }
  if (target.id === "p4-job-check-local") {
    p4.jobCheckLocal = target.checked;
    p4InvalidatePreviews();
    showP4JobDialog();
    document.getElementById("p4-job-check-local")?.focus({ preventScroll: true });
    return;
  }
  if (target.id === "p4-job-local-only") {
    p4.jobLocalOnly = target.checked;
    p4.jobAllowOa = target.checked ? false : true;
    p4InvalidatePreviews();
    showP4JobDialog();
    document.getElementById("p4-job-local-only")?.focus({ preventScroll: true });
    return;
  }
  if (target.id === "p4-job-allow-oa") {
    p4.jobAllowOa = p4.jobLocalOnly ? false : target.checked;
    p4InvalidatePreviews();
    showP4JobDialog();
    document.getElementById("p4-job-allow-oa")?.focus({ preventScroll: true });
    return;
  }
  if (target.id === "p4-job-auto-index") {
    p4.jobAutoIndex = target.checked;
    p4InvalidatePreviews();
    showP4JobDialog();
    document.getElementById("p4-job-auto-index")?.focus({ preventScroll: true });
    return;
  }
  if (target.id === "p4-job-include-excluded") {
    p4.jobIncludeExcluded = target.checked;
    p4InvalidatePreviews();
    showP4JobDialog();
    document.getElementById("p4-job-include-excluded")?.focus({ preventScroll: true });
    return;
  }
  if (target.id === "p4-job-writeback") {
    p4.jobWriteback = target.checked;
    p4InvalidatePreviews();
    showP4JobDialog();
    if (p4.jobWriteback) await p4LoadWritebackPreview();
    return;
  }
  if (target.id === "p4-writeback-confirm") {
    p4.jobWritebackConfirmed = target.checked;
    p4.jobStartError = null;
    showP4JobDialog();
    document.getElementById("p4-writeback-confirm")?.focus({ preventScroll: true });
    return;
  }
  if (target.id !== "project-choice") return;
  const id = target.value;
  target.value = state.project.id;
  if (!allowNavigation()) return;
  try {
    if (id === "new") showNewProject();
    else if (id === "restore") restoreDialog();
    else await switchProject(id);
  } catch (error) { notify(error.message, true); }
});

document.addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target;
  try {
    if (form.id === "plan-form") {
      const { title, ...plan } = entries(form);
      await save({ title, plan });
      render();
    } else if (form.id === "dialog-form" && modalSubmit) {
      const submit = form.querySelector('[type="submit"]');
      submit.disabled = true;
      try { await modalSubmit(entries(form)); }
      finally { submit.disabled = false; }
    } else if (form.id === "analysis-form") await analyze(true);
  } catch (error) { (dialog.open ? showFormError : (e) => notify(e.message, true))(error); }
});

window.addEventListener("hashchange", () => {
  const view = currentRoute();
  if (view === state.view) return;
  if (!allowNavigation()) { history.replaceState(null, "", `#${state.view}`); return; }
  Object.assign(state, { view, search:"", filter:nextFilter, page:0, planDirty:false });
  nextFilter = "";
  render();
  window.scrollTo(0, 0);
  if (view === "meta") updateRuntime();
});

window.addEventListener("beforeunload", event => {
  stopPolling();
  unmountKnowledge();
  unmountExtraction();
  unmountComparison();
  unmountP4();
  if (state.planDirty || state.saving) event.preventDefault();
});

document.addEventListener("visibilitychange", () => {
  if (document.hidden) { stopPolling(); unmountKnowledge(); stopExtractionPolling(); stopComparisonPolling(); stopP4Polling(); return; }
  if (isScreeningView()) { loadLlmStatus(); loadWorkflowStatus(); loadTasks({ silent: true }); }
  if (isKnowledgeView()) mountKnowledge();
  if (isExtractionView()) scheduleExtractionPolling();
  if (isComparisonView()) scheduleComparisonPolling();
  if (isScreeningLedgerView()) scheduleP4Polling();
});

async function boot() {
  try {
    state.projects = await request("/api/projects");
    const saved = state.projects.find(row => row.id === localStorage.getItem(storageKey)) || state.projects[0];
    if (saved) state.project = await request(`/api/projects/${saved.id}`);
    else {
      state.project = await request("/api/projects", "POST", emptyProject("未命名研究项目"));
      state.projects = await request("/api/projects");
    }
    localStorage.setItem(storageKey, state.project.id);
    state.view = currentRoute();
    render();
    if (state.view === "meta") updateRuntime();
  } catch (error) {
    app.innerHTML = `<div class="boot"><h1>无法连接科研工作台</h1><p>${esc(error.message)}</p><p>请确认本地服务正在运行，然后刷新页面。</p></div>`;
  }
}

boot();
