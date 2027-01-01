"use strict";

const $ = id => document.getElementById(id);
const previewTab = location.hash === "#preview";
window.opener = null;
let token = new URLSearchParams(location.search).get("token");
let previewPath;
try {
  if (token !== null) sessionStorage.setItem("tanvil", token);
  else token = sessionStorage.getItem("tanvil");
  if (previewTab) previewPath = sessionStorage.getItem("preview");
  sessionStorage.removeItem("preview");
} catch { /* Storage can be disabled. Keep the token in memory for this visit. */ }
history.replaceState(null, "", "/");

function element(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) ui.write(node, text);
  if (cls) node.className = cls;
  return node;
}
const ns = document.querySelector("svg").namespaceURI;
function svg(parent, tag, attrs, text) {
  const node = document.createElementNS(ns, tag);
  for (const [key, value] of Object.entries(attrs)) ui.attr(node, key, value);
  if (text != null) ui.write(node, text);
  parent.append(node);
  return node;
}
function action(label, fn, cls) {
  const btn = element("button", label, cls);
  btn.addEventListener("click", fn);
  return btn;
}
// Use the same name/arguments object as MCP's read-only next steps. Only
// checked identifiers and explicit tool inputs belong in these requests.
const toolRequest = (name, args) => JSON.stringify({name, arguments:args}, null, 2);
function copyTool(sample, status) {
  sample.tabIndex = 0;
  status.setAttribute("role", "status");
  return action(msg("复制 MCP 请求"), async () => {
    const body = sample.textContent;
    try {
      await navigator.clipboard.writeText(body);
      if (sample.textContent === body) ui.write(status, msg("已复制工具名和参数，尚未调用"));
    } catch {
      if (sample.textContent !== body || !sample.isConnected) return;
      sample.closest("details").open = true;
      sample.focus();
      window.getSelection().selectAllChildren(sample);
      ui.write(status, msg("请手动复制选中内容"));
    }
  }, "primary");
}
function readRequest(title, name, args) {
  const item = element("details", null, "readRequest"), controls = element("div", null, "row");
  const sample = element("pre", toolRequest(name, args)), status = element("span", msg("只读 · 在同一工作区核查"));
  controls.append(copyTool(sample, status), status);
  item.append(element("summary", ui.join([title, name])), controls, sample);
  return item;
}
const short = id => String(id).slice(0, 8);
const nameOf = r => short(r.experiment_hash || r.spec_hash);
function strategyLabel(row) {
  if (row.schedule_specs?.length) return msg("走步 · {0} 段", row.schedule_specs.length);
  if (!row.factor_label) return row.option_fills != null ? msg("期权策略") : msg("外部矩阵");
  const long = row.config.top_pct != null ? row.config.top_pct + "%" : row.top_k;
  const short = row.config.bottom_pct != null ? row.config.bottom_pct + "%" : row.config.bottom_k;
  return ui.join([row.factor_label, long ? msg(" · 前 {0}", long) : "", short ? msg(" · 后 {0}", short) : ""], "");
}
const number = (n, digits = 2) => n == null ? "—" : n.toFixed(digits);
const precise = (n, digits) => !Number.isFinite(n) ? "—" :
  n && (Math.abs(n) < .5 * 10**-digits || Math.abs(n) >= 1e7) ? n.toExponential(2) : number(n, digits);
const percent = (n, digits = 2) => Number.isFinite(n) && Number.isFinite(n * 100) ?
  precise(n * 100, digits) + "%" : "—";
const count = n => n == null ? "—" : n.toLocaleString(document.documentElement.lang);
const size = n => n < 1024 ? n + " B" : number(n / 1024, 1) + " KiB";
function tier(name) {
  const cls = name === "VERIFIED_CAUSAL" ? "verified" : name === "SINGLE_SERIES_ADJUSTED" ? "adjusted" : "";
  const span = element("span", name || msg("未知"), "tag " + cls);
  ui.attr(span, "title", cls === "verified" ? msg("引擎已核验内部信号时序，上游数据是否当时可得仍需独立核验。") :
    cls === "adjusted" ? msg("基于单条复权价格序列，需独立核对历史可见性。") :
    name === "EXTERNAL_MATRIX" ? msg("外部矩阵的信号时序由提供者负责。") : msg("未提供审计等级。"));
  return span;
}
function message(id, text) {
  ui.write($(id), text);
  $(id).hidden = !text;
}
function lock(reason) {
  token = null;
  $("drawer").close();
  $("desk").hidden = $("nav").hidden = true;
  $("unlock").hidden = false;
  ui.write($("loginError"), reason);
  $("token").focus();
}
$("unlock").onsubmit = event => {
  event.preventDefault();
  token = $("token").value.trim();
  $("token").value = "";
  try { sessionStorage.setItem("tanvil", token); } catch {}
  refresh();
};

// Each view accepts only its latest response. Stale rankings and audit results
// must never appear under a different cohort after a fast switch.
const requests = new Map();
async function request(route, apply, body, polling = false) {
  const key = route.split("?")[0];
  if (polling && requests.has(key)) return;
  requests.get(key)?.abort();
  const controller = new AbortController();
  requests.set(key, controller);
  if (!polling) message("problem", "");
  try {
    const headers = {"X-Tanvil-Token": token};
    const options = {headers, signal: controller.signal, cache: "no-store", mode: "same-origin"};
    if (body) {
      headers["Content-Type"] = "application/json";
      options.method = "POST";
      options.referrerPolicy = "same-origin";
      options.referrer = location.origin + "/";
      options.body = JSON.stringify(body);
    }
    const response = await fetch("/api/" + route, options);
    if (response.status === 401) return lock(msg("令牌无效，请使用当前终端中的启动链接。"));
    // Preserve the exact decimal text of atom balances beyond JS integer precision.
    const data = JSON.parse(await response.text(), (key, value, context) =>
      key.endsWith("_atoms") && Number.isInteger(value) && !Number.isSafeInteger(value) && context?.source
        ? context.source : value);
    if (controller.signal.aborted) return;
    if (response.status === 409 && key === "trials") return apply({expired:true});
    if (!response.ok) throw new Error(data.error);
    apply(data);
  } catch (error) {
    if (!controller.signal.aborted) {
      const text = error.message || msg("连接失败，请检查本地服务。");
      if (token && !$("unlock").hidden) ui.write($("loginError"), text);
      else message("problem", text);
      if (key === "overview") ui.write($("sync"), msg("刷新失败"));
      if (key === "curves") ui.write($("plot"), msg("无法绘制所选曲线，请查看提示或调整选择。"));
      if (key === "reviews") ui.write($("reviewStatus"), msg("暂时无法显示本页，请重读列表。"));
      if (key === "screen" || key === "screens") ui.write($("studyView"), msg("无法读取筛选记录，请检查版本与工作区后刷新。"));
      if (key === "selections" && !$("decisionView").hasChildNodes()) {
        ui.write($("decisionView"), msg("无法读取选优记录，请核对工作区和选优编号。"));
      }
    }
  } finally {
    if (requests.get(key) === controller) requests.delete(key);
  }
}

let overview, group, page = previewTab ? "gallery" : "compare";
let trialPage = {}, curves = [], histogram, report, chartDay, foldFocus, searchTimer;
let pendingComparison;
const chosen = new Set(), muted = new Set();
const limit = 15;
function scheduleText(segments) {
  // Pack adjacent short fields together without dropping nulls or changing order.
  const rows = segments.map(segment => {
    if (!segment || typeof segment !== "object" || Array.isArray(segment)) return JSON.stringify(segment);
    const lines = [];
    for (const [key, value] of Object.entries(segment)) {
      const field = JSON.stringify(key) + ": " + JSON.stringify(value);
      if (lines.length && lines.at(-1).length + field.length <= 45) lines[lines.length - 1] += ", " + field;
      else lines.push(field);
    }
    return "  {\n    " + lines.join(",\n    ") + "\n  }";
  });
  return "[\n" + rows.join(",\n") + "\n]";
}

function cohortKey(row) {
  const {dataset_sha256, universe_mask_hash, price_mode, scope, start_day, end_day} = row;
  return {dataset_sha256, universe_mask_hash, price_mode, scope, start_day, end_day};
}
function showPage(name, source = null) {
  page = name;
  const independent = !["compare", "audit"].includes(page);
  for (const btn of $("nav").children) {
    const id = btn.dataset.page;
    $(id).hidden = page !== id || (!group && !independent);
    if (page === id) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  }
  $("groupRow").hidden = !group || independent;
  $("empty").hidden = !!group || independent || overview.status === "error";
  if (page === "compare") loadComparison();
  if (page === "gallery") loadReports();
  if (page === "factors") loadScreens(screenOffset, source);
  if (page === "diagnostics") loadDiagnostics();
  if (page === "memory") loadMemory();
  if (page === "decisions") loadDecisions();
}
for (const btn of $("nav").children) btn.onclick = () => showPage(btn.dataset.page);
$("reports").onclick = () => showPage("gallery");
$("goFactors").onclick = () => showPage("factors");
$("screenStats").onclick = $("goFactors").onclick;
function refresh() {
  ui.write($("sync"), msg("读取中…"));
  request("overview", data => {
    if (!overview && page === "compare" && !data.cohorts.length && data.screens_count) page = "factors";
    overview = data;
    $("unlock").hidden = true;
    $("desk").hidden = $("nav").hidden = false;
    $("sync").className = "";
    ui.write($("sync"), msg("已刷新 {0}", ui.time(new Date(), "time")));
    $("version").textContent = "v" + data.version + " · UI 3";
    $("path").textContent = $("path").title = data.workspace;
    const failed = data.status === "error";
    message("notice", failed ? msg("无法读取台账，请保留原库和 WAL 并检查版本与完整性。 {0}", data.error) : "");
    const groups = data.cohorts;
    const total = key => groups.reduce((sum, g) => sum + g[key], 0);
    $("datasetCount").textContent = failed ? "—" : count(data.datasets.length);
    $("cohortCount").textContent = failed ? "—" : count(groups.length);
    $("screenCount").textContent = failed ? "—" : count(data.screens_count);
    $("trialCount").textContent = failed ? "—" : count(total("count"));
    $("evalCount").textContent = failed ? "—" : count(total("eval_count"));
    $("reportCount").textContent = count(data.reports_count);
    $("cohort").replaceChildren();
    groups.forEach((g, i) => {
      const span = (g.start_date ?? g.start_day) + " – " + (g.end_date ?? g.end_day - 1);
      const label = [g.scope, span, g.price_mode, short(g.dataset_sha256), short(g.universe_mask_hash)].join("  ·  ");
      const opt = new Option(label, i);
      opt.title = JSON.stringify(cohortKey(g));
      $("cohort").add(opt);
      if (group && JSON.stringify(cohortKey(g)) === JSON.stringify(cohortKey(group))) opt.selected = true;
    });
    resetGroup();
    showPage(page);
  });
}
$("refresh").onclick = refresh;
setInterval(() => {
  if (document.hidden || !token || !overview || $("sync").className) return;
  request("overview", data => {
    if (overview.fingerprint !== data.fingerprint) {
      ui.write($("sync"), msg("工作区已变更，请刷新"));
      $("sync").className = "changed";
    }
  }, undefined, true);
}, 30000);

