"use strict";

// Share the comparison view across checked workspace records and bounded JSON
// exports. Only a checked record can yield a candidate handoff.
let screenOffset = 0, currentScreen, selectedSource;
const studyNames = {factor_diagnostics:"因子诊断", factor_analysis:"因子分层", option_study:"期权合约研究"};
const studyViews = new Map();

function selectionSources(parent, decision) {
  const block = element("div", null, "origin");
  function link(s) {
    const button = action("查看 " + s.screen_id, () => {
      const {train_days, test_days, step_days, purge_days, expanding, metric, min_active_bars} = decision;
      showPage("factors", {...s, target:decision.dataset_sha256, selection:decision.selection_id,
        train_days, test_days, policy:{step_days, purge_days, expanding, metric, min_active_bars}});
      $("study").scrollIntoView({block:"center"});
    }, "link");
    const row = element("div", null, "row");
    row.append(button, element("span", "前 " + count(s.screen_end_day) + " 日 · " + count(s.eval_count) + " 次"),
      element("code", s.slots.map(i => "#" + i).join("、")));
    return row;
  }
  block.append(element("b", "最近一次筛选来源 · 按提交顺序"), link(decision.latest_handoff));
  if (decision.handoff_count > 1) {
    const more = element("details"), list = element("div"), pager = element("div", null, "row");
    const limit = 5;
    function load(offset = 0, viewId) {
      const params = new URLSearchParams({selection_id:decision.selection_id, section:"screens", limit, offset});
      if (viewId) params.set("view_id", viewId);
      request("selections?" + params, page => {
        list.replaceChildren(...page.screens.map(link));
        pageButtons(pager, page, limit, pos => load(pos, page.view_id));
      });
    }
    more.append(element("summary", "查看全部 " + count(decision.handoff_count) + " 个来源与候选组合"), list, pager);
    more.ontoggle = () => { if (more.open) load(); };
    block.append(more);
  }
  parent.append(block);
}

function loadScreens(start = screenOffset, source = null) {
  // A new record can push the active one past a page boundary during
  // refresh. Only an explicit page change should drop that selection.
  if (start !== screenOffset) currentScreen = null;
  if (start !== screenOffset || source) selectedSource = source;
  source = selectedSource;
  const select = $("study"), view = $("studyView"), limit = 20;
  requests.get("screen")?.abort();
  select.replaceChildren();
  select.disabled = true;
  $("studyPager").hidden = true;
  $("studyCount").textContent = "";
  view.textContent = "正在读取筛选记录…";
  request("screens?" + new URLSearchParams({offset:start, limit}), data => {
    if (!data.screens.length && start) return loadScreens(0, source);
    screenOffset = start;
    $("studyCount").textContent = count(data.total) + " 条";
    if (!data.total) {
      const empty = element("div", null, "empty");
      empty.append(element("h2", "还没有筛选记录"),
        element("p", "在工作区的 Session 或 MCP 中运行 factor_diagnostics 或 factor_analysis，再刷新此页。"),
        action("查看已导出的诊断文件", () => showPage("diagnostics")));
      view.replaceChildren(empty);
      return;
    }
    if (source) currentScreen = source.screen_id;
    if (currentScreen && !data.screens.some(s => s.screen_id === currentScreen)) {
      const label = source ? "选优来源" : "当前记录";
      select.add(new Option(label + " · " + currentScreen, currentScreen, false, true));
    }
    for (const r of data.screens) {
      const when = new Date(r.created_at).toLocaleString("zh-CN", {hour12:false});
      const label = [studyNames[r.kind], when, short(r.dataset_sha256),
        r.status === "ok" ? count(r.end_day - r.start_day) + " 日" : "已拒绝", r.screen_id].join("  ·  ");
      select.add(new Option(label, r.screen_id, false, currentScreen === r.screen_id));
    }
    select.disabled = false;
    select.onchange = () => {
      currentScreen = select.value;
      selectedSource = currentScreen === source?.screen_id ? source : null;
      select.title = select.selectedOptions[0].text;
      view.textContent = "正在读取筛选结果…";
      request("screen?" + new URLSearchParams({screen_id:currentScreen}), r => {
        if (source?.screen_id === r.screen_id && (r.result_sha256 !== source.result_sha256 ||
            r.dataset_sha256 !== source.screen_dataset_sha256 || r.end_day !== source.screen_end_day)) {
          throw new Error("选优来源与筛选记录不一致，请刷新后检查工作区。");
        }
        showScreen(r);
        if (source?.screen_id === r.screen_id) {
          const hint = element("div", null, "row origin");
          hint.append(element("span", "选优时的候选顺序 " + source.slots.map(i => "#" + i).join("、")),
            action("返回选优复盘", () => {
              showPage("decisions");
              $("decisions").scrollIntoView({block:"start"});
            }, "link"));
          view.prepend(hint);
          select.focus({preventScroll:true});
        }
      });
    };
    pageButtons($("studyPager"), data, limit, loadScreens);
    select.onchange();
  });
}