function resetGroup(outcome) {
  clearTimeout(searchTimer);
  const previous = group;
  group = overview.cohorts[$("cohort").selectedIndex];
  const same = !outcome && group && previous && JSON.stringify(cohortKey(group)) === JSON.stringify(cohortKey(previous));
  if (!same) {
    chosen.clear();
    muted.clear();
    chartDay = foldFocus = undefined;
    trialPage = {};
    $("fingerprint").value = outcome?.experiment_hash || "";
    if (outcome) {
      $("tier").value = "";
      chosen.add(outcome.trial_id);
    }
    $("params").reset();
  }
  curves = [];
  $("ranking").replaceChildren();
  resetAudit();
  for (const key of ["curves", "trials"]) requests.get(key)?.abort();
  if (!group) {
    pendingComparison = null;
    return;
  }
  $("cohort").title = $("cohort").selectedOptions[0].title;
  const summary = msg("{0} 条试验 · {1} 条压缩", count(group.count), count(group.compressed));
  ui.write($("groupMeta"), group.margin_trials ? ui.join([summary,
    msg("保证金 {0} · 强平 {1}", count(group.margin_trials), count(group.margin_calls))]) : summary);
  for (const th of document.querySelectorAll(".margin-col")) th.hidden = !group.margin_trials;
  if (group.compressed && !same) $("params").elements.n_blocks.value = 16;
  pendingComparison = {initial:!outcome && (!same || !!pendingComparison?.initial), outcome};
  loadComparison();
}

// Refreshing a memory, screening or audit page need not decode any trial
// rows or daily curves. Read them once when the comparison becomes visible.
function loadComparison() {
  if (page !== "compare" || !pendingComparison) return;
  const {initial, outcome} = pendingComparison;
  pendingComparison = null;
  updateSelection();
  if (outcome) renderRanking({trials:[outcome], total:1});
  else ranking(initial, trialPage);
}
$("cohort").onchange = () => resetGroup();
function drawer(title) {
  ui.write($("drawerTitle"), title);
  $("detail").replaceChildren();
  $("drawer").showModal();
  $("drawer").scrollTop = 0;
  return $("detail");
}
$("close").onclick = () => $("drawer").close();
$("datasets").onclick = () => {
  const panel = drawer(msg("已登记数据集"));
  if (!overview.datasets.length) {
    panel.append(element("p", overview.error || msg("未登记行情文件。仅保存试验不会复制行情。")));
    return;
  }
  const filter = element("input"), list = element("div"), total = element("span");
  Object.assign(filter, {type:"search", maxLength:64});
  ui.attr(filter, "placeholder", msg("按市场 ID 或文件指纹筛选"));
  ui.attr(filter, "aria-label", msg("按市场 ID 或文件指纹筛选"));
  total.setAttribute("role", "status");
  const search = element("div", null, "row");
  search.append(filter, total);
  panel.append(element("p", msg("用市场 ID 加载行情。复查切片时，先按回执还原同一截止日。")), search, list);
  function show() {
    const q = filter.value.trim().toLowerCase();
    const rows = overview.datasets.filter(d => d.dataset_sha256.includes(q) || d.sha256.includes(q));
    total.textContent = rows.length + " / " + overview.datasets.length;
    list.replaceChildren();
    if (!rows.length) list.append(element("p", msg("无匹配记录。临时切片的 ID 与原市场不同。")));
    for (const d of rows) {
      const file = element("details"), id = element("pre", d.dataset_sha256, "marketId");
      id.tabIndex = 0;
      file.append(element("summary", msg("文件 SHA-256 · {0}", d.parquet_exists ? "Parquet " + size(d.parquet_bytes) :
        msg("未找到 Parquet 文件"))), element("code", d.sha256));
      list.append(element("h3", msg("{0} · 市场 ID (dataset_sha256)", d.price_mode === "raw" ? msg("原始价") : msg("复权价"))), id, file);
      if (d.parquet_exists) list.append(readRequest(msg("按市场 ID 加载"), "load_market", {dataset_sha256:d.dataset_sha256}));
    }
  }
  filter.oninput = show;
  show();
  filter.focus();
};
function detail(row) {
  const panel = drawer(msg("试验详情 · {0}", nameOf(row)));
  panel.append(element("code", strategyLabel(row), "trialTitle"));
  panel.append(tier(row.audit_tier), element("p", row.has_exact_returns ? msg("精确收益") : msg("仅保留压缩块")));
  panel.append(readRequest(msg("让 AI 核对这条试验"), "get_trial", {trial_id:row.trial_id}));
  const margin = row.config.initial_margin_bps != null;
  panel.append(element("h3", margin ? msg("保证金账户") : msg("现金账户")));
  const metrics = element("dl", "", "account");
  for (const [key, label] of [["avg_gross_exposure", "平均总敞口"], ["avg_net_exposure", "平均净敞口"],
      ["cash_interest_atoms", "现金利息"], ["margin_interest_atoms", "融资利息"], ["short_rebate_atoms", "空头返息"],
      ["borrow_fee_atoms", "借券费"], ["n_margin_calls", "强平次数"], ["bankruptcy_writeoff_atoms", "破产核销"]]) {
    if (!margin && !key.startsWith("avg_") && key !== "cash_interest_atoms" && key !== "bankruptcy_writeoff_atoms") continue;
    const term = element("dt", msg(label));
    term.title = key;
    const value = key.startsWith("avg_") ? percent(row[key]) : key.endsWith("_atoms") ? atomLabel(row[key]) + " atoms" : count(row[key]);
    metrics.append(term, element("dd", value));
  }
  if (row.n_delistings != null && row.delist_cash_atoms != null) {
    for (const [key, label] of [["n_delistings", "退市次数"], ["delist_cash_atoms", "退市结算"]]) {
      const term = element("dt", msg(label));
      term.title = key;
      metrics.append(term, element("dd", count(row[key]) + (key.endsWith("_atoms") ? " atoms" : "")));
    }
  }
  for (const [key, label] of [["spread_feature", "全价差列"], ["volume_feature", "执行量列"],
      ["impact_vol_window", "冲击波动率窗口"], ["impact_vol_fallback_bps", "回退波动率 (bps)"],
      ["delist_mode", "退市模式"], ["delist_haircut_bps", "退市折价 (bps)"], ["delist_stale_days", "退市缺报价天数"]]) {
    if (row.config[key] == null || (key === "delist_mode" && row.config[key] === "explicit")) continue;
    const term = element("dt", msg(label));
    term.title = key;
    metrics.append(term, element("dd", String(row.config[key])));
  }
  for (const [key, label] of [["top_pct", "做多前"], ["bottom_pct", "做空后"]]) {
    if (row.config[key] != null) metrics.append(element("dt", msg(label)), element("dd", row.config[key] + "%"));
  }
  panel.append(metrics);
  if (row.option_fills != null) {
    const table = element("dl", "", "account");
    for (const [key, label] of [["option_candidates", "合约候选"], ["option_fills", "期权成交"],
        ["option_rejections", "未成交"], ["option_broken_combos", "组合未完整成交"],
        ["option_pnl_atoms", "期权损益 / atoms"], ["open_contracts", "期末合约数"],
        ["hedge_fills", "股票对冲成交"], ["hedge_rejections", "对冲未完成"],
        ["option_sizing_rejections", "仓位规模拒单"], ["option_limit_rejections", "风险限额拒单"],
        ["option_limit_missing", "其中缺少风险数据"], ["option_path_gaps", "缺少盘中路径"], ["option_stale_marks", "沿用旧估值"], ["option_margin_calls", "追保次数"],
        ["option_liquidation_failures", "强平失败"]]) {
      table.append(element("dt", msg(label)), element("dd", key.endsWith("_atoms") ? atomLabel(row[key]) : count(row[key])));
    }
    panel.append(element("h3", msg("期权 · 10,000 atoms = 1 USD")), table);
    if (row.options) panel.append(element("pre", JSON.stringify(row.options, null, 2)));
  }
  for (const key of ["warnings", "config", ...(row.schedule ? ["schedule"] : []),
                     ...(row.schedule_specs ? ["schedule_specs"] : []),
                     ...(row.factor_code ? ["factor_code"] : []),
                     ...(row.factor_code && row.config.top_pct == null ? ["top_k"] : []),
                     "spec_hash", "experiment_hash", "causal_scope",
                     "user_attested_features", "dataset_sha256", "universe_mask_hash"]) {
    const value = row[key] ?? null;
    const content = key === "schedule" && Array.isArray(value) ? scheduleText(value) :
      typeof value === "string" ? value : JSON.stringify(value, null, 2);
    panel.append(element("h3", key), element("pre", content));
  }
}

function ranking(initial = false, {offset = 0, viewId} = {}, changed = false) {
  clearTimeout(searchTimer);
  requests.get("trials")?.abort();
  $("prev").disabled = $("next").disabled = true;
  const fingerprint = $("fingerprint");
  if (!fingerprint.validity.valid) {
    $("ranking").replaceChildren();
    trialPage = {};
    ui.write($("paging"), msg("指纹只含数字和字母 a 至 f。"));
    return;
  }
  const {dataset_sha256: dataset, universe_mask_hash: universe, ...rest} = cohortKey(group);
  const query = new URLSearchParams({dataset, universe, ...rest, limit, offset,
    sort: $("sort").value, order: $("order").value});
  if ($("tier").value) query.set("audit_tier", $("tier").value);
  if (fingerprint.value) query.set("fingerprint", fingerprint.value);
  if (viewId) query.set("view_id", viewId);
  request("trials?" + query, data => renderRanking(data, offset, initial, changed));
}

function renderRanking({trials, total, view_id, expired}, offset = 0, initial = false, changed = false) {
  if (expired || offset && offset >= total) return ranking(initial, {}, true);
  trialPage = {offset, viewId:view_id};
  if (initial) {
    const exact = trials.filter(r => r.has_exact_returns);
    for (const r of (exact.length ? exact : trials).slice(0, 3)) chosen.add(r.trial_id);
  }
  const table = $("ranking");
  table.replaceChildren();
  for (const r of trials) {
    const tr = table.insertRow();
    const check = element("input");
    check.type = "checkbox";
    ui.attr(check, "aria-label", msg("对比 {0}", nameOf(r)));
    check.checked = chosen.has(r.trial_id);
    check.onchange = () => {
      if (check.checked) chosen.add(r.trial_id);
      else chosen.delete(r.trial_id);
      muted.delete(r.trial_id);
      updateSelection();
    };
    tr.insertCell().append(check);
    const name = tr.insertCell();
    const strategy = strategyLabel(r), show = action(strategy, () => detail(r), "link");
    ui.attr(show, "title", ui.join([strategy, r.experiment_hash || r.spec_hash]));
    ui.attr(show, "aria-label", msg("查看 {0} · {1}", strategy, nameOf(r)));
    name.append(show, element("code", nameOf(r)));
    if (r.warnings?.includes("synthetic_market")) name.append(element("small", msg("合成")));
    if (!r.has_exact_returns) name.append(element("small", msg("压缩")));
    if (r.config.initial_margin_bps != null) name.append(element("small", msg("保证金")));
    if (r.option_fills != null) name.append(element("small", r.includes_stock ? msg("股票 + 期权") : msg("期权")));
    if (r.bankrupt) name.append(element("small", msg("破产")));
    tr.insertCell().append(tier(r.audit_tier));
    tr.insertCell().textContent = number(r.sharpe, 3);
    for (const key of ["net_return", "annualized_return", "max_drawdown"]) {
      const n = r[key];
      const cell = tr.insertCell();
      cell.textContent = percent(n);
      if (key.endsWith("_return")) cell.className = n > 0 ? "positive" : n < 0 ? "danger" : "";
    }
    tr.insertCell().textContent = r.turnover == null ? "—" : number(r.turnover) + "×";
    tr.insertCell().textContent = atomLabel(r.cash_interest_atoms);
    if (group.margin_trials) {
      tr.insertCell().textContent = percent(r.avg_gross_exposure) + " / " + percent(r.avg_net_exposure);
      tr.insertCell().textContent = atomLabel(r.borrow_fee_atoms);
      const calls = tr.insertCell();
      calls.textContent = count(r.n_margin_calls);
      if (r.n_margin_calls) calls.className = "danger";
    }
    tr.insertCell().textContent = count(r.eval_count);
  }
  const range = total ? (offset + 1) + " – " + (offset + trials.length) + " / " + count(total) : msg("没有匹配的试验");
  ui.write($("paging"), changed ? msg("排行已变，已从第一页重新读取 · {0}", range) : range);
  $("prev").disabled = !offset;
  $("next").disabled = offset + trials.length >= total;
  $("prev").onclick = () => ranking(false, {offset:Math.max(0, offset - limit), viewId:view_id});
  $("next").onclick = () => ranking(false, {offset:offset + trials.length, viewId:view_id});
  if (initial) updateSelection();
  else updateChecks();
}
$("fingerprint").oninput = () => {
  trialPage = {};
  $("prev").disabled = $("next").disabled = true;
  clearTimeout(searchTimer);
  requests.get("trials")?.abort();
  searchTimer = setTimeout(() => ranking(), 180);
};
for (const id of ["tier", "sort"]) $(id).onchange = () => ranking();
$("order").onclick = () => {
  const order = $("order");
  order.value = order.value === "desc" ? "asc" : "desc";
  ui.write(order, order.value === "desc" ? msg("↓ 降序") : msg("↑ 升序"));
  ranking();
};
$("clear").onclick = () => {
  chosen.clear();
  muted.clear();
  for (const box of $("ranking").querySelectorAll("input")) box.checked = false;
  updateSelection();
};
function updateChecks() {
  ui.write($("selection"), msg("已选 {0} / 8", chosen.size));
  $("clear").disabled = !chosen.size;
  for (const box of $("ranking").querySelectorAll("input")) box.disabled = !box.checked && chosen.size >= 8;
}
function updateSelection() {
  updateChecks();
  requests.get("curves")?.abort();
  curves = [];
  $("notes").replaceChildren();
  $("legend").replaceChildren();
  message("curveScope", "");
  $("foldScope").hidden = true;
  $("inspector").hidden = $("worst").disabled = true;
  if (!chosen.size) return plot();
  ui.write($("plot"), msg("正在读取曲线…"));
  request("curves", data => {
    curves = data.curves;
    const context = [];
    if (curves.some(r => r.warnings?.includes("synthetic_market"))) context.push(msg("含合成数据"));
    if (curves.some(r => r.audit_tier === "EXTERNAL_MATRIX")) context.push(msg("含外部信号矩阵"));
    if (curves.some(r => r.price_mode === "adjusted")) context.push(msg("使用复权价格"));
    if (curves.some(r => r.uses_external_features || r.user_attested_features?.length)) context.push(msg("外部特征时点待核验"));
    if (curves.some(r => r.compressed_only)) context.push(msg("压缩试验无逐日曲线"));
    message("curveScope", ui.join(context));
    curves.forEach((r, i) => {
      if (r.compressed_only) {
        const block = element("details");
        block.append(element("summary", msg("{0} 仅保留 16 块摘要，无法还原逐日曲线", nameOf(r))),
          element("pre", msg("样本数 · 均值 · M2\n{0}", r.blocks.map(b => b.join("  ·  ")).join("\n"))));
        $("notes").append(block);
        return;
      }
      if (r.path_unavailable) {
        $("notes").append(element("p",
          msg("{0} 的日收益舍入为 −100%，无法还原当日正余额，未绘制该曲线。破产状态以试验记录为准。", nameOf(r))));
        return;
      }
      if (r.log_points) {
        r.points = r.log_points;
        $("notes").append(element("p", msg("{0} 的净值超出浮点范围。显示该曲线时使用对数坐标，回撤仍按每日收益计算。", nameOf(r))));
      }
      const btn = action("", () => {
        if (muted.has(r.trial_id)) muted.delete(r.trial_id);
        else muted.add(r.trial_id);
        btn.setAttribute("aria-pressed", !muted.has(r.trial_id));
        plot();
      });
      const strategy = strategyLabel(r);
      ui.attr(btn, "title", msg("显示或隐藏 {0} · {1}", strategy, nameOf(r)));
      btn.append(element("span", strategy), element("code", nameOf(r)));
      btn.setAttribute("aria-pressed", !muted.has(r.trial_id));
      const icon = svg(btn, "svg", {viewBox:"0 0 20 14"});
      svg(icon, "path", {d:"M1 7H19", stroke:colors[i], "stroke-width":2.5});
      svg(icon, "circle", {cx:10,cy:7,r:3.5,fill:colors[i],stroke:"none"});
      btn.prepend(icon);
      $("legend").append(btn);
      if (r.bankrupt) $("notes").append(element("p", msg("{0} 在交易日 {1} 破产，净值归零。", nameOf(r), r.bankruptcy_day)));
      if (r.approximate_path) $("notes").append(element("p",
        msg("{0} 的日收益对应多种可能的余额。曲线和回撤日期为近似值，最大回撤幅度以试验记录为准。", nameOf(r))));
    });
    if (curves.length > 1) $("notes").append(readRequest(msg("让 AI 比较勾选的 {0} 条试验（含已隐藏曲线）", curves.length),
      "compare_trials", {trial_ids:curves.map(r => r.trial_id)}));
    plot();
  }, {trial_ids: [...chosen], max_points: 1000});
}

const colors = ["#087c9f", "#d07a31", "#169573", "#7360b4", "#b94d65", "#586571", "#a58508", "#4470cf"];
let preferLog = false;
for (const btn of $("scale").children) btn.onclick = () => {
  preferLog = btn === $("scale").lastElementChild;
  plot();
};

function logLabel(value, digits) {
  if (value === null) return number(0, digits);
  if (value >= Math.log(.01) && value < 10) return number(Math.exp(value), digits);
  const exponent = Math.floor(value / Math.LN10);
  const mantissa = number(Math.exp(value - exponent * Math.LN10), digits);
  return Number(mantissa) === 10 ? number(1, digits) + "e" + (exponent + 1) : mantissa + "e" + exponent;
}

function canvas(node, height, label) {
  node.replaceChildren();
  return svg(node, "svg", {height, role:"img", "aria-label":label});
}
function line(root, x1, y1, x2, y2, stroke = "#e4ecef", dash = "") {
  return svg(root, "line", {x1, y1, x2, y2, stroke, "stroke-dasharray":dash || "none"});
}
function label(root, x, y, text, anchor = "middle", cls = "") {
  return svg(root, "text", {x, y, "text-anchor":anchor, class:cls}, text);
}
function nearest(points, day) {
  let l = 0, r = points.length - 1;
  while (l < r) {
    const m = (l + r) >> 1;
    if (points[m][0] < day) l = m + 1;
    else r = m;
  }
  return l && day - points[l-1][0] < points[l][0] - day ? points[l-1] : points[l];
}
function plot() {
  const width = $("plot").clientWidth;
  if (!width) return;
  const active = curves.filter(r => r.points.length && !muted.has(r.trial_id));
  const forceLog = active.some(r => r.log_points);
  const logScale = preferLog || forceLog;
  $("scale").firstElementChild.disabled = forceLog;
  $("scale").firstElementChild.setAttribute("aria-pressed", !logScale);
  $("scale").lastElementChild.setAttribute("aria-pressed", logScale);
  const fold = active.length === 1 && active[0].trial_id === foldFocus?.trial ? foldFocus : null;
  $("foldScope").hidden = !fold;
  if (!active.length) {
    $("inspector").hidden = $("worst").disabled = true;
    const text = !chosen.size ? msg("勾选下方试验，比较最多 8 条曲线。") :
      curves.some(r => r.points.length) ? msg("点击图例重新显示曲线。") : msg("没有可绘制的逐日收益。");
    $("plot").replaceChildren(element("div", text, "empty"));
    return;
  }
  const left = forceLog ? 78 : 64, right = width - 15, top = 21, bottom = 181, ddTop = 218, ddEnd = 285;
  const root = canvas($("plot"), ddEnd + 30, msg("归一化净值与回撤。点击图表固定交易日，或用下方滑块逐日查看。"));
  const start = group.start_day, end = group.end_day - 1;
  const x = day => left + (right-left) * (day-start) / Math.max(end-start, 1);
  if (fold) {
    const a = x(Math.max(start, fold.start - .5)), b = x(Math.min(end, fold.end - .5));
    svg(root, "rect", {x:a, y:top, width:Math.max(1, b-a), height:ddEnd-top, fill:"#e3f3f6"});
    ui.write($("foldLabel"), msg("第 {0} / {1} 折 · 着色区间 [{2}, {3}) · 回撤按整条曲线计算",
      fold.index + 1, fold.total, fold.start, fold.end));
    $("foldStart").onclick = () => inspectDay(fold.start, true);
    $("foldEnd").onclick = () => inspectDay(fold.end-1, true);
    $("foldBack").onclick = () => {
      currentDecision = fold.id;
      currentFold = fold.index;
      decisionOffset = fold.page;
      candidateOffset = fold.offset;
      showFoldPage("decisions");
    };
  }
  const scale = (v, row) => logScale && !row?.log_points ? Math.log(v) : v;
  let low = scale(1), high = low, trough = 0;
  for (const row of active) for (const [, nav, dd] of row.points) {
    const value = scale(nav, row);
    if (Number.isFinite(value)) {
      low = Math.min(low, value);
      high = Math.max(high, value);
    }
    trough = Math.min(trough, dd);
  }
  if (!trough) trough = -.001;
  const margin = Math.max((high-low) * .06, .00025);
  low -= margin;
  high = Math.min(Number.MAX_VALUE, high + margin);
  if (!logScale) low = Math.max(0, low);
  const y = (v, row) => v === null || (logScale && !row?.log_points && v <= 0) ? bottom :
    top + (bottom-top) * ((high-scale(v, row)) / (high-low));
  const water = dd => ddTop + (ddEnd-ddTop) * dd / trough;
  const ticks = Math.min(end-start || 1, Math.max(1, Math.floor((right-left)/100)));
  for (let i = 0; i <= ticks; i++) {
    const day = start + Math.round((end-start)*i/ticks);
    line(root, x(day), top, x(day), ddEnd, "#e7eff2", "3 4");
    label(root, x(day), ddEnd+20, day);
    if (end === start) break;
  }
  for (let i = 0; i <= 4; i++) {
    const yy = top + (bottom-top)*i/4;
    line(root, left, yy, right, yy);
    const tick = high-(high-low)*(i/4);
    label(root, left-9, yy+4, (logScale ? logLabel : number)(tick, high-low < .1 ? 4 : 2), "end");
  }
  for (let i = 0; i <= 2; i++) {
    const dd = trough*i/2;
    line(root, left, water(dd), right, water(dd));
    const tick = dd && Math.abs(dd) < .0005 ? (dd * 100).toExponential(0) + "%" : percent(dd, 1);
    label(root, left-9, water(dd)+4, tick, "end");
  }
  label(root, 0, 11, logScale ? msg("净值 · 对数") : msg("净值"), "start", "axis");
  label(root, 0, ddTop-13, msg("回撤"), "start", "axis");
  label(root, 0, ddEnd+20, msg("交易日"), "start");
  line(root, left, y(1), right, y(1), "#9cb6c1", "5 4");
  for (const r of active) {
    const color = colors[curves.indexOf(r)];
    const path = fn => "M" + r.points.map(p => number(x(p[0])) + "," + number(fn(p))).join("L");
    const trace = path(p => water(p[2]));
    const last = r.points.at(-1);
    svg(root, "path", {d:trace+"V"+ddTop+"H"+left+"Z", fill:color, opacity:.08});
    for (const [d, weight] of [[path(p => y(p[1], r)), 1.85], [trace, 1.25]]) {
      svg(root, "path", {d, fill:"none", stroke:color, "stroke-width":weight, "stroke-linejoin":"round"});
    }
    const cx = x(last[0]), cy = y(last[1], r);
    svg(root, "circle", {cx, cy, r:r.bankrupt ? 4 : 3, fill:r.bankrupt ? "#b64426" : color});
    if (r.bankrupt) label(root, cx, bottom+18, msg("破产"), cx > width/2 ? "end" : "start", "event");
  }
  const marker = svg(root, "g", {"pointer-events":"none"});
  const cursor = $("cursor");
  const cross = line(marker, 0, top, 0, ddEnd, "#526e7b", "4 3");
  let worst = null;
  $("inspection").replaceChildren();
  const tracks = active.map(r => {
    const color = colors[curves.indexOf(r)];
    const dots = [y, water].map(() => svg(marker, "circle", {r:3.5, fill:color, stroke:"white"}));
    const text = element("span"), row = element("div");
    const icon = svg(row, "svg", {viewBox:"0 0 10 10", "aria-hidden":"true"});
    svg(icon, "circle", {cx:5, cy:5, r:4, fill:color});
    ui.attr(row, "title", strategyLabel(r));
    row.append(element("code", nameOf(r)), text);
    $("inspection").append(row);
    for (const p of r.points) if (p[2] < (worst?.[2] ?? 0)) worst = p;
    return {r, dots, text};
  });
  $("inspector").hidden = false;
  $("sampleNote").hidden = !active.some(r => r.points.length < r.n_obs + 1);
  $("worst").disabled = worst == null;
  Object.assign(cursor, {min:start, max:end, disabled:start === end});
  function inspectDay(day, pin = false) {
    if (pin) chartDay = day;
    cursor.value = day;
    $("position").textContent = day;
    $("latest").disabled = day === end;
    cross.setAttribute("x1", x(day));
    cross.setAttribute("x2", x(day));
    for (const {r, dots, text} of tracks) {
      const ended = day > r.points.at(-1)[0];
      const [d, nav, dd] = nearest(r.points, day);
      const value = r.log_points ? logLabel(nav, 4) :
        nav > 0 && nav < .0001 ? nav.toExponential(4) : number(nav, 4);
      const values = msg("净值 {0}  回撤 {1}", value, percent(dd));
      ui.write(text, ended ? msg("已破产") : d === day ? values : msg("采样日 {0} · {1}", d, values));
      dots.forEach((dot,i) => {
        dot.setAttribute("visibility", ended ? "hidden" : "visible");
        dot.setAttribute("cx", x(d));
        dot.setAttribute("cy", i ? water(dd) : y(nav, r));
      });
    }
  }
  function pointerDay(e) {
    const px = Math.min(right, Math.max(left, e.clientX-root.getBoundingClientRect().left));
    return Math.round(start + (end-start)*(px-left)/(right-left));
  }
  root.onpointermove = e => {
    const day = pointerDay(e);
    if (day !== cursor.valueAsNumber) inspectDay(day);
  };
  root.onclick = e => inspectDay(pointerDay(e), true);
  root.onpointerleave = () => inspectDay(chartDay ?? end);
  cursor.oninput = () => inspectDay(cursor.valueAsNumber, true);
  $("worst").onclick = () => { if (worst) inspectDay(worst[0], true); };
  $("latest").onclick = () => inspectDay(end, true);
  inspectDay(chartDay ?? end);
}