function showScreen(r) {
  const view = $("studyView"), data = r.result;
  const head = element("div", null, "row studyHead"), meta = element("details");
  head.append(element("h2", studyNames[r.kind]), element("code", r.screen_id));
  if (r.audit_tier) head.append(tier(r.audit_tier));
  const notes = r.warnings.map(w => decisionHints.get(w) || w);
  if (r.warnings_truncated) notes.push("已截短，共 " + count(r.warnings_total) + " 条提示");
  if (r.replay_of) notes.unshift("复算 " + r.replay_of + (r.replay_matched ? " 一致" : " 未通过"));
  meta.append(element("summary", "数据与口径"), element("p", "数据集 " + r.dataset_sha256),
    element("p", "版本 " + r.engine_version + "　价格 " + r.price_mode + "　筛选区间 [" +
      r.start_day + ", " + r.end_day + ")，按交易日从 0 编号。上游特征的实际可见时间需独立核验。"));
  if (r.result_sha256) meta.append(element("p", "结果 " + r.result_sha256));
  head.append(meta);
  view.replaceChildren(head);
  if (notes.length) view.append(element("p", notes.join(" · "), "studyNotes"));
  if (!data) {
    view.append(element("p", "这次请求被拒绝，记录保留在筛选历史中，没有可比较的结果。"));
  } else if (r.kind === "option_study") {
    diagnosticFactor(view, {...data, ...data.request}, r.kind);
  } else {
    factorStudy(view, data, r.kind, r.screen_id, r.replay_matched === false ? null : r);
  }
}