function resetAudit() {
  requests.get("audit")?.abort();
  histogram = null;
  $("hist").replaceChildren();
  $("bin").textContent = "";
  $("histCard").hidden = true;
  $("results").hidden = true;
  $("auditState").textContent = "";
}
$("params").oninput = resetAudit;
$("params").onsubmit = async event => {
  event.preventDefault();
  resetAudit();
  $("run").disabled = true;
  ui.write($("run"), msg("计算中…"));
  const args = {cohort:cohortKey(group), allow_approximate:$("params").elements.allow_approximate.checked};
  for (const [key, value] of new FormData($("params"))) {
    if (value !== "" && key !== "allow_approximate") args[key] = key === "metric" ? value : Number(value);
  }
  await request("audit", renderAudit, args);
  $("run").disabled = false;
  ui.write($("run"), msg("运行审验"));
};
function renderAudit({dsr:d, pbo:p, pbo_error, histogram:bins, warnings, screening:s}) {
  $("results").hidden = false;
  $("scores").replaceChildren();
  for (const [key, value] of [["DSR", percent(d.dsr)], ["PSR", percent(d.psr)], [msg("有效试验数 N_eff"), number(d.n_eff)],
    [msg("聚类数"), count(d.average_linkage_clusters)], ["PBO", percent(p?.pbo)], [msg("OOS 亏损概率"), percent(p?.prob_oos_loss)]]) {
    const card = element("div", key);
    card.append(element("b", value));
    $("scores").append(card);
  }
  const info = $("disclosures");
  info.replaceChildren(element("h2", msg("审计范围与告警")));
  for (const [title, row] of [["DSR", d], ["PBO", p]]) {
    if (!row) continue;
    const line = element("div", title, "row");
    line.append(tier(row.audit_tier), element("span", "verified = " + (row.verified ?? "—")),
      element("span", msg("原始 {0} · 退化排除 {1}", row.n_raw, row.n_degenerate_excluded)),
      element("span", row.degraded_by_compression ? msg("压缩降级") : msg("精确收益")));
    info.append(line);
  }
  if (s?.workspace_requests) {
    info.append(element("h3", msg("筛选历史 · 不计入 DSR 和 PBO 的试验数")),
      element("div", msg("工作区 {0} 次 · 价格口径相同且同源 {1} 次（其中本数据集 {2} 次）",
        count(s.workspace_requests), count(s.related_requests), count(s.exact_dataset_requests))));
    if (s.related_requests) info.append(element("div",
      msg("同源请求成功 {0} 次（因子 {1} 次、期权 {2} 次）· 拒绝 {3} 次 · 去重条件 {4} 项",
        count(s.successful), count(s.factor_requests), count(s.option_requests), count(s.rejected), count(s.distinct_conditions))));
    if (s.factor_requests) info.append(element("div",
      msg("因子项 {0} 个（含重复）· IC {1} 项 · 自相关 {2} 项", count(s.factor_slots), count(s.ic_cells), count(s.autocorrelation_cells))));
    if (s.after_trial_window) info.append(element("div",
      msg("按保守边界，筛选窗口延伸至试验期后 {0} 次。", count(s.after_trial_window)), "danger"));
    if (s.unaligned) info.append(element("div",
      msg("交易日历无法对齐 {0} 次，无法判断是否跨期。", count(s.unaligned)), "danger"));
  }
  info.append(element("p", msg("上游数据的时点可得性未经验证。破折号表示不可估计或不适用。")));
  for (const code of new Set([...warnings, ...d.warnings, ...(p?.warnings ?? [])])) info.append(warningText([code], "div"));
  if (p === null) {
    info.append(element("div", msg("PBO 无法估计 · {0}", pbo_error), "warning"));
    return;
  }
  $("histCard").hidden = false;
  histogram = bins;
  drawHistogram();
}
function drawHistogram() {
  const width = $("hist").clientWidth;
  if (!width || !histogram) return;
  const root = canvas($("hist"), 220, msg("CSCV Logit 分布，24 桶"));
  const {counts, edges} = histogram;
  const edgeLabel = (value, digits = 2) => number(Math.abs(value) < 1e-12 ? 0 : value, digits);
  const peak = Math.max(1, ...counts), step = (width-56)/counts.length;
  const summary = msg("{0} 组 · 24 桶", count(counts.reduce((a,b) => a+b)));
  ui.write($("bin"), summary);
  for (let i = 0; i <= 4; i++) {
    line(root, 40, 185-i*41, width-16, 185-i*41);
    label(root, 33, 189-i*41, Math.round(peak*i/4), "end");
  }
  counts.forEach((n, i) => {
    const h = 164*n/peak, x = 40 + i*step;
    const bar = svg(root, "rect", {x, y:185-h, width:Math.max(1,step-2), height:h,
      fill:(edges[i] + edges[i+1]) / 2 <= 0 ? "#ba643f" : "#237e96", tabindex:n ? 0 : -1});
    const text = msg("{0} 至 {1} · {2} 组", edgeLabel(edges[i],3), edgeLabel(edges[i+1],3), n);
    svg(bar, "title", {}, text);
    bar.onpointerenter = bar.onfocus = () => { ui.write($("bin"), text); };
    bar.onpointerleave = bar.onblur = () => { ui.write($("bin"), summary); };
    if (i % (width > 630 ? 3 : 6) === 0) label(root, x, 205, edgeLabel(edges[i]));
  });
  const low = edges[0], high = edges.at(-1);
  if (low <= 0 && high >= 0 && high > low) {
    const x = 40 - low * (width-56) / (high-low);
    svg(root, "line", {class:"zero-axis", x1:x, x2:x, y1:16, y2:190, stroke:"#102f40",
      "stroke-width":1.5, "pointer-events":"none"});
  }
  label(root, width-16, 205, edgeLabel(high), "end");
}
new ResizeObserver(() => { if (curves.length) plot(); }).observe($("plot"));
new ResizeObserver(drawHistogram).observe($("hist"));