function handoff(parent, record, state) {
  const row = element("div", null, "row handoff"), status = element("span");
  // A screen can feed multiple decisions or several different orders in one decision.
  const origin = selectedSource, context = origin ? origin.selection + "/" + origin.slots.join() : "";
  const saved = state.transfer?.context === context ? state.transfer : null;
  if (!saved) state.picked = [];
  let policy = saved?.policy;
  const tool = element("select"), plan = element("div", null, "row plan");
  tool.setAttribute("aria-label", "交给外部 AI 的操作");
  tool.add(new Option("同样本评估 · 登记试验", "evaluate_batch"));
  tool.add(new Option("走步预检 · 只读", "validate"));
  tool.add(new Option("读取本期全部候选 · 只读", "query_memory"));
  if (saved) tool.value = saved.tool;
  const details = element("details"), sample = element("pre"), note = element("p");
  details.open = !!saved?.open;
  details.ontoggle = () => { if (details.isConnected && state.transfer) state.transfer.open = details.open; };
  const clear = action("清除勾选", () => {
    state.picked = [];
    update();
  }, "link");
  function field(name, initial, min) {
    const label = element("label", name), input = element("input");
    if (min) Object.assign(input, {type:"number", min, max:2147483647});
    else Object.assign(input, {pattern:"[a-f0-9]{64}", placeholder:"粘贴市场 ID，见「数据集」", spellcheck:false});
    input.required = true;
    input.value = initial;
    input.oninput = update;
    label.append(input);
    plan.append(label);
    return input;
  }
  const parents = (record.ancestors || []).filter(([, shift]) => !shift);
  const suggested = origin?.target ?? (parents.length === 1 ? parents[0][0] : "");
  const id = field("目标市场", saved?.id ?? suggested);
  const train = field("首折训练日数", saved?.train ?? record.end_day, record.end_day);
  const test = field("每折测试日数", saved?.test ?? 20, 1);
  const copy = copyTool(sample, status);
  details.append(element("summary", "查看请求与限制"), note, sample);
  row.append(tool, copy, clear);
  const settings = element("div", null, "row");
  if (origin) {
    const p = origin.policy;
    settings.append(element("span", (p.expanding ? "扩展" : "滚动") + "训练窗 · 步长 " + p.step_days +
      " 日 · 隔离 " + p.purge_days + " 日 · 至少活跃 " + p.min_active_bars + " 日 · " + p.metric +
      " · 交易规则使用默认值"), action("步长与评分等改用默认值", () => { policy = null; update(); }, "link"));
    plan.append(settings);
    row.append(action("套用选优顺序与窗口", () => {
      // The same candidate can occur more than once in a saved decision.
      state.picked = [...origin.slots];
      tool.value = "validate";
      train.value = origin.train_days;
      test.value = origin.test_days;
      policy = p;
      id.value = origin.target;
      update();
    }, "link"));
  }
  row.append(status, plan, details);
  parent.append(row);
  function update() {
    const picked = state.picked;
    const preview = tool.value === "validate", compare = tool.value === "query_memory";
    const screen_id = record.screen_id;
    settings.hidden = !policy;
    state.transfer = {context, policy, tool:tool.value, id:id.value, train:train.value, test:test.value, open:details.open};
    plan.hidden = !preview;
    clear.hidden = !picked.length;
    for (const box of parent.querySelectorAll(".matrix input")) {
      box.checked = picked.includes(Number(box.value));
      box.disabled = !box.checked && picked.length >= 32;
    }
    const missing = preview && (!id.validity.valid ? "目标市场需要 64 位小写十六进制指纹" :
      id.value === record.dataset_sha256 ? "请选择从同一天开始、含测试期的更长市场" :
      !train.validity.valid ? "训练期需覆盖筛选的前 " + record.end_day + " 日，请填整数" :
      !test.validity.valid ? "每折测试日数需为正整数" : "");
    copy.disabled = !compare && (!picked.length || !!missing);
    status.textContent = compare ? "读取 " + state.h + " 日全部候选，不受勾选和排序影响" :
      !picked.length ? "先勾选候选，可按原编号交给 AI" : missing ||
      "已选 " + picked.length + " · " + picked.map(i => "#" + i).join("、") +
        (picked.length > new Set(picked).size ? "（取消勾选会移除同编号的全部位置）" : "");
    const instructions = preview ? "先用 inspect_market 核对同一起点的目标市场与可见前缀。预检只核对条件与预算。交易规则使用默认值，请另行核对日期、仓位与成本设置。" :
      compare ? "直接从工作区读回同一持有期的全部候选，无需重新计算或激活市场。" :
      "调用会登记试验。先加载本次筛选的市场。同一批数据已经用于筛选，结果仅供探索。";
    note.textContent = tool.value + " · " + instructions + " 复制本身不会发起调用或消耗留出次数。";
    const args = compare ? {kind:"screen", section:"compare", screen_id, horizon:state.h} :
      {market_id:record.dataset_sha256, screen_id, slots:picked};
    if (preview) Object.assign(args, policy, {preview:true, market_id:id.value,
      train_days:train.valueAsNumber, test_days:test.valueAsNumber});
    sample.textContent = copy.disabled ? "" : toolRequest(tool.value, args);
  }
  tool.onchange = update;
  return update;
}

function stabilityChart(parent, s) {
  if (!s || !Array.isArray(s.block_rank_ic)) return;
  const grid = element("div", null, "diagnosticGrid stability");
  const left = element("div"), right = element("div");
  const series = s.block_rank_ic.slice(0, 4).map((v, i) => ["段 " + (i+1) + " · " + sampleCount(s.block_sessions?.[i]) + " 日", v]);
  signedChart(left, "分段 Rank IC · " + sampleCount(s.horizon) + " 日持有期", series, finiteLabel);
  right.append(element("h3", "样本与稳定性"));
  const days = value => sampleCount(value) + " / " + sampleCount(s.possible_sessions) + " 日";
  const dl = element("dl", null, "account");
  for (const [k, v] of [
    ["有效 Rank IC / 可用日", days(s.rank_ic_sessions)], ["有效 IC / 可用日", days(s.ic_sessions)],
    ["不重叠持有区间上限", sampleCount(s.disjoint_rank_ic_sessions)],
    ["日均有效标的", Number.isFinite(s.mean_names) ? number(s.mean_names, 1) : "—"],
    ["Rank IC 为正", decimalPct(s.rank_ic_positive_rate)],
    ["逐段剔除后均值范围", finiteLabel(s.leave_one_out_min) + " 至 " + finiteLabel(s.leave_one_out_max)],
    ["同日高低组收益差", decimalPct(s.paired_spread) + " · " + sampleCount(s.paired_spread_sessions) + " 日"]
  ]) dl.append(element("dt", k), element("dd", v));
  right.append(dl);
  left.append(element("p", "按可标记的信号日顺序分段，包含预热期。各段标注有效 Rank IC 天数。空值不计为零。"),
    element("p", "不重叠区间可共用端点，不代表独立样本数。逐段剔除用于观察结果对不同时期的敏感性。"));
  grid.append(left, right);
  parent.append(grid);
}