function clearReader() {
  requests.get("report")?.abort();
  report = null;
  $("reader").hidden = true;
  $("frame").removeAttribute("srcdoc");
}
function pageButtons(parent, data, length, run) {
  const prev = action(msg("上一页"), () => run(Math.max(0, data.offset - length)));
  const next = action(msg("下一页"), () => run(data.next_offset));
  prev.disabled = !data.offset;
  next.disabled = data.next_offset == null;
  const range = (data.offset + 1) + "–" + (data.next_offset ?? data.total) + " / " + count(data.total);
  parent.replaceChildren(prev, element("small", range), next);
  parent.hidden = data.total <= length;
}
const methodName = r => r.method === "walk_forward" ? msg("走步验证") : msg("净化交叉验证");
const warningHints = new Map([
  ["incomplete_option_stress", msg("部分期权压力测试结果缺失。")],
  ["incomplete_option_risk", msg("部分期权风险指标缺失。")],
  ["external_matrix_history_and_signal_timing_are_unverified", msg("尚未核验外部矩阵的历史记录与信号可见时间。")],
  ["wide_integer_attribution_fallback", msg("归因计算已改用更宽的整数。")],
  ["risk_free_rate_mismatch_with_ledger_cash_rate", msg("统计采用的无风险利率与账本现金利率不同。")],
  ["risk_free_adjusted_statistics_while_ledger_cash_earns_zero", msg("统计已扣除无风险收益，账本现金不计息。")],
  ["serial_correlation_lo_annualization_warning", msg("收益存在序列相关，解读年化指标时请留意 Lo 调整。")],
  ["summary_only_iid_moments_and_independent_trial_bound", msg("仅有摘要，矩估计假设独立同分布，试验数上界按独立试验计算。")],
  ["large_trial_pool_uses_exact_participation_rate_without_average_linkage_clustering", msg("试验池较大，使用精确参与率，未进行平均联接聚类。")],
  ["selected_trial_excluded", msg("所选试验已被排除。")],
  ["no_eligible_trials", msg("没有符合条件的试验。")],
  ["risk_free_rate_unavailable_for_summary_only_inputs", msg("仅提供摘要时无法使用无风险利率。")],
  ["fewer_than_10_strategies", msg("策略少于 10 个。")],
  ["mean_pairwise_return_correlation_above_0.90", msg("策略收益的两两相关系数均值超过 0.90。")],
  ["returns_below_minus_one_use_signed_products_without_portfolio_interpretation", msg("存在低于 −100% 的收益，带符号连乘结果不能解释为组合收益。")],
  ["compressed_moments_do_not_determine_oos_compound_loss", msg("仅凭压缩后的矩无法算出样本外复合亏损。")],
  ["constant_nonzero_fold_ranked_by_signed_limit_affected_score_diagnostics_unavailable", msg("非零常数折按带符号极限排序，受影响的评分诊断不可用。")],
  ["compressed_chan_blocks_use_16_blocks_and_approximate_edge_trimming", msg("压缩计算使用 16 个分块，边界采用近似裁剪。")],
  ["synthetic_market", msg("使用合成数据。")],
  ["delist_price_ignored", msg("未使用退市结算价，缺少期末报价的样本不计入因子收益。")],
  ["overlapping_oos_folds_use_latest_selection", msg("测试区间重叠，从接管日开始使用新一折的选择。")],
  ["oos_gaps_carry_inventory_without_rebalancing", msg("测试区间有空档，空档期保留持仓且不调仓。")],
  ["embargo_shorter_than_lookback", msg("隔离期短于回看窗口，需复查训练与测试的时点。")],
  ["upstream_feature_timing_unverified", msg("尚未核验外部特征的历史可见时间。")],
  ["option_quote_simulation", msg("使用期权报价模拟成交。")],
  ["option_exercise_scenario", msg("行权和指派采用情景假设。")]
]);
function warningText(codes, tag = "p") {
  const node = element(tag, ui.join(codes.map(code => warningHints.get(code) || code), " "), "warning");
  node.title = codes.join(", ");
  return node;
}
let decisionOffset = 0, currentDecision, currentFold = 0, candidateOffset = 0;

// A receipt can refer to a record outside the newest page. Keep the
// identifier in this tab only and pass no unparsed text to the server.
function recordFind(id, label, pattern, fromReceipt, open) {
  const form = $(id), input = element("input");
  Object.assign(input, {type:"search", required:true, spellcheck:false, autocomplete:"off"});
  ui.attr(input, "placeholder", msg("粘贴编号或回执"));
  ui.attr(input, "aria-label", label);
  ui.attr(input, "aria-description", msg("也可粘贴研究回执的 JSON，页面只会提交{0}", label));
  input.oninput = () => ui.attr(input, "validity", "");
  form.append(input, element("button", msg("打开")));
  form.onsubmit = event => {
    event.preventDefault();
    let key = input.value.trim();
    if (key.startsWith("{") && key.length <= 262144) {
      try { key = fromReceipt(JSON.parse(key)); }
      catch { key = null; }
    }
    if (typeof key !== "string" || key.length > 64 || !pattern.test(key.toLowerCase())) {
      ui.attr(input, "validity", msg("请粘贴完整的{0}，或包含该编号的研究回执。", label));
      return input.reportValidity();
    }
    input.value = "";
    open(key.toLowerCase());
  };
}
recordFind("studyFind", msg("筛选编号"), /^scr_[0-9a-f]{16}$/, r => r.original_screen_id, id => {
  currentScreen = id;
  selectedSource = null;
  loadScreens();
});
recordFind("decisionFind", msg("选优编号"), /^[0-9a-f]{64}$/, r => r.walk_forward?.selection_id, id => {
  currentDecision = id;
  currentFold = candidateOffset = 0;
  loadDecisions();
});

function showFoldPage(name) {
  showPage(name);
  const section = $(name);
  section.scrollIntoView({block:"start"});
  section.querySelector("h2").focus({preventScroll:true});
}
function showOutcome(decision) {
  // Only the registered continuous OOS experiment identifies the curve.
  // A winning candidate's first-fold spec can refer to a different trial.
  const {dataset_sha256:dataset, price_mode, experiment_hash:fingerprint} = decision;
  const query = new URLSearchParams({dataset, price_mode, fingerprint, scope:"wf_oos", limit:2});
  request("trials?" + query, ({trials, total}) => {
    if (page !== "decisions" || currentDecision !== decision.selection_id || currentFold !== decision.fold) return;
    const row = trials[0];
    if (total !== 1 || row.experiment_hash !== fingerprint) {
      return message("problem", msg("无法唯一定位这次走步验证的样本外试验，请刷新并检查工作区。"));
    }
    const key = JSON.stringify(cohortKey(row));
    const index = overview.cohorts.findIndex(g => JSON.stringify(cohortKey(g)) === key);
    if (index < 0) return message("problem", msg("工作区新增了研究组，请先刷新。"));
    $("cohort").selectedIndex = index;
    resetGroup(row);
    foldFocus = {trial:row.trial_id, id:decision.selection_id, page:decisionOffset, offset:candidateOffset,
      index:decision.fold, total:decision.n_folds, start:decision.test_start, end:decision.test_end};
    chartDay = foldFocus.start;
    showFoldPage("compare");
  });
}
function loadDecisions(start = decisionOffset) {
  const list = $("decisionList"), detail = $("decisionView");
  list.replaceChildren();
  detail.replaceChildren();
  $("decisionCount").textContent = "";
  $("decisionPager").hidden = true;
  request("selections?limit=10&offset=" + start, data => {
    if (start !== decisionOffset) currentDecision = null;
    decisionOffset = start;
    ui.write($("decisionCount"), msg("{0} 条", count(data.total)));
    if (!data.total) {
      detail.append(element("p", msg("暂无选优记录。通过工作区会话或 validate 运行走步验证或净化交叉验证后，刷新此页。"), "empty"));
      return;
    }
    if (!data.selections.length) return loadDecisions(0);
    if (currentDecision && !data.selections.some(r => r.selection_id === currentDecision)) {
      data.selections.unshift({selection_id:currentDecision});
    }
    for (const r of data.selections) {
      const name = r.method ? msg("{0} · {1} 折", methodName(r), r.n_folds) : msg("当前选优记录");
      const btn = action(name, () => {
        for (const item of list.children) item.setAttribute("aria-pressed", String(item === btn));
        const same = currentDecision === r.selection_id;
        readFold(r.selection_id, same ? currentFold : 0, same ? candidateOffset : 0);
      });
      btn.append(element("small", short(r.selection_id) + (r.metric ? " / " + r.metric : "")));
      btn.title = r.selection_id;
      list.append(btn);
    }
    pageButtons($("decisionPager"), data, 10, loadDecisions);
    ([...list.children].find(b => b.title === currentDecision) || list.firstElementChild).click();
  });
}
function readFold(id, fold, start = 0) {
  const view = $("decisionView");
  const previous = view.contains(document.activeElement) ? document.activeElement.textContent : null;
  view.replaceChildren();
  const params = new URLSearchParams({selection_id:id, fold, offset:start, limit:20});
  request("selections?" + params, r => {
    currentDecision = id;
    currentFold = fold;
    candidateOffset = start;
    const header = element("div", null, "row space");
    const controls = element("div", null, "row foldNav");
    const back = action(msg("上一折"), () => readFold(id, fold-1));
    const next = action(msg("下一折"), () => readFold(id, r.next_fold));
    back.disabled = !fold;
    next.disabled = r.next_fold == null;
    const jump = element("input", null, "fold");
    Object.assign(jump, {type:"number", min:1, max:r.n_folds, value:fold+1});
    ui.attr(jump, "aria-label", msg("跳转到第几折"));
    jump.onchange = () => {
      if (!jump.value || !jump.checkValidity()) jump.value = fold+1;
      else if (+jump.value !== fold+1) readFold(id, +jump.value-1);
    };
    header.append(element("h2", ui.join([methodName(r), r.metric])));
    if (r.method === "walk_forward" && r.experiment_hash) {
      header.append(action(msg("查看样本外表现"), () => showOutcome(r), "link"));
    }
    controls.append(back, jump, element("strong", "/ " + r.n_folds), next);
    header.append(controls);
    const span = ([a,b]) => "[" + a + ", " + b + ")";
    view.append(header, element("p", msg("训练 {0}　测试 {1}　交易日编号从 0 起，右端不含。",
      r.train_windows.map(span).join(", "), span([r.test_start, r.test_end]))));
    if (r.skip_reason) view.append(element("div", r.search ? msg("仅保存搜索轨迹，无法重跑目标函数。") :
      msg("复算需要原始外部矩阵。"), "warning"));
    if (r.latest_handoff) selectionSources(view, r);
    const rows = r.search ? r.executions : r.candidates;
    const winnerLabel = msg("入选");
    const values = rows.map((x,i) => {
      const [slot, key, score] = r.search ? x : [start+i,x,r.scores[i]];
      const inactive = r.n_active && r.n_active[i] < r.min_active_bars;
      const status = score == null ? (r.search ? msg("剪枝") : msg("无评分")) :
        inactive ? msg("活跃不足") : r.winner === slot ? winnerLabel : msg("落选");
      const row = [slot, status, score == null ? "—" : String(score)];
      if (r.n_active) row.push(count(r.n_active[i]));
      return [...row, key.slice(0,12)];
    });
    const headings = [r.search ? msg("搜索序号") : msg("序号"), msg("结果"), msg("训练分数")];
    if (r.latest_handoff) {
      headings.splice(1, 0, msg("最近来源编号"));
      for (const value of values) value.splice(1, 0, "#" + r.latest_handoff.slots[value[0]]);
    }
    if (r.n_active) headings.push(msg("活跃日"));
    const body = diagnosticTable(view, msg("按提交顺序排列的候选"), [...headings,r.search ? msg("执行指纹") : msg("首折指纹")], values);
    values.forEach((v,i) => {
      if (v[0] === r.winner && v.includes(winnerLabel)) body.rows[i].className = "winner";
      body.rows[i].lastElementChild.title = r.search ? rows[i][1] : rows[i];
    });
    const pager = element("div", null, "row space pagination");
    pageButtons(pager, r, 20, pos => readFold(id,fold,pos));
    const note = r.winner == null ? msg("本折无人入选。") : msg("入选序号 {0}。", r.winner);
    view.append(pager, element("p", ui.join([note, msg("序号从 0 起，同分取首个合格候选。"),
      r.min_active_bars ? msg("至少活跃 {0} 日。", r.min_active_bars) : ""].filter(Boolean), " ")));
    const stats = element("div", null, "row");
    stats.append(tier(r.audit_tier), element("span", msg("本地运行 {0} 次　重放 {1} 次", count(r.eval_count), count(r.replay_count))),
      element("small", msg("本页仅展示已登记数据，未执行复算。")));
    view.append(stats);
    view.append(readRequest(msg("让 AI 核对本折候选"), "query_memory",
      {kind:"selection", selection_id:id, fold, limit:20, offset:start}));
    if (r.warnings.length) view.append(warningText(r.warnings));
    const info = element("details");
    const items = element("dl", null, "account");
    for (const [label, key] of [[msg("选优记录"),"selection_id"],[msg("数据集"),"dataset_sha256"],
      [msg("实验"),"experiment_hash"],[msg("选优摘要"),"selection_hash"]]) {
      const value = element("dd");
      value.append(element("code", r[key]));
      items.append(element("dt", label), value);
    }
    info.append(element("summary", msg("完整指纹")), items);
    view.append(info);
    if (r.search && r.states.length) {
      const states = element("details");
      states.append(element("summary", msg("本页搜索状态")));
      states.append(element("p", r.states.map((state,i) => (i+start) + " " + state).join(", ")));
      view.append(states);
    }
    if (previous != null) {
      const same = Array.from(view.querySelectorAll("button")).find(b => !b.disabled && b.textContent === previous);
      (same || jump).focus({preventScroll:true});
    }
  });
}

function loadReports() {
  const previous = previewPath || report?.path;
  previewPath = null;
  clearReader();
  $("files").replaceChildren();
  ui.write($("reportStatus"), msg("正在读取报告目录…"));
  request("reports", ({reports, total}) => {
    ui.write($("reportStatus"), total ? msg("最近 {0} 份，共 {1} 份", reports.length, total) : msg("reports/ 下没有 HTML 报告。"));
    for (const entry of reports) {
      const button = action(entry.path, () => preview(entry.path, button));
      const when = ui.time(new Date(entry.mtime * 1000));
      button.append(element("small", ui.join([when, size(entry.bytes)])));
      $("files").append(button);
    }
    const index = reports.findIndex(r => r.path === previous);
    if (previous && index === -1) preview(previous);
    else $("files").children[Math.max(0, index)]?.click();
  });
}
// Rebuild only static report structure. In particular, never serialize the
// original head, active elements, comments, inline CSS or event handlers.
function previewBody(data) {
  const doc = new DOMParser().parseFromString(data.html, "text/html");
  const body = document.createElement("body");
  const html = new Set(("article header section main footer nav aside div p span h1 h2 h3 h4 h5 h6 " +
    "a area map br hr em strong i b small sup sub pre code blockquote ul ol li dl dt dd " +
    "details summary figure figcaption table caption thead tbody tfoot tr td th").split(" "));
  const shapes = new Set("svg g a path line polyline polygon rect circle ellipse title text tspan".split(" "));
  const attrs = new Set(("id class title lang role aria-label open colspan rowspan scope " +
    "viewBox width height d points cx cy r rx ry x y x1 x2 y1 y2 stroke-width font-size text-anchor").split(" "));
  function copy(parent, source) {
    for (const child of source.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        parent.append(child.data);
        continue;
      }
      if (child.nodeType !== Node.ELEMENT_NODE) continue;
      const tag = child.localName, shape = child.namespaceURI === ns;
      if (tag === "form") {
        // Named controls can shadow a form's childNodes property.
        if (child.childNodes instanceof NodeList) copy(parent, child);
        continue;
      }
      if (!(shape ? shapes : html).has(tag)) continue;
      const node = shape ? document.createElementNS(ns, tag) : document.createElement(tag);
      for (const {name, value} of child.attributes) {
        const anchor = (tag === "a" || tag === "area") && name === "href" && value.startsWith("#");
        const paint = shape && (name === "fill" || name === "stroke") && /^(none|#[0-9a-f]{3,8})$/i.test(value);
        if (attrs.has(name) || anchor || paint || (shape && name === "stroke-linecap" && value === "round"))
          node.setAttribute(name, value);
      }
      parent.append(node);
      copy(node, child);
    }
  }
  const source = doc.querySelector("body");
  if (source) copy(body, source);
  return new XMLSerializer().serializeToString(body);
}
function preview(path, active) {
  clearReader();
  for (const file of $("files").children) file.removeAttribute("aria-current");
  active?.setAttribute("aria-current", "true");
  request("report?" + new URLSearchParams({path}), data => {
    report = data;
    $("fileName").textContent = data.path;
    // Only the sandboxed document receives HTML. Constrain its resources even
    // further than the parent, including for reports without their own CSP.
    const policy = '<!doctype html><html class="report-preview"><head>' +
      '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src ' +
      location.origin + '/assets/style.css; img-src data:; base-uri \'none\'; form-action \'none\'">';
    $("frame").srcdoc = policy + '<link rel="stylesheet" href="/assets/style.css"></head>' + previewBody(data) + '</html>';
    $("reader").hidden = false;
  });
}
$("open").onclick = () => {
  try {
    // A same-origin copy of the trusted shell inherits tab storage. Never
    // navigate a top-level window to report markup or put secrets in its URL.
    sessionStorage.setItem("preview", report.path);
    const tab = window.open("/#preview", "_blank");
    sessionStorage.removeItem("preview");
    if (!tab) message("problem", msg("请允许本地工作台打开新标签页。"));
  } catch { message("problem", msg("浏览器禁止会话存储，请在本页预览。")); }
};
$("download").onclick = () => {
  const link = element("a");
  link.href = URL.createObjectURL(new Blob([report.html], {type:"text/html;charset=utf-8"}));
  link.download = report.path.split("/").at(-1);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
};

// Diagnostic data is text and finite numbers, never report markup.
let currentDiagnostic;
const finiteLabel = value => precise(value, 4);
const decimalPct = value => percent(value, 3);
const textLabel = value => typeof value === "string" ? value : "—";
const sampleCount = value => Number.isSafeInteger(value) && value >= 0 ? count(value) : "—";
const atomLabel = value => Number.isSafeInteger(value) ? count(value) :
  (typeof value === "string" && /^-?\d+$/.test(value) ? value : "—");
function compactRows(data, n) {
  return Array.isArray(data) ? data.slice(0, n).filter(v => v && typeof v === "object") : [];
}
function diagnosticTable(parent, caption, headings, rows) {
  const wrap = element("div", null, "scroll");
  const table = element("table");
  ui.attr(table, "aria-label", caption);
  const head = table.createTHead().insertRow();
  headings.forEach(h => head.append(element("th", h)));
  const body = table.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const text of values) ui.write(row.insertCell(), text);
  }
  wrap.append(table);
  parent.append(wrap);
  return body;
}

// Fixed viewBox per row keeps the text aligned with its value even at narrow widths.
function signedChart(parent, name, series, format, secondary) {
  const figure = element("figure", null, "signedChart");
  const caption = element("figcaption", name);
  if (secondary) {
    const key = element("span", null, "chartKey");
    key.append(element("span", secondary[0]), element("span", secondary[1]));
    caption.append(key);
  }
  figure.append(caption);
  if (!series.length) figure.append(element("p", msg("暂无有效观测。")));
  let scale = 0;
  for (const [, ...values] of series) {
    for (const v of values) if (Number.isFinite(v)) scale = Math.max(scale, Math.abs(v));
  }
  for (const [label, ...values] of series) {
    const line = element("div", null, "signedRow");
    const tag = element("span", label);
    ui.attr(tag, "title", label);
    const chart = svg(line, "svg", {viewBox:"0 0 300 20", preserveAspectRatio:"none", "aria-hidden":"true"});
    svg(chart, "line", {x1:150, x2:150, y1:0, y2:20, stroke:"#90a9b4"});
    svg(chart, "title", {}, ui.join([label, values.map(format).join(" / ")], "  "));
    values.forEach((v, i) => {
      if (!Number.isFinite(v)) return;
      const width = scale > 0 ? Math.abs(v) / scale * 148 : 0;
      const x = v < 0 ? 150 - width : 150;
      const y = secondary ? 2 + 9 * i : 4;
      const height = secondary ? 7 : 12;
      if (![x, y, width, height].every(Number.isFinite)) return;
      const fill = secondary ? (i ? "#389d8c" : "#176686") : (v < 0 ? "#b55732" : "#007967");
      svg(chart, "rect", {x, y, width, height, fill, rx:1});
    });
    line.prepend(tag);
    line.append(element("b", values.map(format).join(" / ")));
    if (secondary) line.classList.add("pair");
    figure.append(line);
  }
  parent.append(figure);
}

function riskHistory(parent, daily, total) {
  if (!Array.isArray(daily.date) || !daily.date.length) return;
  const last = daily.date.length - 1, rows = [];
  const date = element("strong"), selected = element("b"), box = element("section", null, "riskHistory");
  const control = element("input");
  control.type = "range";
  ui.attr(control, "aria-label", msg("选择持仓交易日"));
  control.min = 0;
  control.max = last;
  const x = i => last ? 600 * i / last : 300;
  const show = i => {
    selected.textContent = date.textContent = textLabel(daily.date[i]);
    control.value = i;
    control.setAttribute("aria-valuetext", date.textContent);
    for (const [values, caption, format, cursor] of rows) {
      caption.textContent = format(values[i]);
      cursor.setAttribute("transform", "translate(" + x(i) + ",0)");
    }
  };
  for (const [key, name] of [["delta",msg("净 Delta · 等价股数之和")],["gamma",msg("净 Gamma · 股/美元")],
       ["vega",msg("净 Vega · 美元/1.0 IV")],["theta",msg("净 Theta · 美元/年")],["margin_utilization",msg("期权保证金 / 净值")]]) {
    const v = daily[key];
    if (!Array.isArray(v) || v.length !== last + 1) continue;
    const format = key === "margin_utilization" ? decimalPct : finiteLabel;
    let lo = Infinity, hi = -Infinity;
    for (const n of v) if (Number.isFinite(n)) { lo = Math.min(lo,n); hi = Math.max(hi,n); }
    const row = element("div"), caption = element("b"), tag = element("span",name);
    tag.append(element("small",msg("{0} 至 {1}", format(lo), format(hi))));
    row.append(tag);
    const chart = svg(row,"svg",{viewBox:"0 0 600 62",preserveAspectRatio:"none",role:"img","aria-label":name});
    const y = n => hi===lo ? 31 : 55 - 48 * ((n-lo)/(hi-lo));
    if (lo<=0 && hi>=0) line(chart,0,y(0),600,y(0),"#abc5ce","3 3");
    let path = "", op = "M";
    v.forEach((n,i) => {
      if (!Number.isFinite(n) || !Number.isFinite(y(n))) { op = "M"; return; }
      path += op+number(x(i))+" "+number(y(n));
      if (total || (!Number.isFinite(v[i+1]) && op==="M")) path += "h0.1";
      op = total ? "M" : "L";
    });
    svg(chart,"path",{d:path,fill:"none",stroke:"#007967","stroke-width":2,"stroke-linecap":"round",
      "vector-effect":"non-scaling-stroke"});
    const cursor = svg(chart,"g",{});
    line(cursor,0,0,0,62,"#176686");
    chart.addEventListener("pointermove",event => {
      const rect = chart.getBoundingClientRect();
      if (rect.width) show(Math.min(last,Math.max(0,Math.round(last*(event.clientX-rect.left)/rect.width))));
    });
    rows.push([v,caption,format,cursor]);
    row.append(caption);
    box.append(row);
  }
  control.addEventListener("input",() => show(Number(control.value)));
  const head = element("h3",total ? msg("组合风险采样") : msg("逐日组合风险"));
  head.append(date);
  parent.append(head);
  if (total) parent.append(element("p", msg("诊断文件按区间保留极值和缺口，展示 {0} / {1} 个交易日。横轴按采样顺序排列，间隔天数可能不同。",
    last + 1, sampleCount(total))));
  const track = element("div");
  track.append(element("span",msg("持仓交易日")), control, selected);
  box.append(track);
  parent.append(box);
  show(last);
}