function factorStudy(parent, data, kind, id, record) {
  const rows = compactRows(data.slots ?? data.results ?? [data], 32);
  const cells = rows.map(r => compactRows(r.ic_decay ?? [r], 16));
  const periods = cells[0]?.map(c => c.horizon).filter(h => Number.isInteger(h) && h > 0);
  if (!periods?.length) return parent.append(element("p", "没有可展示的持有期。"));
  const byPeriod = (i, h) => cells[i].find(c => c.horizon === h) || {};
  const stability = rows.map(r => compactRows(r.stability, 16));
  const stable = (i, h) => stability[i].find(s => s.horizon === h);
  const controls = compactRows(data.controls, 8);
  const names = rows.map((r, i) => "#" + i + "  " + textLabel(r.factor).slice(0, 100));
  const metrics = [
    ["rank_ic", "Rank IC"], ["ic", "IC"], ["rank_icir", "Rank ICIR"],
    ["rank_ic_positive_rate", "Rank IC 正值占比", decimalPct],
    ["paired_spread", "同日高低组收益差", decimalPct]
  ];
  if (controls.length) metrics.push(["residual_ic", "残差 IC"]);

  const source = record ? "screen" : "file";
  const prior = studyViews.get(source);
  const state = prior?.id === id && prior.digest === record?.result_sha256 && prior.focus < rows.length &&
    periods.includes(prior.h) ? prior : {id, digest:record?.result_sha256, focus:0, h:periods[0],
      sort:0, picked:[], metric:0, filter:""};
  studyViews.set(source, state);
  const strip = element("div", null, "row studyTools"), horizon = element("select");
  const metric = element("select"), find = element("input"), total = element("span");
  horizon.setAttribute("aria-label", "持有期");
  for (const h of periods) horizon.add(new Option("持有 " + h + " 日", h, false, h === state.h));
  for (const [key, title] of metrics) metric.add(new Option(title, key));
  metric.setAttribute("aria-label", "比较指标");
  metric.selectedIndex = Math.min(state.metric, metrics.length - 1);
  Object.assign(find, {type:"search", placeholder:"因子、指纹或 #编号", value:state.filter, maxLength:256});
  find.setAttribute("aria-label", find.placeholder);
  total.setAttribute("role", "status");
  const mode = data.return_mode === "open_to_open" ? "次日开盘到开盘" :
    data.return_mode === "close_to_close" ? "收盘到收盘" : "口径未标注";
  strip.append(metric, horizon);
  if (rows.length > 1) strip.append(find);
  strip.append(total, element("span", mode + " · " + sampleCount(data.groups) + " 组"));
  const scroller = element("div", null, "scroll matrix"), table = element("table");
  if (record) scroller.classList.add("withPick");
  table.setAttribute("aria-label", "各持有期的候选比较，选择列标题切换持有期并排序");
  const header = table.createTHead().insertRow(), body = table.createTBody();
  scroller.append(table);
  const key = element("div", null, "row matrixKey");
  key.append(element("span", "选择因子查看详情，点击持有期排序"), element("span", "负值", "negativeKey"),
    element("span", "正值", "positiveKey"), element("span", "— 无有效值"));
  parent.append(strip, scroller, key);
  const sync = record ? handoff(parent, record, state) : () => {};
  const detail = element("div", null, "studyDetail");
  parent.append(detail);
  const titles = [];
  if (record) header.append(element("th", "交给 AI", "pick"));
  header.append(element("th", "原编号 · 因子", "formula"));
  for (const h of periods) {
    const th = element("th");
    th.className = "period";
    const btn = action(h + " 日", () => {
      state.sort = h === state.h && state.sort === -1 ? 1 : -1;
      state.h = h;
      horizon.value = h;
      draw(true);
    });
    btn.title = "按 " + h + " 日指标排序";
    const icon = svg(btn, "svg", {viewBox:"0 0 16 16", "aria-hidden":"true"});
    svg(icon, "path", {d:"M4 6l4-4 4 4M4 10l4 4 4-4"});
    th.append(btn);
    titles.push(th);
    header.append(th);
  }
  const coverage = element("th");
  header.append(coverage);
  if (data.correlation) header.append(element("th"));

  function showPeer(i) {
    // Match query_memory(section="compare") across the entire screen,
    // including filtered rows. Exact ties favour the lowest original index.
    const line = element("div", null, "row peer");
    const corr = data.correlation[i], days = data.correlation_sessions?.[i];
    let peer = null;
    for (let j = 0; j < rows.length; ++j) {
      if (i === j || !Number.isFinite(corr?.[j]) || !(days?.[j] > 0)) continue;
      if (peer == null || Math.abs(corr[j]) > Math.abs(corr[peer])) peer = j;
    }
    if (peer == null) line.textContent = "没有与其他候选的有效截面相关性。";
    else {
      const pair = "#" + i + " #" + peer;
      const button = action("对照 #" + peer, () => {
        find.value = pair;
        find.oninput();
        find.focus();
        find.select();
      }, "link");
      button.title = names[peer];
      line.append(element("span", "绝对相关性最高 · " + finiteLabel(corr[peer]) + " / " + sampleCount(days[peer]) +
        " 日 · 按全部候选的信号计算"), button);
    }
    detail.append(line);
  }

  function inspect() {
    const i = state.focus, row = rows[i], cell = byPeriod(i, state.h);
    const title = element("div", null, "row");
    title.append(element("h3", "候选 #" + i), element("code", textLabel(row.factor)),
      element("span", "回看 " + sampleCount(row.lookback) + " 日"));
    if (typeof row.digest === "string") {
      const hash = element("code", short(row.digest));
      hash.title = row.digest;
      title.append(hash);
    }
    detail.replaceChildren(title);
    if (data.correlation && rows.length > 1) showPeer(i);
    if (controls.length) detail.append(element("p", "控制项 " + controls.map(r => textLabel(r.factor)).join("、") + "　残差 IC " +
      finiteLabel(cell.residual_ic) + " · " + sampleCount(cell.residual_sessions) + " 个有效日"));
    if (record) {
      const program = (r, name) => readRequest(name + " · 分页读取原始指令", "query_memory",
        {kind:"screen", screen_id:record.screen_id, factor_digest:r.digest});
      detail.append(program(row, "候选 #" + i + (row.factor_truncated ? " · 名称已截短" : "")));
      controls.forEach((r, index) => {
        if (r.factor_truncated) detail.append(program(r, "控制项 " + (index + 1) + " · 名称已截短"));
      });
    }
    stabilityChart(detail, stable(i, state.h));
    diagnosticFactor(detail, kind === "factor_analysis" ? {...cell, factor:null} :
      {ic_decay:cells[i], autocorrelation:row.autocorrelation}, kind);
  }

  function draw(updateDetails) {
    const [field, title, format = finiteLabel] = metrics[metric.selectedIndex];
    const counts = field === "residual_ic" ? ["残差 IC", "residual_sessions"] :
      field === "ic" ? ["IC", "ic_sessions"] : field === "paired_spread" ?
        ["同日差", "paired_spread_sessions"] : ["Rank IC", "rank_ic_sessions"];
    coverage.textContent = "有效 " + counts[0] + " / 可用日";
    const rate = field === "rank_ic_positive_rate";
    key.querySelector(".negativeKey").textContent = rate ? "低于 50%" : "负值";
    key.querySelector(".positiveKey").textContent = rate ? "高于 50%" : "正值";
    const value = (i, h) => byPeriod(i, h)[field] ?? stable(i, h)?.[field];
    const q = state.filter.trim().toLowerCase();
    const indices = /^#\d+(\s+#\d+)*$/.test(q) ? new Set(q.split(/\s+/)) : null;
    const shown = rows.map((_, i) => i).filter(i => indices ? indices.has("#" + i) :
      (textLabel(rows[i].factor) + " " + textLabel(rows[i].digest)).toLowerCase().includes(q));
    if (state.sort) shown.sort((a, b) => {
      const x = value(a, state.h), y = value(b, state.h);
      if (!Number.isFinite(x) || !Number.isFinite(y)) return Number(Number.isFinite(y)) - Number(Number.isFinite(x));
      return (x-y) * state.sort || a-b;
    });
    total.textContent = shown.length + " / " + rows.length + " 个候选";
    if (!shown.includes(state.focus)) total.append(" · 详情 #" + state.focus + " 在筛选外");
    table.setAttribute("aria-label", title + " · 按持有期比较候选");
    titles.forEach((th, j) => {
      const active = periods[j] === state.h;
      th.classList.toggle("active", active);
      if (active && state.sort) th.setAttribute("aria-sort", state.sort > 0 ? "ascending" : "descending");
      else th.removeAttribute("aria-sort");
    });
    if (data.correlation) header.lastElementChild.textContent = "与 #" + state.focus + " 相关 / 共同日";
    body.replaceChildren();
    if (!shown.length) {
      const td = body.insertRow().insertCell();
      td.colSpan = header.cells.length;
      td.textContent = "没有匹配的候选。清空搜索可查看全部。";
    }
    const all = rows.flatMap((_, i) => periods.map(h => value(i, h))).filter(Number.isFinite);
    const scale = rate ? 0.5 : all.reduce((m, v) => Math.max(m, Math.abs(v)), 0);
    for (const i of shown) {
      const tr = body.insertRow();
      if (record) {
        const box = element("input");
        box.type = "checkbox";
        box.setAttribute("aria-label", "选择候选 " + names[i]);
        box.value = i;
        box.onchange = () => {
          if (box.checked) state.picked.push(i);
          else state.picked = state.picked.filter(slot => slot !== i);
          sync();
        };
        const pick = tr.insertCell();
        pick.className = "pick";
        pick.append(box);
      }
      const button = action(names[i], () => {
        state.focus = i;
        draw(true);
        body.querySelector('[aria-pressed="true"]').focus({preventScroll:true});
      }, "link");
      button.title = names[i] + "  " + textLabel(rows[i].digest);
      button.setAttribute("aria-pressed", String(i === state.focus));
      const formula = tr.insertCell();
      formula.className = "formula";
      formula.append(button);
      for (const h of periods) {
        const td = tr.insertCell(), v = value(i, h);
        td.textContent = format(v);
        td.title = names[i] + " · " + h + " 日 " + title + " " + td.textContent;
        const centered = rate && Number.isFinite(v) ? v - 0.5 : v;
        if (Number.isFinite(centered) && centered !== 0) {
          td.className = (centered > 0 ? "gain" : "loss") + Math.ceil(Math.abs(centered) / scale * 4);
        }
        td.classList.add("period");
        if (h === state.h) td.classList.add("active");
      }
      const s = stable(i, state.h);
      const n = field === "residual_ic" ? byPeriod(i, state.h).residual_sessions : s?.[counts[1]];
      tr.insertCell().textContent = sampleCount(n) + " / " + sampleCount(s?.possible_sessions);
      if (data.correlation) tr.insertCell().textContent = finiteLabel(data.correlation[state.focus]?.[i]) +
        " / " + sampleCount(data.correlation_sessions?.[state.focus]?.[i]);
    }
    sync();
    if (updateDetails) inspect();
  }
  find.oninput = () => { state.filter = find.value; draw(false); };
  metric.onchange = () => { state.metric = metric.selectedIndex; draw(false); };
  horizon.onchange = () => {
    state.h = Number(horizon.value);
    draw(true);
    const active = titles[horizon.selectedIndex];
    scroller.scrollLeft = Math.max(0, active.offsetLeft + active.offsetWidth - scroller.clientWidth);
  };
  draw(true);
}