function stressTable(parent, g) {
  if (!Array.isArray(g.spot_pct) || !Array.isArray(g.iv_points) || !Array.isArray(g.pnl_usd)) return;
  const spots = g.spot_pct.slice(0,11), vols = g.iv_points.slice(0,11);
  const sign = n => Number.isFinite(n) ? (n>0 ? "+" : "") + n : "—";
  const rows = spots.map((s,i) => [sign(s)+"%", ...vols.map((_,j) => {
    const n = g.pnl_usd[i]?.[j];
    return Number.isFinite(n) ? number(n,2) : "—";
  })]);
  parent.append(element("h3",msg("Spot × IV　组合压力测试")),
    element("p", msg("固定估值日 {0} · 股票与期权合计损益（美元）。行是标的价格变化，列是隐含波动率变化点数。缺值表示无法完整定价。", textLabel(g.date))));
  const body = diagnosticTable(parent,msg("二维压力矩阵"),[msg("标的 / IV"),...vols.map(v => sign(v)+" pt")],rows);
  let peak = 0;
  spots.forEach((_,i) => vols.forEach((_,j) => {
    const n = g.pnl_usd[i]?.[j];
    if (Number.isFinite(n)) peak = Math.max(peak,Math.abs(n));
  }));
  spots.forEach((_,i) => vols.forEach((_,j) => {
    const n = g.pnl_usd[i]?.[j];
    if (Number.isFinite(n) && n) body.rows[i].cells[j+1].className =
      (n>0 ? "stressGain" : "stressLoss") + (Math.abs(n)>peak*.55 ? " strong" : "");
  }));
}

function diagnosticAttribution(parent, data) {
  const risk = data.option_risk;
  if (risk) {
    parent.append(element("h3", msg("期权持仓归因")),
      element("p", msg("期权净损益 {0} atoms　连续估值可解释区间 {1} / {2}　无法估计风险的持仓 {3}",
        atomLabel(risk.actual_atoms), sampleCount(risk.priced_intervals), sampleCount(risk.intervals), sampleCount(risk.unpriced_marks))));
    const keys = ["delta","gamma","vega","theta","rho"];
    if (risk.parts_usd) signedChart(parent, msg("持有损益分解（美元，已计入账本）"),
      [...keys, "residual"].map(k => [k === "residual" ? msg("模型残差") : k, risk.parts_usd[k]]), finiteLabel);
    if (risk.latest) diagnosticTable(parent, msg("期末期权敏感度"), keys, [keys.map(k => finiteLabel(risk.latest[k]))]);
    if (data.portfolio_risk_daily) riskHistory(parent,data.portfolio_risk_daily,data.portfolio_risk_days);
    if (risk.stress) stressTable(parent,risk.stress);
    const scenarios = compactRows(risk.scenarios,16);
    if (scenarios.length) {
      parent.append(element("h3",msg("期末期权单项压力测试")));
      diagnosticTable(parent,msg("期权冲击"),[msg("标的变化"),msg("IV 变化"),msg("利率变化"),msg("天数"),msg("已定价 / 持仓"),msg("损益（美元）")],
        scenarios.map(s => ["spot","volatility","rate","days"].map(k => finiteLabel(s.shock?.[k] ?? 0))
          .concat(sampleCount(s.priced)+" / "+sampleCount(s.total),finiteLabel(s.pnl_usd))));
    }
  }
  const b = data.breakdown;
  if (b) {
    const r = b.recovery || {};
    const regimes = new Map([["up",msg("上涨")], ["down",msg("下跌")], ["flat",msg("持平")], ["unknown",msg("无法分类")]]);
    parent.append(element("p", msg("最长已修复回撤 {0} 个交易日 / {1} 个自然日　期末仍在回撤 {2} 个交易日 / {3} 个自然日",
      sampleCount(r.longest_recovery_sessions), sampleCount(r.longest_recovery_days),
      sampleCount(r.open_drawdown_sessions), sampleCount(r.open_drawdown_days))));
    for (const [title, rows, name] of [
      [msg("成本压力"), b.cost_stress, v => sampleCount(v.multiple) + "×" + (v.unavailable ? " · " + textLabel(v.unavailable) : "")],
      [msg("逐年表现"), b.by_year, v => Number.isSafeInteger(v.year) ? String(v.year) : "—"],
      [msg("市场状态 · 此前 20 个交易日"), b.by_regime, v => regimes.get(v.regime) || "—"]]) {
      parent.append(element("h3", title));
      diagnosticTable(parent, title, [msg("分组"), msg("交易日"), msg("净收益"), msg("夏普"), msg("最大回撤"), msg("年化换手 (倍)")],
        compactRows(rows, 128).map(v => [name(v), sampleCount(v.n_obs), decimalPct(v.net_return), finiteLabel(v.sharpe),
          decimalPct(v.max_drawdown), finiteLabel(v.turnover)]));
      if (rows?.length > 128) parent.append(element("p", msg("仅显示前 128 行。")));
    }
  }
  const groups = data.brinson?.linked_by_group;
  const all = groups && typeof groups === "object" ? Object.entries(groups) : [];
  const values = all.filter(([,v]) => Number.isFinite(v)).sort((a,b) => Math.abs(b[1]) - Math.abs(a[1]));
  const grid = element("div", null, "diagnosticGrid");
  const left = element("div"), right = element("div");
  const title = values.length > 20 ? msg("Brinson 贡献 · 按绝对值前 20 组") : msg("Brinson 分组贡献");
  signedChart(left, title, values.slice(0, 20), decimalPct);
  if (groups) {
    left.append(element("p", msg("主动收益 {0}　交易时机 {1}　成本 {2}", decimalPct(data.brinson.active_return),
      decimalPct(data.brinson.linked_trading_timing), decimalPct(data.brinson.linked_costs_drag))));
  }
  for (const [key, name] of [["top_winners",msg("盈利前 10")], ["top_losers",msg("亏损前 10")]]) {
    const rows = compactRows(data[key], 10);
    right.append(element("h3", name));
    if (rows.length) {
      diagnosticTable(right, name, [msg("证券"),msg("分组"),msg("净盈亏 (atoms)")],
        rows.map(s => [textLabel(s.symbol), textLabel(s.sector), atomLabel(s.net_pnl_atoms)]));
    } else right.append(element("p", msg("无对应证券。")));
  }
  const c = data.concentration;
  if (c) left.append(element("p", msg("盈利集中度 HHI {0}　等效盈利股数 {1}",
    finiteLabel(c.gross_winner_hhi), finiteLabel(c.gross_winner_n_eff))));
  grid.append(left, right);
  parent.append(grid);
}

function diagnosticFactor(parent, data, kind) {
  if (data.factor) parent.append(element("code", textLabel(data.factor)));
  if (kind === "factor_analysis" || kind === "option_study") {
    const options = kind === "option_study";
    const groups = Array.isArray(data.group_returns) ? data.group_returns.slice(0, options ? 20 : 10) : [];
    if (options) {
      parent.append(element("h3", msg("{0} · 按标的等权", textLabel(data.score))),
        element("p", msg("有效观测 {0} / {1}　覆盖率 {2}　单张单边费用 {3} atoms　单张行权费 {4} atoms",
          sampleCount(data.valid), sampleCount(data.observations), decimalPct(data.coverage),
          atomLabel(data.fee_atoms), atomLabel(data.exercise_fee_atoms))));
      diagnosticTable(parent, msg("合约样本"), [msg("合约数"),msg("标的数"),msg("有效标的日"),msg("有效交易日"),msg("持有期"),msg("权利金净收益"),"IC","Rank IC"],
        [[data.contracts,data.underlyings,data.underlying_sessions,data.sessions,data.horizon].map(sampleCount)
          .concat(decimalPct(data.mean_return),finiteLabel(data.ic),finiteLabel(data.rank_ic))]);
    }
    signedChart(parent, msg("分层平均收益"), groups.map((value, i) => [options ?
      msg("第 {0} 组 · {1} 日", i + 1, sampleCount(data.group_sessions?.[i])) : msg("第 {0} 组", i + 1), value]), decimalPct);
    if (options) {
      const reasons = Object.entries(data.outcomes || {}).slice(0, 20).map(([k,v]) => [k, sampleCount(v)]);
      diagnosticTable(parent, msg("标签结果与剔除原因"), [msg("标签结果与剔除原因"),msg("观测数")], reasons);
      return;
    }
    diagnosticTable(parent, msg("因子截面统计"), [msg("持有期"),msg("样本日"),"IC","Rank IC","ICIR","Rank ICIR",msg("多空差")],
      [[sampleCount(data.horizon), sampleCount(data.sessions), finiteLabel(data.ic), finiteLabel(data.rank_ic),
        finiteLabel(data.icir), finiteLabel(data.rank_icir), decimalPct(data.long_short_spread)]]);
    return;
  }
  const grid = element("div", null, "diagnosticGrid");
  for (const [name, periods, step, first, second, labels] of [
    [msg("IC 衰减"), data.ic_decay, "horizon", "ic", "rank_ic", ["IC","Rank IC"]],
    [msg("因子自相关"), data.autocorrelation, "lag", "pearson", "spearman", ["Pearson","Spearman"]]]) {
    const entries = compactRows(periods, 16);
    const pane = element("div");
    signedChart(pane, name, entries.map(r => [msg("{0} 日", sampleCount(r[step])), r[first], r[second]]), finiteLabel, labels);
    const residual = entries.some(r => "residual_ic" in r);
    diagnosticTable(pane, name, [step === "lag" ? msg("滞后") : msg("持有期"), msg("样本日"), ...labels, ...(residual ? [msg("残差 IC")] : [])],
      entries.map(r => [sampleCount(r[step]), sampleCount(r.sessions), finiteLabel(r[first]), finiteLabel(r[second]),
        ...(residual ? [finiteLabel(r.residual_ic)] : [])]));
    grid.append(pane);
  }
  parent.append(grid);
}

function openDiagnostic(path, button) {
  currentDiagnostic = path;
  for (const btn of $("diagnosticFiles").children) btn.removeAttribute("aria-current");
  button.setAttribute("aria-current", "true");
  const view = $("diagnosticView");
  view.replaceChildren();
  request("diagnostic?" + new URLSearchParams({path}), data => {
    const titles = {attribution:msg("归因分析"), factor_analysis:msg("因子分层"), factor_diagnostics:msg("因子诊断"), option_study:msg("期权合约研究")};
    const header = element("div", null, "row space");
    header.append(element("h2", titles[data.kind]), tier(data.audit_tier));
    const meta = element("p", msg("{0}　版本 {1}", path, data.engine_version));
    if (data.dataset_sha256) {
      const hash = element("span", msg("　数据集 {0}", short(data.dataset_sha256)));
      hash.title = data.dataset_sha256;
      meta.append(hash);
    }
    view.append(header, meta);
    if (data.warnings.length) view.append(warningText(data.warnings));
    if (data.kind === "attribution") diagnosticAttribution(view, data.payload);
    else if (data.kind === "option_study") diagnosticFactor(view, data.payload, data.kind);
    else factorStudy(view, data.payload, data.kind, path);
  });
}

function loadDiagnostics() {
  requests.get("diagnostic")?.abort();
  const files = $("diagnosticFiles"), view = $("diagnosticView");
  files.replaceChildren();
  view.replaceChildren();
  ui.write($("diagnosticStatus"), msg("正在读取诊断目录…"));
  request("diagnostics", ({diagnostics, total}) => {
    ui.write($("diagnosticStatus"), total ? msg("最近 {0} 份，共 {1} 份", diagnostics.length, total) : msg("尚无诊断文件"));
    if (!total) {
      view.append(element("h3", msg("在这里比较分组贡献和因子表现")),
        element("p", msg("使用 tanvil.save_diagnostic 保存分析结果，或在 MCP 工具中设置 export_diagnostic，然后刷新工作台。")));
      return;
    }
    for (const entry of diagnostics) {
      const btn = action(entry.path, () => openDiagnostic(entry.path, btn));
      const when = ui.time(new Date(entry.mtime * 1000));
      btn.append(element("small", ui.join([when, size(entry.bytes)])));
      files.append(btn);
    }
    const selected = diagnostics.findIndex(entry => entry.path === currentDiagnostic);
    files.children[Math.max(0, selected)]?.click();
  });
}

const memoryLabels = {
  proposed:msg("待验证"), testing:msg("验证中"), supported:msg("裁定支持"), refuted:msg("裁定反驳"), inconclusive:msg("裁定未定"),
  archived:msg("已归档"), stale:msg("已过期"), active:msg("有效"), superseded:msg("已替代"), consumed:msg("额度已用完"),
  unlocked:msg("已解锁"), created:msg("建锁"), peek:msg("审验"), supporting:msg("支持"), refuting:msg("反驳"),
  observation:msg("观察"), pitfall:msg("风险"), decision:msg("决策"), low:msg("低"), medium:msg("中"), high:msg("高"),
  supports:msg("支持"), refutes:msg("反驳"), context:msg("背景")
};
const reviewReasons = {
  support_added:msg("新增支持"), refutation_added:msg("新增反证"), decision_added:msg("新增决策"),
  support_withdrawn:msg("支持已撤回"), refutation_withdrawn:msg("反证已撤回"), decision_withdrawn:msg("决策已撤回"),
  missing_support:msg("缺少有效支持"), missing_refutation:msg("缺少有效反证"), evidence_changed:msg("证据已变化"),
  title_changed:msg("标题已修改"), statement_changed:msg("条件已修改"), dataset_changed:msg("市场已变更")
};
const whyReview = r => ui.join(r.reasons.map(k => reviewReasons[k] || k));
function changedFinding(row) {
  const entry = element("article");
  const f = row.current || row.before;
  const change = !row.changed ? msg("未变化") : !row.current ? msg("不再关联") : !row.before ? msg("新增") :
    row.before.status === "active" && row.current.status === "stale" ? msg("已撤回") : msg("已变更");
  const direction = f.kind === "decision" ? msg("决策") : memoryLabels[f.relation];
  entry.append(element("strong", ui.join([change, direction, memoryLabels[f.status]])),
    element("p", row.summary), element("code", row.finding_id));
  if (row.before?.stale_reason && row.before.stale_reason !== row.current?.stale_reason)
    entry.append(element("p", msg("原原因　{0}", row.before.stale_reason), "reason"));
  if (row.current?.stale_reason) entry.append(element("p", msg("当前原因　{0}", row.current.stale_reason), "reason"));
  for (const [label, side] of [[msg("裁定时"),row.before],[msg("当前"),row.current]]) {
    if (!side || !row.changed && side === row.current) continue;
    const refs = element("details");
    refs.append(element("summary", ui.join([label, memoryLabels[side.status], msg("{0} 个引用", side.evidence.length)])));
    for (const e of side.evidence) {
      refs.append(element("code", e.scope + " · " + e.hash));
      if (e.trial_key && e.trial_key !== e.hash) refs.append(element("code", msg("试验 {0}", e.trial_key)));
      refs.append(element("code", msg("市场 {0}", e.dataset_sha256)));
    }
    entry.append(refs);
  }
  return entry;
}
function loadReviews(id = "", start = 0, viewId = "", focus = true, section = "changes") {
  const desk = $("reviewDesk"), rows = $("reviewRows"), title = $("reviewTitle"), note = $("reviewStatus");
  const pager = $("reviewPager");
  desk.hidden = false;
  rows.replaceChildren();
  pager.hidden = true;
  desk.classList.remove("pending");
  ui.write(title, id ? msg("裁定依据") : msg("待复核的裁定"));
  ui.write(note, msg("正在核对关联证据…"));
  ui.write($("reviewList"), id ? msg("返回待复核列表") : msg("重读列表"));
  const params = new URLSearchParams({limit:4, offset:start});
  if (id) {
    params.set("hypothesis_id", id);
    params.set("section", section);
  }
  if (viewId) params.set("view_id", viewId);
  request("reviews?" + params, data => {
    if (focus) title.focus();
    pageButtons(pager, data, 4, offset => loadReviews(id, offset, data.view_id, true, section));
    if (!id) {
      desk.classList.toggle("pending", !!data.total);
      ui.write(title, msg("待复核的裁定 · {0}", count(data.total)));
      ui.write(note, msg("只核对已关联证据。未重新计算试验池，也未更改原裁定。"));
      for (const item of data.reviews) {
        const entry = element("article", null, "claim");
        const left = element("div");
        left.append(element("strong", item.title), element("p", whyReview(item.review), "reason"),
          element("small", ui.join([memoryLabels[item.status], item.hypothesis_id])));
        entry.append(left, action(msg("查看依据"), () => loadReviews(item.hypothesis_id)));
        rows.append(entry);
      }
      return;
    }
    const r = data.review;
    desk.classList.toggle("pending", !!r?.needs_review);
    title.textContent = data.title;
    ui.write(note, ui.join([memoryLabels[data.status], id, r?.needs_review ? msg("待复核") : msg("当前无复核请求")]));
    rows.append(element("p", data.statement));
    if (!r) return;
    const when = ui.time(new Date(r.reviewed_at), "short");
    rows.append(element("small", ui.join([msg("上次{0}", memoryLabels[r.status]), when,
      r.current ? "" : msg("已退出裁定状态")].filter(Boolean))));
    if (r.reasons.length) rows.append(element("p", whyReview(r), "reason"));
    const counts = r.active;
    rows.append(element("small", msg("有效关联　支持 {0}　反驳 {1}　决策 {2}　·　变化 {3} 条",
      counts.supports, counts.refutes, counts.decisions, count(r.changed_total))));
    for (const [key, label] of [["title",msg("原标题")],["statement",msg("原条件")],["dataset_sha256",msg("原市场")]]) {
      if (Object.hasOwn(data.previous,key)) rows.append(element("p", ui.join([label, data.previous[key] ?? msg("不限")])));
    }
    if (data.dataset_sha256) rows.append(element("p", msg("当前市场　{0}", data.dataset_sha256)));
    const basis = section === "basis";
    const switcher = element("div", null, "row space");
    switcher.append(element("strong", ui.join([basis ? msg("上次裁定依据") : msg("关联证据变化"), count(data.total)])),
      action(basis ? msg("查看变化") : msg("查看上次依据"), () => loadReviews(id, 0, "", true, basis ? "changes" : "basis")));
    rows.append(switcher);
    for (const change of data[section]) rows.append(changedFinding(change));
  });
}
$("reviewList").onclick = () => loadReviews();
function memoryEntry(item) {
  const entry = element("article");
  const head = element("div", null, "row");
  if (item.status) {
    const badge = element("span", ui.join([memoryLabels[item.status] || "", item.status]),
      item.status === "stale" ? "tag stale" : "tag state");
    head.append(badge);
  }
  const when = item.updated_at || item.timestamp;
  const time = element("time", ui.time(new Date(when)));
  time.dateTime = when;
  head.append(time);
  entry.append(head);
  if (item.stale_reason) entry.append(element("p", item.stale_reason, "staleReason"));
  return entry;
}
function memoryGroup(title, list, total, render) {
  const group = element("section");
  const heading = element("h3", title);
  const shown = total > list.length ? msg("最近 {0} / {1}", list.length, count(total)) : count(total);
  heading.append(element("span", shown));
  group.append(heading);
  const entries = element("div", null, "memoryEntries");
  if (!list.length) entries.append(element("p", msg("暂无记录")));
  for (const row of list) entries.append(render(row));
  group.append(entries);
  return group;
}
function loadMemory() {
  const view = $("memoryView");
  requests.get("reviews")?.abort();
  $("reviewDesk").hidden = true;
  view.replaceChildren();
  ui.write($("memoryStatus"), msg("正在读取研究记忆…"));
  request("memory", data => {
    ui.write($("memoryStatus"), data.present ? msg("按最近更新排列 · 每类最多 128 条") : msg("尚无研究记忆"));
    if (!data.present) {
      view.append(element("p", msg("在 Python 中使用 ResearchMemory 记录假设与证据，或先预留样本外窗口，再刷新此页。")));
      return;
    }
    loadReviews("", 0, "", false);
    const group = (label, key, render) => memoryGroup(label, data[key], data.totals[key], render);
    view.append(group(msg("研究假设"), "hypotheses", item => {
      const entry = memoryEntry(item);
      if (item.review) {
        const pending = item.review.needs_review;
        entry.firstElementChild.append(action(pending ? msg("待复核") : msg("上次裁定"), () => loadReviews(item.hypothesis_id),
          pending ? "pending" : ""));
        if (pending) entry.append(element("p", whyReview(item.review), "staleReason"));
      }
      entry.append(element("strong", item.title), element("p", item.statement));
      if (item.rationale) entry.append(element("p", item.rationale, "muted"));
      const meta = [item.hypothesis_id, ...item.tags.map(t => "#" + t)];
      if (item.dataset_sha256) meta.push(short(item.dataset_sha256));
      entry.append(element("code", meta.join(" · ")));
      return entry;
    }), group(msg("结论与证据"), "findings", item => {
      const entry = memoryEntry(item);
      entry.append(element("p", item.summary));
      const meta = [memoryLabels[item.kind], msg("置信度 {0}", memoryLabels[item.confidence]), item.hypothesis_id, item.finding_id];
      entry.append(element("small", ui.join(meta.filter(Boolean))));
      for (const link of item.evidence) {
        const line = element("div", null, "row evidence");
        const hash = element("code", link.evidence_hash.slice(0, 12));
        hash.title = link.evidence_hash;
        line.append(hash, tier(link.audit_tier), element("small", ui.join([memoryLabels[link.relation], link.scope,
          link.engine_version])));
        entry.append(line);
      }
      return entry;
    }), group(msg("样本外锁"), "holdouts", item => {
      const entry = memoryEntry(item);
      const label = item.label || short(item.dataset_sha256);
      entry.append(element("strong", label + " · [" + item.start_day + ", " + item.end_day + ")"),
        element("p", msg("已审验 {0}/{1} 次 · {2}", item.peeks_used, item.max_peeks, item.price_mode)),
        element("code", item.holdout_id));
      if (item.reason) entry.append(element("p", item.reason, "muted"));
      return entry;
    }), group(msg("审计记录"), "holdout_audit_log", item => {
      const entry = memoryEntry(item);
      const label = ui.join([memoryLabels[item.event], item.peek_index ? " #" + item.peek_index : ""], "");
      entry.append(element("strong", label), element("code", item.holdout_id));
      if (item.reason) entry.append(element("p", item.reason));
      for (const trial of item.summary || []) {
        const line = element("div", null, "row evidence");
        line.append(element("code", trial.spec_hash.slice(0, 12)), tier(trial.audit_tier));
        entry.append(line);
      }
      return entry;
    }));
  });
}

if (token) refresh();
else lock("");
