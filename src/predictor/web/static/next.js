"use strict";

// 接口文本只作为文本节点。图形只用经过检查的数值，证据只允许外部网页链接。
const $ = (selector) => document.querySelector(selector);
const app = $("#app");
const detail = $("#detail");
const record = $("#record");
const domains = {
  tech: "科技与 AI", macro: "宏观经济", corporate: "企业与监管",
  supply: "供应链与国际事件", price: "价格与行情",
};
const cohorts = { benchmark: "独立评测", autonomous: "自主选题", user: "用户提问", replay: "历史回放" };
const horizons = { first: "首次预测", "30d": "提前 30 天", "7d": "提前 7 天", "1d": "提前 1 天", final: "最终有效预测" };
const states = { open: "进行中", pending: "待揭晓", verified: "已核验", review: "待复核", void: "已作废" };
const arms = {
  official: "正式预测", baseline: "统计基线", zero_shot: "单模型零样本", agent: "独立研究",
  specialist: "领域模型", market: "同期市场", blend: "市场融合", raw: "校准前",
  calibrated: "校准后", prior: "候选先验", experiment: "实验预测",
};
const statuses = {
  ...states, healthy: "正常", ok: "正常", success: "成功", idle: "空闲", unknown: "未知",
  warn: "警告", warning: "警告", error: "异常", critical: "严重", info: "提示", important: "重要", degraded: "运行受限",
  running: "运行中", queued: "排队中", retry: "等待重试", done: "已完成", failed: "已失败",
  skipped: "已跳过", supported: "有证据支持", refuted: "已反驳", uncertain: "尚不确定",
  registered: "已登记", testing: "验证中", promoted: "已晋升", retired: "已淘汰", rolled_back: "已回退",
  candidate: "候选", validated: "已验证", rejected: "已否决", active: "已启用",
  conflict: "证据冲突", settled_review: "结算待核", lead: "有新线索", changed: "条件变化",
  watching: "跟踪中", archived: "已归档",
};
const kindLabels = {
  discovered: "发现事件", evidence: "补充证据", registered: "登记问题", forecast: "生成预测",
  relationship: "关联事件", invalidated: "关联失效", resolution: "揭晓结果", update: "更新预测",
  observed: "已见观测，暂停出报",
  discover: "事件发现", refresh: "刷新数据", predict: "预测", resolve: "揭晓", evolve: "策略实验",
  backup: "备份", health: "健康检查", research: "研究", monitor: "监测", score: "评分",
  refuse: "拒答", failed: "执行失败", defer: "暂缓预测", review: "人工复核",
  quote: "市场报价", analytics: "统计分析", digest: "生成简报", panel: "评测选题", watch: "事件监测",
  delivery_issue: "未来周实验签发", delivery_verify: "未来周独立核验", delivery_assess: "未来周配对复算",
  carry: "历史问题跟踪", selection: "自主选题", pending: "等待揭晓", verified: "核验完成", void: "问题作废",
};
const causeLabels = {
  data_missing: "数据缺失", source_error: "来源错误", time_leakage: "时间信息泄漏",
  definition_error: "问题定义错误", reasoning_error: "推理错误", base_rate_error: "基准率错误",
  model_bias: "模型偏差", calibration_error: "校准错误", resolution_error: "揭晓错误",
  randomness: "随机性", pending: "待核验", ok: "未见方向错误",
};
const pages = {
  events: "事件追踪", scores: "预测表现", experiments: "策略实验", reviews: "人工复核", health: "运行状态",
};
const icons = {
  events: "M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Zm13 0a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z",
  scores: "M3 3v18h18M7 15l4-5 4 2 6-8",
  experiments: "M9 3h6M10 3v6l-6 10q-.5 2 2 2h12q2.5 0 2-2L14 9V3M8 14h8",
  reviews: "M9 5H5v16h14V5h-4M9 3h6v4H9zM9 14l2 2 4-5",
  health: "M2 12h5l3-8 4 16 3-8h5",
  archive: "M3 4h18v5H3zM5 9v11h14V9M10 13h4",
  moon: "M21 14A9.5 9.5 0 1 1 10 3a8.5 8.5 0 0 0 11 11Z",
  sun: "M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0ZM12 1v2m0 18v2M1 12h2m18 0h2M4 4l1 1m14 14 1 1M4 20l1-1M19 5l1-1",
  close: "m6 6 12 12M18 6 6 18",
  refresh: "M20 10a8.5 8.5 0 1 0-.8 7M20 4v6h-6",
  search: "M17.5 10.5a7 7 0 1 1-14 0 7 7 0 1 1 14 0ZM16 16l5 5",
  next: "m9 5 7 7-7 7",
  external: "M14 4h6v6m0-6L10 14M10 5H4v15h15v-6",
  tech: "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
  macro: "M2 8l10-5 10 5H2ZM5 11v7m5-7v7m4-7v7m5-7v7M3 21h18",
  corporate: "M3 21h18M5 21V3h10v18m0-13h4v13M9 7h2m-2 4h2m-2 4h2",
  supply: "M3 7l9-5 9 5v10l-9 5-9-5ZM3 7l9 5 9-5m-9 5v10M8 4.2l9 5",
  price: "M2 17l7-7 4 4 9-9m-6 0h6v6",
  alert: "M12 3 1.5 21h21ZM12 10v4m0 3v.2",
  calendar: "M3 5h18v16H3ZM7 3v4m10-4v4M3 10h18M7 14h1m3 0h1m3 0h1m-9 3h1m3 0h1",
};
const empty = "—";
const isObject = (x) => x !== null && typeof x === "object" && !Array.isArray(x);
const list = (x) => Array.isArray(x) ? x : [];
const rows = (x) => list(x).filter(isObject);
const has = (map, key) => Object.hasOwn(map, key);
const label = (map, key) => has(map, key) ? map[key] : show(key);
const numeric = Number.isFinite;
const validRate = (x) => numeric(x) && x >= 0 && x <= 1;
const count = (x) => Number.isSafeInteger(x) && x >= 0 ? String(x) : empty;
const show = (x) => x == null || x === "" ? empty : typeof x === "object" ? JSON.stringify(x) : String(x);
const fmt = (x, places = 4) => numeric(x) ? x.toFixed(places) : empty;
const signed = (x) => numeric(x) ? (x > 0 ? "+" : "") + fmt(x) : empty;
const newest = (a, b) => (instant(b.created_at) ?? -Infinity) - (instant(a.created_at) ?? -Infinity);

function percent(x) {
  if (!validRate(x)) return empty;
  if (x > 0 && x < 0.001) return "<0.1%";
  if (x < 1 && x > 0.999) return ">99.9%";
  return Number((x * 100).toFixed(1)) + "%";
}

function difference(q) {
  return validRate(q.probability) && validRate(q.previous) ? q.probability - q.previous : null;
}

function change(q) {
  const delta = difference(q);
  if (delta === null) return el("span", "muted", empty);
  if (delta === 0) return el("span", "muted", "持平");
  const points = Math.abs(delta) < 0.001 ? "<0.1" : Number((Math.abs(delta) * 100).toFixed(1));
  const node = el("span", delta > 0 ? "rise" : "fall", (delta > 0 ? "↑ " : "↓ ") + points);
  const hint = `上次 ${percent(q.previous)}，${delta > 0 ? "上升" : "下降"} ${points} 个百分点`;
  node.title = hint;
  node.setAttribute("aria-label", hint);
  return node;
}

function instant(value) {
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|\+00:00)$/.test(value)) return null;
  const ms = Date.parse(value);
  return numeric(ms) && new Date(ms).toISOString().slice(0, 16) === value.slice(0, 16) ? ms : null;
}

function time(value, seconds = false) {
  const ms = instant(value);
  if (ms === null) return el("span", "muted", empty);
  const node = el("time", "", new Date(ms).toISOString().slice(0, seconds ? 19 : 16).replace("T", " "));
  node.dateTime = value;
  node.title = value;
  return node;
}

// 保留 UTC 小数秒的原始精度，同一毫秒内也可能有先后顺序。
function clockKey(value) {
  const ms = instant(value);
  if (ms === null) return null;
  const fraction = value.match(/\.(\d+)/)?.[1] || "";
  return new Date(ms).toISOString().slice(0, 19) + "." + fraction.padEnd(9, "0");
}

function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children.flat().filter((item) => item != null));
  return node;
}

function svg(tag, attrs, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

function icon(name) {
  return svg("svg", { class: "icon", viewBox: "0 0 24 24", "aria-hidden": "true" },
    svg("path", { d: has(icons, name) ? icons[name] : icons.events }));
}

function button(className, click, ...children) {
  const node = el("button", className, ...children);
  node.type = "button";
  node.addEventListener("click", click);
  return node;
}

function destination(href, ...children) {
  const node = el("a", "text-link", ...children);
  node.href = href;
  return node;
}

function source(url, title) {
  let parsed;
  try { parsed = new URL(url); } catch { /* 无法还原来源 */ }
  if (!parsed || !["http:", "https:"].includes(parsed.protocol) || parsed.username || parsed.password) {
    return el("span", "", title || "来源", el("small", "muted", "（无可用链接）"));
  }
  const a = destination(parsed.href, title || parsed.hostname, icon("external"));
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.title = parsed.href;
  return a;
}

function choice(name, options, value, onChange) {
  const select = el("select");
  select.setAttribute("aria-label", name);
  for (const [key, title] of Object.entries(options)) select.add(new Option(title, key));
  select.value = value;
  select.addEventListener("change", () => onChange(select.value));
  return select;
}

function badge(status, labels = statuses) {
  let tone = "";
  if (["ok", "healthy", "success", "done", "verified", "promoted", "validated", "supported"].includes(status)) tone = "good";
  if (["critical", "failed", "error", "refuted", "rolled_back", "conflict"].includes(status)) tone = "bad";
  if (["warning", "warn", "important", "review", "pending", "retry", "degraded", "candidate"].includes(status)) tone = "warn";
  if (["open", "running", "testing", "info", "registered"].includes(status)) tone = "accent";
  return el("span", "badge " + tone, label(labels, status));
}

function blank(title, hint, action) {
  return el("div", "blank", el("strong", "", title), hint && el("p", "", hint), action);
}

function box(title, ...content) {
  return el("section", "box", el("h2", "", title), ...content);
}

function facts(pairs, className = "facts") {
  return el("dl", className, pairs.map(([key, value]) =>
    el("div", "", el("dt", "", key), el("dd", "", value ?? empty))));
}

function table(title, columns, data) {
  const head = el("tr");
  const wide = columns.length > 3;
  for (const text of columns) {
    const th = el("th", "", text);
    th.scope = "col";
    head.append(th);
  }
  const body = el("tbody");
  for (const [first, ...cells] of data) {
    const th = el("th", "", first);
    th.scope = "row";
    body.append(el("tr", "", th, cells.map((cell, index) => {
      if (!wide) return el("td", "", cell);
      const key = el("span", "mobile-key", columns[index + 1]);
      key.setAttribute("aria-hidden", "true");
      return el("td", "", key, el("span", "", cell));
    })));
  }
  const wrap = el("div", wide ? "table-scroll wide-table" : "table-scroll",
    el("table", "", el("caption", "sr", title), el("thead", "", head), body));
  wrap.tabIndex = 0;
  wrap.setAttribute("role", "region");
  wrap.setAttribute("aria-label", title);
  return wrap;
}

// 请求按页面与筛选条件隔离，绝不在新口径下展示旧分数。
const filters = { text: "", domain: "", topic: "", status: "", cohort: "", order: "latest", limit: 16 };
const scoring = { cohort: "benchmark", horizon: "7d" };
const studying = { cohort: "autonomous" };
const page = () => has(pages, location.hash.slice(1)) ? location.hash.slice(1) : "events";
let snapshot;
let snapshotKey;
let overviewRequest;
let detailRequest;
let rankByChange = false;

async function read(path, controller) {
  const timer = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await fetch(path, { cache: "no-store", signal: controller.signal, redirect: "error" });
    if (!response.ok) throw Object.assign(new Error(), { status: response.status });
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}

// Check a small cursor without refreshing the page, moving focus or acknowledging
// any ledger entry. Only this tab remembers a dismissal.
let noticeBase;
let noticePoll;
let noticeTimer;
let noticeMisses = 0;
let noticeShown;
let jumpToNotices = false;

function noticeDelta(base, next) {
  if (!next || typeof next.instance !== "string" || !next.instance ||
      !Number.isSafeInteger(next.count) || next.count < 0 ||
      (next.count && (typeof next.latest?.id !== "string" || typeof next.latest.title !== "string" ||
        !["important", "error", "critical", "review"].includes(next.latest.level)))) {
    throw new TypeError("提醒数据不完整");
  }
  if (!base) return 0;
  if (next.instance !== base.instance || next.count < base.count ||
      (next.count === base.count && next.latest?.id !== base.latest?.id)) return null;
  return next.count - base.count;
}

function showIncoming(next, reviewed = false) {
  const panel = $("#incoming");
  const count = noticeDelta(noticeBase, next);
  noticeMisses = 0;
  if (count === null) {
    if (noticeShown === "reset") return;
    noticeShown = "reset";
    panel.hidden = false;
    panel.replaceChildren(icon("alert"), "当前账本或实例已更换，请重新加载后查阅。",
      button("control", () => location.reload(), "重新加载"));
    return;
  }
  if (!count || reviewed) {
    noticeBase = next;
    noticeShown = null;
    panel.hidden = true;
    panel.replaceChildren();
    return;
  }
  const open = () => {
    jumpToNotices = true;
    if (page() === "health") {
      loadPage("refresh");
      window.scrollTo(0, 0);
    } else location.hash = "health";
  };
  const last = next.latest;
  const cursor = next.count + "/" + last.id;
  if (noticeShown === cursor) return;
  noticeShown = cursor;
  const title = el("span", "incoming-title", last.title);
  title.title = last.title;
  panel.hidden = false;
  panel.replaceChildren(badge(last.level), el("strong", "", count + " 条新提醒"), title,
    button("control", open, "查看提醒", icon("next")),
    button("control", () => showIncoming(next, true), "收起"));
}

function followNotices(delay = 60000) {
  clearTimeout(noticeTimer);
  noticePoll?.abort();
  noticePoll = null;
  if (!noticeBase || document.hidden) return;
  noticeTimer = setTimeout(async () => {
    const controller = new AbortController();
    noticePoll = controller;
    try {
      const next = await read("/api/v2/notifications", controller);
      if (noticePoll === controller) showIncoming(next);
    } catch {
      if (noticePoll === controller && ++noticeMisses === 2) {
        const panel = $("#incoming");
        noticeShown = "interrupted";
        panel.hidden = false;
        panel.replaceChildren(icon("alert"), "提醒连接暂时中断，当前页面仍是先前快照。",
          button("control", () => { noticeMisses = 1; followNotices(0); }, "重新检查"));
      }
    } finally {
      if (noticePoll === controller) followNotices();
    }
  }, delay);
}

document.addEventListener("visibilitychange", () => followNotices(0));

function failure(error, retry, stale = false) {
  let note = "无法连接预测服务，请检查本机服务与网络。";
  if (error.name === "AbortError") note = "读取超时，请稍后重试。";
  else if (error.status === 404) note = "记录或接口不存在，请核对数据和服务版本。";
  else if (error.status === 503) note = "预测服务暂不可用，请稍后重试。";
  else if (error.status) note = `服务返回 HTTP ${error.status}，请检查服务状态。`;
  else if (error instanceof SyntaxError) note = "接口返回的数据不完整或格式错误，请检查服务版本。";
  const node = el("div", "failure", icon("alert"), el("div", "", note,
    stale ? el("strong", "", " 当前保留上次读取的快照。") : null),
    button("control", retry, "重新加载"));
  node.setAttribute("role", "alert");
  return node;
}

function oldReview(r) {
  return r.origin === "legacy" || String(r.question_id).startsWith("legacy-");
}

function mastData(data) {
  $("#protocol").textContent = data?.protocol ? "协议 " + show(data.protocol) : "";
  const counter = $("#review-count");
  const current = rows(data?.reviews).filter(r => !oldReview(r)).length;
  counter.hidden = !current;
  counter.textContent = current ? String(current) : "";
  const signal = $("#signal");
  signal.hidden = !data?.health?.status;
  if (!signal.hidden) {
    const status = badge(data.health.status);
    signal.className = status.className;
    signal.title = status.textContent;
    signal.replaceChildren(el("span", "sr", status.textContent));
  }
}

// 缺少列表不能等价为零条记录，尤其是待人工复核和告警。
function records(data, keys) {
  return isObject(data) && keys.every((k) => Array.isArray(data[k]) && data[k].every(isObject));
}

function validateOverview(data, view) {
  if (!records(data, ["events", "reviews", "alerts"]) || !isObject(data.health) ||
      instant(data.as_of) === null) throw new SyntaxError();
  if (view === "events" && !data.events.every((e) => records(e, ["questions"]))) throw new SyntaxError();
  if (view === "health" && !records(data.health, ["jobs"])) throw new SyntaxError();
  if (view === "experiments" && !records(data, ["experiments", "lessons", "errors"])) throw new SyntaxError();
  if (view === "scores" && !records(data.metrics, ["bins", "comparisons", "by_domain", "by_horizon"])) throw new SyntaxError();
}

function route() {
  if (detail.open) detail.close();
  const current = page();
  for (const link of document.querySelectorAll("#pages a")) {
    if (link.hash === "#" + current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  document.title = pages[current] + " · Foresight";
  window.scrollTo(0, 0);
  loadPage();
}

function scoreControls(experiments) {
  const filter = experiments ? studying : scoring;
  const update = (key, value) => {
    filter[key] = value;
    loadPage(key);
  };
  const name = experiments ? "实验队列" : "评测队列";
  const cohort = choice(name, {
    benchmark: cohorts.benchmark, autonomous: cohorts.autonomous, user: cohorts.user,
  }, filter.cohort, (value) => update("cohort", value));
  cohort.id = "cohort";
  const controls = el("div", "score-controls", el("label", "", name, cohort));
  if (experiments) return controls;
  const horizon = choice("预测提前量", horizons, scoring.horizon, (value) => update("horizon", value));
  horizon.id = "horizon";
  controls.append(el("label", "", "预测提前量", horizon));
  return controls;
}

async function loadPage(focusId) {
  overviewRequest?.abort();
  const controller = new AbortController();
  overviewRequest = controller;
  const view = page();
  if (view !== "health") jumpToNotices = false;
  const params = view === "scores" ? scoring : view === "experiments" ? studying : null;
  const url = "/api/v2/overview" + (params ? "?" + new URLSearchParams(params) : "");
  const timestamp = el("span", "as-of");
  const refresh = button("control", () => loadPage("refresh"), icon("refresh"), "刷新");
  refresh.id = "refresh";
  const title = el("h1", "", pages[view]);
  const header = el("div", "headline", title, el("div", "snapshot", timestamp, refresh));
  const output = el("div", "output");
  const alerts = el("div");
  app.replaceChildren(header, alerts);
  if (params) app.append(scoreControls(view === "experiments"));
  app.append(output);
  if (focusId) document.getElementById(focusId)?.focus();

  function render(data) {
    const renderers = { events: eventView, scores: scoreView, experiments: experimentView, reviews: reviewView, health: healthView };
    const body = renderers[view](data);
    output.replaceChildren(body);
    title.replaceChildren(pages[view]);
    if (view === "events") title.append(el("span", "tally", rows(data.events).length + " 个事件"));
    timestamp.replaceChildren("数据截至 ", time(data.as_of), " UTC");
    mastData(data);
  }

  const key = view + url;
  const sameKey = snapshot && snapshotKey === key;
  if (sameKey) render(snapshot);
  else {
    output.append(el("p", "loading", "正在读取" + pages[view] + "…"));
    mastData(null);
  }
  refresh.setAttribute("aria-busy", "true");
  output.setAttribute("aria-busy", "true");
  $("#notice").textContent = "正在读取" + pages[view];
  try {
    const data = await read(url, controller);
    if (controller !== overviewRequest) return;
    validateOverview(data, view);
    render(data);
    snapshot = data;
    snapshotKey = key;
    if (data.notifications) {
      showIncoming(data.notifications, view === "health");
      followNotices();
    }
    if (view === "health" && jumpToNotices) {
      jumpToNotices = false;
      const target = $("#notice-history");
      target?.focus({ preventScroll: true });
      target?.scrollIntoView({ block: "start" });
    }
    $("#notice").textContent = pages[view] + "已更新";
  } catch (error) {
    if (controller !== overviewRequest) return;
    if (!sameKey) output.replaceChildren();
    alerts.replaceChildren(failure(error, () => loadPage("refresh"), sameKey));
    $("#notice").textContent = "";
    if (sameKey) mastData(null);
  } finally {
    refresh.removeAttribute("aria-busy");
    output.removeAttribute("aria-busy");
  }
}

function questionButton(q, className, ...children) {
  const id = q.question_id ?? q.id;
  const node = button(className, () => openQuestion(id), ...children);
  node.setAttribute("aria-haspopup", "dialog");
  if (typeof id !== "string" || !id || id === "." || id === "..") node.disabled = true;
  return node;
}

function domainMark(domain) {
  return el("span", "domain " + (has(domains, domain) ? domain : ""), icon(domain), label(domains, domain));
}

function forecastKind(q) {
  if (q.cohort === "legacy") return "旧协议归档";
  if (q.cohort === "replay") return "历史回放";
  if (q.kind === "prior" || q.arm === "prior") return "候选先验";
  if (q.kind === "experiment" || q.arm === "experiment") return "实验预测";
  if (!has(cohorts, q.cohort)) return "来源未标明";
  return validRate(q.probability) ? "正式预测" : "暂无正式预测";
}

function probabilityAxis(q) {
  const x = q.probability * 100 + "%";
  const track = svg("svg", { class: "track", "aria-hidden": "true", width: "100%", height: 26 });
  track.append(svg("line", { x1: 0, x2: "100%", y1: 13, y2: 13, class: "rail" }));
  for (let i = 0; i <= 20; i++) {
    const tick = i * 5 + "%";
    track.append(svg("line", { x1: tick, x2: tick, y1: i % 5 ? 11 : 0, y2: i % 5 ? 15 : 26, class: "tick" }));
  }
  if (validRate(q.previous)) {
    const prev = q.previous * 100 + "%";
    track.append(svg("line", { x1: prev, x2: x, y1: 13, y2: 13, class: "bridge" }),
      svg("circle", { cx: prev, cy: 13, r: 4, class: "before" }));
  }
  track.append(svg("circle", { cx: x, cy: 13, r: 10, class: "halo" }),
    svg("circle", { cx: x, cy: 13, r: 5, class: "now" }));
  return track;
}

function comparisonPlot(active) {
  const panel = el("section", "plot");
  const eligible = active.filter(({ q }) => forecastKind(q) === "正式预测");
  const moved = eligible.filter(({ q }) => difference(q) !== null)
    .sort((a, b) => Math.abs(difference(b.q)) - Math.abs(difference(a.q)));
  if (!moved.length) rankByChange = false;
  const ranking = choice("概率图排序", { latest: "事件更新", change: "绝对变动" },
    rankByChange ? "change" : "latest", (value) => {
      rankByChange = value === "change";
      draw();
    });
  const title = el("h2", "", "进行中预测");
  const key = el("span", "legend", el("span", "swatch"), "当前概率");
  if (moved.length) key.append(el("span", "swatch previous"), "上次概率");
  const heading = el("div", "plot-title", title, eligible.length ? key : null, moved.length ? ranking : null);
  const body = el("div", "plot-body");
  panel.append(heading, body);
  if (!eligible.length) {
    body.append(blank("暂无进行中的正式预测", "有正式概率后，这里会显示预测及其变动。",
      destination("#health", "查看运行状态")));
    return panel;
  }
  function draw() {
    const ranked = rankByChange ? moved : eligible;
    const scale = el("div", "axis", [0, 25, 50, 75, 100].map((n) => el("span", "", n + "%")));
    scale.setAttribute("aria-hidden", "true");
    const heading = el("div", "plot-row ticks", el("span", "", rankByChange ? "变动最大" : "近期更新"),
      scale, el("span", "", "概率"), el("span", "", "变动 / 点"));
    body.replaceChildren(heading);
    for (const { e, q } of ranked.slice(0, 5)) {
      const row = questionButton(q, "plot-row plotted",
        el("span", "series", icon(e.domain), el("span", "", q.short_claim || e.title || q.title)),
        probabilityAxis(q), el("strong", "", percent(q.probability)), change(q));
      row.title = `${q.title}  当前 ${percent(q.probability)}  上次 ${percent(q.previous)}`;
      row.setAttribute("aria-label", row.title);
      body.append(row);
    }
    if (ranked.length > 5) body.append(el("span", "plot-count", `显示前 5 项，共 ${ranked.length} 项`));
  }
  draw();
  return panel;
}

function schedule(active) {
  const future = [...active].sort((a, b) => instant(a.q.deadline) - instant(b.q.deadline));
  const panel = el("section", "schedule", el("h2", "", icon("calendar"), "即将截止", el("small", "", "UTC")));
  if (!future.length) panel.append(blank("暂无即将截止的问题", "这里只列出有明确截止时间的进行中问题。"));
  for (const { q } of future.slice(0, 3)) {
    const date = time(q.deadline);
    date.replaceChildren(el("strong", "", q.deadline.slice(5, 10).replace("-", "/")), q.deadline.slice(11, 16));
    const row = questionButton(q, "due", date, el("span", "", q.title), icon("next"));
    row.title = q.title;
    row.setAttribute("aria-label", q.deadline.slice(0, 16).replace("T", " ") + " UTC 截止，" + q.title);
    panel.append(row);
  }
  return panel;
}

function eventView(data) {
  const events = rows(data.events).sort((a, b) => (instant(b.updated_at) ?? -Infinity) - (instant(a.updated_at) ?? -Infinity));
  const now = instant(data.as_of);
  const active = events.flatMap((e) => rows(e.questions)
    .filter((q) => q.status === "open" && q.cohort !== "replay" &&
      instant(q.deadline) !== null && instant(q.deadline) > now)
    .map((q) => ({ e, q })));
  const hero = el("div", "observatory", comparisonPlot(active), schedule(active));
  const issues = rows(data.reviews).filter(r => !oldReview(r)).length;
  const archive = rows(data.reviews).length - issues;
  const alerts = rows(data.alerts);
  const inbox = issues || archive || alerts.length ? el("div", "inbox",
    issues ? destination("#reviews", icon("reviews"), issues + " 项待人工复核") : null,
    archive ? destination("#reviews", icon("reviews"), "旧协议复核 · " + archive + " 项") : null,
    alerts.length ? destination("#health", icon("alert"), "最新提醒", el("span", "", alerts.sort(newest)[0].title)) : null) : null;
  if (!events.length) {
    return el("div", "stack", inbox, el("section", "box", blank("尚未记录事件",
      "发现事件后会在这里按主题和领域归集问题。可以先检查任务，或查看旧协议归档。",
      el("div", "actions", destination("#health", "查看运行状态"), destination("/legacy", "旧版归档")))));
  }

  const topics = [...new Set(events.flatMap((e) => list(e.topics)).filter((t) => typeof t === "string" && t))];
  if (!topics.includes(filters.topic)) filters.topic = "";
  const search = el("input");
  search.type = "search";
  search.placeholder = "搜索事件、主题或问题";
  search.setAttribute("aria-label", search.placeholder);
  search.value = filters.text;
  search.addEventListener("input", () => set("text", search.value));
  const domain = choice("筛选领域", { "": "全部领域", ...domains }, filters.domain, (v) => set("domain", v));
  const status = choice("问题状态", { "": "全部状态", ...states }, filters.status, (v) => set("status", v));
  const cohort = choice("问题类型", { "": "全部类型", ...cohorts }, filters.cohort, (v) => set("cohort", v));
  const topic = choice("关注主题", { "": "全部主题", ...Object.fromEntries(topics.map((t) => [t, t])) },
    filters.topic, (v) => set("topic", v));
  const order = choice("事件排序", { latest: "最近更新", deadline: "最早截止", change: "变动最大" },
    filters.order, (v) => set("order", v));
  const countText = el("span", "muted");
  countText.setAttribute("role", "status");
  const results = el("div", "event-list");
  const reset = button("plain", () => {
    for (const node of [search, domain, status, cohort, topic]) node.value = "";
    Object.assign(filters, { text: "", domain: "", topic: "", status: "", cohort: "" });
    set("order", order.value);
    search.focus();
  }, "清除筛选");
  const toolbar = el("div", "toolbar", el("h2", "", "事件列表"), countText,
    el("label", "search", icon("search"), search), order);
  const controls = el("div", "filters", domain, status, cohort, topics.length ? topic : null, reset);

  function set(field, value) {
    filters[field] = value;
    filters.limit = 16;
    draw();
  }
  function draw() {
    const term = filters.text.trim().toLowerCase();
    const matches = (...parts) => parts.join(" ").toLowerCase().includes(term);
    const selected = [];
    for (const event of events) {
      if (filters.domain && filters.domain !== event.domain) continue;
      if (filters.topic && !list(event.topics).includes(filters.topic)) continue;
      const eventMatches = matches(event.title, event.entity, event.summary, ...list(event.topics), label(domains, event.domain));
      const questions = rows(event.questions).filter((q) => (!filters.status || filters.status === q.status)
        && (!filters.cohort || filters.cohort === q.cohort) && (eventMatches || matches(q.title, q.reason, q.id)));
      if (!questions.length && (filters.status || filters.cohort || !eventMatches)) continue;
      if (!questions.length && rows(event.questions).length) continue;
      const deadline = (q) => instant(q.deadline) ?? Infinity;
      const magnitude = (q) => difference(q) === null ? -1 : Math.abs(difference(q));
      if (filters.order === "deadline") questions.sort((a, b) => deadline(a) - deadline(b));
      if (filters.order === "change") questions.sort((a, b) => magnitude(b) - magnitude(a));
      const rank = !questions.length ? Infinity : filters.order === "deadline" ? deadline(questions[0]) : -magnitude(questions[0]);
      selected.push({ event, questions, rank });
    }
    if (filters.order !== "latest") selected.sort((a, b) => a.rank - b.rank);
    reset.hidden = !term && !filters.domain && !filters.cohort && !filters.status && !filters.topic;
    const total = selected.reduce((sum, row) => sum + row.questions.length, 0);
    countText.textContent = `${selected.length} 个事件，${total} 个问题`;
    results.replaceChildren();
    if (!selected.length) {
      results.append(blank("没有匹配的事件", "请更换搜索词或清除筛选。"));
      return;
    }
    for (const { event, questions } of selected.slice(0, filters.limit)) {
      results.append(eventBlock(event, questions, (value) => {
        topic.value = value;
        set("topic", value);
        topic.focus();
      }));
    }
    if (filters.limit < selected.length) {
      results.append(button("more control", () => {
        const firstNew = filters.limit;
        filters.limit += 16;
        draw();
        results.children[firstNew]?.querySelector("summary,button")?.focus();
      }, `显示更多事件（剩余 ${selected.length - filters.limit}）`));
    }
  }
  draw();
  return el("div", "stack", hero, inbox, el("section", "ledger", toolbar, controls, results));
}

function eventBlock(event, questions, selectTopic) {
  const summary = el("details", "event-summary", el("summary", "", domainMark(event.domain),
    el("h3", "", show(event.title)), icon("next")),
    el("p", "", show(event.summary)),
    facts([["事件主体", show(event.entity)], ["事件编号", show(event.id)]]));
  const tags = list(event.topics).filter((t) => typeof t === "string" && t)
    .map((t) => button("topic", () => selectTopic(t), "#" + t));
  const block = el("article", "event", el("div", "event-header", summary,
    el("div", "tags", tags), el("small", "", "更新于 ", time(event.updated_at))));
  if (!questions.length) block.append(el("p", "note", "尚未登记可验证的问题。"));
  for (const q of questions) {
    const kind = forecastKind(q);
    const type = kind === "历史回放" ? kind : `${label(cohorts, q.cohort)} / ${kind}`;
    const context = el("span", "context", type);
    if (q.strict_blind === true && kind === "正式预测") context.append(" / 严格盲测");
    if (["refuse", "failed", "defer"].includes(q.decision)) {
      context.append(" / 最近研究" + label(kindLabels, q.decision));
    }
    const line = questionButton(q, "question",
      el("span", "question-text", el("span", "", show(q.title)), context),
      badge(q.status, states),
      el("span", "value", el("small", "", "概率"), el("strong", "", percent(q.probability))),
      el("span", "value", el("small", "", "变动 / 点"), change(q)),
      el("span", "value deadline", el("small", "", "截止时间 UTC"), time(q.deadline)), icon("next"));
    block.append(line);
  }
  return block;
}

// 校准点与对照表使用同一组非空分箱。对角线仅表示理想校准，不插值或重分箱。
function calibration(data) {
  const bins = rows(data).filter((b) => validRate(b.predicted) && validRate(b.observed) && count(b.n) !== empty && b.n > 0)
    .sort((a, b) => a.predicted - b.predicted);
  if (!bins.length) return blank("暂无校准数据", "有核验结果后方能比较预测概率和实际发生率。");
  const plot = svg("svg", { viewBox: "0 0 306 305", class: "chart calibration", role: "img",
    "aria-label": "横轴为预测概率，纵轴为实际发生率。虚线代表理想校准，各分箱的具体值见表格。" });
  const x = (p) => 43 + p * 240;
  const y = (p) => 259 - p * 240;
  for (const p of [0, 0.25, 0.5, 0.75, 1]) {
    plot.append(svg("line", { x1: x(0), x2: x(1), y1: y(p), y2: y(p) }),
      svg("line", { y1: y(0), y2: y(1), x1: x(p), x2: x(p) }),
      svg("text", { x: x(p), y: y(0) + 20, "text-anchor": "middle" }, percent(p)),
      svg("text", { x: 35, y: y(p) + 4, "text-anchor": "end" }, percent(p)));
  }
  plot.append(svg("line", { class: "ideal", x1: x(0), x2: x(1), y1: y(0), y2: y(1) }),
    svg("text", { x: x(0.5), y: 300, "text-anchor": "middle" }, "预测概率"));
  for (const b of bins) {
    plot.append(svg("circle", { cx: x(b.predicted), cy: y(b.observed), r: 5 },
      svg("title", {}, `预测 ${percent(b.predicted)}，实际 ${percent(b.observed)}，${b.n} 题`)));
  }
  return el("div", "", el("p", "note", "纵轴为实际发生率。点越接近虚线，预测与实际越一致。样本少时波动较大。"),
    el("div", "calibration-data", plot, table("校准分箱", ["平均预测", "实际发生", "样本"],
      bins.map((b) => [percent(b.predicted), percent(b.observed), count(b.n)]))));
}

function comparison(data) {
  const pairs = rows(data);
  if (!pairs.some((r) => numeric(r.n) && r.n > 0)) return blank("暂无同题配对样本",
    "需要同一问题、同一轮次、同一信息截止时间的预测和对照。");
  function interval(ci) {
    if (!Array.isArray(ci) || ci.length !== 2 || !ci.every(numeric) || ci[0] > ci[1]) return empty;
    return el("span", "interval", `[${signed(ci[0])}, ${signed(ci[1])}]`,
      ci[0] <= 0 && ci[1] >= 0 ? el("small", "muted", "含零") : null);
  }
  const clustered = pairs.some((r) => has(r, "events"));
  const columns = ["对照方法", "配对数", ...(clustered ? ["独立事件"] : []), "本系统 Brier", "对照 Brier", "改善值", "改善值置信区间", "结论范围"];
  return el("div", "", el("p", "note", "改善值 = 对照 Brier − 本系统 Brier。正值表示系统误差更小，区间含零时方向尚不确定。配对改善按事件汇总。独立对照仅比较实际作答，其余比较计入预登记替代值。"),
    table("同期基线对比", columns, pairs.map((r) => [
      el("span", "", label(arms, r.arm), r.test_kind === "independent" ? el("small","muted"," · 独立对照") : null),
      count(r.n), ...(clustered ? [count(r.events)] : []), r.n > 0 ? fmt(r.service_brier) : empty,
      r.n > 0 ? fmt(r.brier) : empty, r.n > 0 ? signed(r.delta) : empty, r.n > 0 ? interval(r.ci) : empty,
      r.n > 0 ? (r.can_claim === true ? "通过登记检验" : "仅作描述") : "无样本",
    ])));
}

function groupScores(input, field, names, title) {
  const data = rows(input);
  if (!data.length) return blank("暂无分组成绩", "该分组还没有可展示的样本。");
  return table(title, [field === "domain" ? "领域" : "预测时点", "样本", "Brier"],
    data.map((r) => [label(names, r[field]), count(r.n), r.n > 0 ? fmt(r.brier) : empty]));
}

function pendingLeads(checkpoints, events) {
  if (!isObject(checkpoints) || checkpoints.can_claim !== false) return null;
  const windows = rows(checkpoints.windows).filter(w => w.pending > 0);
  if (!windows.length) return null;
  const titles = new Map(rows(events).flatMap(e => rows(e.questions).map(q => [q.id, q.title])));
  const panel = el("section", "detail-panel", el("h3", "", "未决题的签发进度"),
    el("p", "note", "截面一过就不能补发。下表的配对要求同一轮有正式作答和统计基线。提前公开、证据冲突或撤销仍会影响资格。"),
    table("在途签发截面", ["登记批次", "未决题", "已过截面", "其中已配对", "待复核或已观测", "下一截面 UTC"],
      windows.map(w => [planName(w.selection), count(w.pending), count(w.locked), count(w.locked_pairs),
        count(w.held), time(w.next_at, true)])));
  const readiness = rows(checkpoints.readiness);
  if (readiness.length) {
    const risks = readiness.reduce((n, r) => n + (numeric(r.early_risks) ? r.early_risks : 0), 0);
    if (risks) panel.append(el("p", "advisory",
      "已观测到 " + count(risks) + " 道题可能提前公开。若独立核验确认，可能影响整个窗口的检验资格。停报不等于揭晓。"));
    panel.append(el("details", "references", el("summary", "", "七天检验需要多少独立事件？"),
      table("七天检验的条件算例", ["登记批次", "未决事件", "登记下限", "改善 0.03 至少需要", "提前公开风险"],
        readiness.map(r => [planName(r.selection), count(r.pending_events), count(r.event_floor),
          count(r.events_at_gain_03), count(r.early_risks)])),
      el("p", "note", "假设每个事件的误差都改善 0.03，按登记的检验预算计算。实际改善的波动、日期集中和配对缺失都会提高要求。这些计算不产生分数。")));
  }
  for (const [labelText, items] of [["最近已过的截面", rows(checkpoints.recent)], ["即将到达的截面", rows(checkpoints.upcoming)]]) {
    if (!items.length) continue;
    const listPanel = el("details", "references", el("summary", "", labelText + " · 最多 5 题"));
    for (const r of items) {
      const state = list(r.holds).length ? "待核对" : r.baseline_pair === true ? "已有同轮对照" :
        label({refused:"明确拒答",missing:"尚无作答",disqualified:"未通过资格核对",answered:"缺同轮基线"}, r.status);
      listPanel.append(questionButton(r, "entry review", el("span", "",
        time(r.cutoff, true), " UTC · ", state,
        el("span", "reason", show(titles.get(r.question_id) || r.adapter || r.question_id))), icon("next")));
    }
    panel.append(listPanel);
  }
  return panel;
}

function scoreView(data) {
  const m = data.metrics;
  const b = data.benchmark;
  const l = data.legacy;
  const scored = Number.isSafeInteger(m.n) && m.n > 0;
  const blind = m.strict_blind === true ? "严格盲测。" : m.strict_blind === false ? "非严格盲测。" : "";
  const scope = el("p", "note", blind + "按登记规则评价整体服务，未有效作答的题使用预先约定的替代概率。Brier 与对数损失越低越好，技能分相对统计基线计算。");
  const summary = box("前瞻战绩", scope, facts([
    ["评分样本", count(m.n)], ["独立事件", count(m.events)], ["Brier 分数", scored ? fmt(m.brier) : empty],
    ["对数损失", scored ? fmt(m.log_loss) : empty], ["Brier 技能分", scored ? signed(m.skill) : empty],
    ["覆盖率", percent(m.coverage)], ["拒答率", percent(m.refusal_rate)],
  ], "stats"));
  if (has(m, "answered")) {
    const split = [["有效作答", count(m.answered)], ["明确拒答", count(m.refused)],
      ["漏答", count(m.missing)], ["未决", count(m.pending)]];
    if (has(m, "answered_brier")) split.push(["实际作答 Brier", m.answered > 0 ? fmt(m.answered_brier) : empty]);
    if (has(m, "answered_log_loss")) split.push(["实际作答对数损失", m.answered > 0 ? fmt(m.answered_log_loss) : empty]);
    if (has(m, "substituted")) split.push(["替代计分",count(m.substituted)]);
    if (has(m, "excluded_freezes")) split.push(["已隔离轮次",count(m.excluded_freezes)]);
    if (has(m, "blind_exclusions")) split.push(["另排除的非盲轮次",count(m.blind_exclusions)]);
    if (scored && has(m,"cost_per_question")) split.push(["单题成本",money(m.cost_per_question,"CNY")]);
    summary.append(facts(split, "compact"));
  }
  if (m.selection) summary.append(el("p","note","当前成绩范围 · " + planName(m.selection)));
  if (!scored) summary.append(el("p", "advisory", "当前队列与提前量没有可靠的评分样本，尚不能判断预测能力。"));
  if (list(m.reasons).length) {
    summary.append(el("details", "references",
      el("summary", "", "查看检验限制"), el("ul", "", m.reasons.map((reason) => el("li", "", show(reason))))));
  }
  if (rows(m.refusals).length) {
    const refusals = el("details", "references", el("summary", "", "查看本队列的研究拒答记录"),
      el("p", "note", "拒答说明保留当时的判断，其中的估计未经独立核实。"));
    for (const r of rows(m.refusals)) {
      refusals.append(questionButton(r, "entry review", el("span", "", time(r.created_at), " ", show(r.question_id),
        el("span", "reason", show(r.reason))), icon("next")));
    }
    summary.append(refusals);
  }
  const replay = box("历史回测", el("p", "note", "历史回放与前瞻战绩分开统计，结果仅供研究对照。"));
  if (isObject(b) && numeric(b.n) && b.n > 0) {
    if (b.label) replay.append(el("p", "", b.label));
    replay.append(facts([["有效样本", count(b.n)], ["回测 Brier", fmt(b.brier)], ["历史对照 Brier", fmt(b.reference)]], "stats"));
  } else replay.append(blank("暂无有效回测样本", b?.label || "等待历史预测与可核验结果匹配。"));
  const legacy = box("旧协议归档", el("p", "note", "沿用原有统计口径，旧标签未经新协议核验。"),
    isObject(l) && has(l, "questions") ? facts([["问题", count(l.questions)], ["预测", count(l.predictions)], ["已揭晓", count(l.resolved)],
      ["旧版 Brier", l.resolved > 0 ? fmt(l.brier) : empty]], "stats") : el("p", "note", "未读取到旧协议摘要。"),
    destination("/legacy", icon("archive"), "查看旧版归档"));
  const registered = rows(m.annual);
  const plans = registered.length ? box("预登记检验",el("p","note","每批使用自己的登记分母和检验时点。表中只呈现当前筛选的提前量，不把多个窗口合并为一次胜出。"),
    table("独立登记窗口", ["登记批次","登记题","可评","有效作答","服务 Brier","作答 Brier","检验日 UTC"],
      registered.map(r=>[planName(r.selection),count(r.enrolled),count(r.n),count(r.answered),
        r.n ? fmt(r.service_brier) : empty, r.answered ? fmt(r.actual_brier) : empty, time(r.test_at)])),
    el("p","note","登记门槛 · 至少 "+count(registered[0].required_events)+" 个独立事件，覆盖率不低于 "+percent(registered[0].min_coverage)+"，Brier 改善区间下界须严格高于 "+fmt(registered[0].min_gain,3)+"。"),
    pendingLeads(m.checkpoints, data.events)) : null;
  return el("div", "stack", summary, plans, box("同期基线对比", comparison(m.comparisons)),
    el("div", "columns", box("概率校准", calibration(scored ? m.bins : []),
      scored && has(m,"reliability") ? facts([["可靠性误差",fmt(m.reliability)],["分辨率",fmt(m.resolution)]],"compact") : null),
      el("div", "stack", box("按领域", groupScores(m.by_domain, "domain", domains, "领域战绩")),
        box("按提前量", groupScores(m.by_horizon, "horizon", horizons, "各预测时点战绩")))),
    el("div", "columns", replay, legacy));
}

function planName(selection) {
  if (selection === "independent rotating panel v1") return "首批系列";
  if (selection === "independent extension 2026-12-27") return "扩展系列";
  return show(selection);
}

function methodTable(data) {
  if (!isObject(data)) return null;
  if (data.error) return box("专业模型候选", el("p", "note", "方法版本或签发材料校验失败，暂停展示。"));
  if (!data.registered) return null;
  const methods = rows(data.methods);
  return box("专业模型候选",
    el("p","note","在同一份签发资料上独立运行。只纳入登记后新增、至少提前 7 天的评测事件，每个事件取第一题的首次判断。"),
    table("候选方法服务评估",["方法","已登记","完成","拒答","超时","待揭晓","已排除","实际配对","服务改善"],
      methods.map(m => [show(m.title), count(m.assigned), count(m.completed), count(m.refused),
        count(m.missing), count(m.pending), count(m.excluded), count(m.paired), m.events > 0 ? signed(m.delta) : empty])),
    methods.some(m => m.events > 0) ? table("候选模型与现役模型", ["方法","已评分","候选覆盖率","现役覆盖率","实际配对改善"],
      methods.map(m => [show(m.title), count(m.events), percent(m.coverage),
        percent(m.reference_coverage), m.paired > 0 ? signed(m.paired_delta) : empty])) : null,
    el("p","note", "改善为同题现役模型减候选方法的服务 Brier，缺答按 0.5 计。检验日 ",time(data.test_at)," UTC。仅作研究，不自动晋升。"),
    data.errors ? el("p","note","有 " + count(data.errors) + " 次登记异常，请核对研究记录。") : null);
}

function researchContrasts(data) {
  if (!isObject(data)) return null;
  if (data.error) return box("研究方法对照", el("p", "note", "调用收据或登记信息未通过复核，暂停展示对照结果。"));
  if (!data.registered) return null;
  const methods = rows(data.methods);
  return box("研究方法对照",
    el("p", "note", "在同一次签发的证据里分别移除一类材料，交给同一个本机模型重新判断。只比较确实用过该材料、至少提前 "
      + count(data.min_lead_days) + " 天的独立评测题。"),
    el("p", "note", "登记于 ", time(data.registered_at), "，截至 ", time(data.test_at), "（UTC）。对照不改变正式成绩或策略。"),
    data.errors ? el("p", "note", "已记录 " + count(data.errors) + " 次对照登记异常，请核查。") : null,
    table("研究材料与配对结果", ["移除材料", "分配事件", "符合条件", "完成", "拒答", "无效", "已配对", "Brier 改善"],
      methods.map(m => [show(m.title), count(m.assigned), count(m.exposed), count(m.completed),
        count(m.refused), count(m.invalid), count(m.paired), m.paired > 0 ? signed(m.delta) : empty])),
    el("p", "note", methods.some(m => m.paired > 0) ?
      "正数表示保留材料的研究臂在同题上误差更低。未成对的拒答和遗漏按预登记值另算服务表现。" :
      "尚无满足条件的已揭晓配对，暂时无法判断这些材料是否有帮助。"));
}

function deliveryExperiment(d) {
  if (!isObject(d)) return null;
  if (d.error || d.official !== false || d.can_claim !== false) {
    return box("未来周软件交付", el("p","advisory","登记或诊断记录未通过核对，已暂停展示。"));
  }
  return box("未来周软件交付",
    el("p","note","签发截止七天后才开始观察，核对随后一周内的正式发行。此前已经发行过不决定这一周的结果。"),
    facts([["计划目标",count(d.targets)],["已签发",count(d.issued)],["其中拒答",count(d.refused)],
      ["错过签发",count(d.missed)],["已核验并评分",count(d.verified)],["需复核",count(d.review)],
      ["超过核验期",count(d.overdue)],["待复算",count(d.awaiting_assessment)]],"compact"),
    d.next_at ? el("p","note","下一批在 ",time(d.next_at)," UTC 开放。") : null,
    d.verified > 0 ? table("未来周服务成绩",["观察方法","服务 Brier","与候选实际配对"],
      [["候选",fmt(d.service_brier?.candidate),empty],
       ["长期发行频率",fmt(d.service_brier?.baseline),count(d.pairs?.baseline)],
       ["本机单模型零样本",fmt(d.service_brier?.zero_shot),count(d.pairs?.zero_shot)]]) :
      el("p","note","尚无已核验的配对成绩。"),
    el("p","note","仅用于诊断。缺答按 0.5 计入服务成绩。各项目和日期可能相关，不能据此宣布领先或晋升策略。"));
}

function experimentView(data) {
  const experiments = rows(data.experiments).sort(newest);
  const lessons = rows(data.lessons).sort(newest);
  const errors = rows(data.errors).sort((a, b) => b.n - a.n);
  const entries = el("div", "entries");
  function draw(value) {
    const filtered = experiments.filter((e) => !value || e.status === value);
    entries.replaceChildren();
    for (const e of filtered) {
      const demo = String(e.id).startsWith("demo:") || e.cohort === "replay";
      entries.append(el("article", "entry",
        el("div", "entry-head", badge(e.status), demo ? el("span", "badge warn", "隔离演练") : null,
          el("strong", "", show(e.strategy)), time(e.created_at)),
        el("h3", "", show(e.hypothesis)), el("p", "", show(e.reason)),
        facts([["实验编号", show(e.id)], ["样本数", count(e.n)], ["Brier 改善", e.n > 0 ? signed(e.delta) : empty]], "compact")));
    }
    if (!filtered.length) entries.append(blank("尚无符合条件的实验", "候选策略登记后，才会出现验证结果与晋升或淘汰原因。"));
  }
  const status = choice("实验状态", { "": "全部状态", ...Object.fromEntries(experiments
    .filter((e) => e.status).map((e) => [e.status, label(statuses, e.status)])) }, "", draw);
  draw("");
  const learning = el("div", "entries");
  function lessonsFor(period) {
    const since = instant(data.as_of) - 30 * 86400000;
    const selected = lessons.filter((l) => !period ||
      (instant(l.created_at) !== null && instant(l.created_at) >= since && instant(l.created_at) <= instant(data.as_of)));
    learning.replaceChildren();
    for (const l of selected) learning.append(el("div", "entry", el("div", "entry-head", badge(l.status), time(l.created_at)),
      el("p", "", show(l.title))));
    if (!selected.length) learning.append(blank("该时段暂无经验记录", "候选经验须经实验验证。"));
  }
  lessonsFor("");
  const max = errors.reduce((high, e) => numeric(e.n) ? Math.max(high, e.n) : high, 0);
  const causes = errors.map((e) => {
    let meter;
    if (max > 0 && count(e.n) !== empty) {
      meter = el("progress");
      meter.max = max;
      meter.value = e.n;
      meter.setAttribute("aria-hidden", "true");
    }
    return el("div", "cause", el("span", "", label(causeLabels, e.cause)), meter, el("strong", "", count(e.n)));
  });
  return el("div", "columns wide",
    el("div", "stack", box("实验预测与策略决策", el("div", "split", el("p", "note", "候选策略单独验证，实验结果不计入正式战绩。"), status), entries),
      methodTable(data.challengers), researchContrasts(data.ablations), deliveryExperiment(data.delivery)),
    el("div", "stack", box("错误归因",
      el("p", "note", "按策略登记的提前七天截面归因，独立于战绩页选择的时点。"),
      data.attribution?.insufficient_lead ? el("p", "note",
        "另有 ", count(data.attribution.insufficient_lead),
        " 道已决题在登记时提前量不足，不计入策略错误或训练。") : null,
      errors.length ? el("div", "causes", causes) :
      blank("尚无适用的错误归因", "需要对应截面有足够提前量并已核验的记录。")),
    box("经验记录", choice("经验时间范围", { "": "全部时间", month: "近 30 天" }, "", lessonsFor), learning)));
}

function priorityList(data) {
  const work = data.triage;
  if (!isObject(work?.counts)) return null;
  const c = work.counts;
  const groups = rows(work.groups).filter(row => row.count > 0);
  const tasks = rows(work.first_batch);
  const effort = work.maintenance;
  const timeReport = isObject(effort) && numeric(effort.target_minutes)
    ? el("p", "note", show(effort.month) + " UTC 人工维护目标 " + count(effort.target_minutes) + " 分钟。",
        numeric(effort.minutes)
          ? "所有者填报 " + count(effort.minutes) + " 分钟" +
            (effort.over_by > 0 ? "，已超出目标 " + count(effort.over_by) + " 分钟。" : "。")
          : "尚未填报，实际投入未知。")
    : null;
  const names = new Map(groups.map(r => [r.key, r.label]));
  const titles = new Map(rows(data.reviews).map(r => [r.question_id, r.title]));
  const choices = tasks.map(item => questionButton(item, "entry priority-task",
    el("span", "", el("span", "entry-head", el("span", "badge warn", show(names.get(item.group))),
      el("small", "", show(item.question_id))),
      el("strong", "", show(titles.get(item.question_id) || item.reason)),
      el("span", "reason", titles.has(item.question_id) ? show(item.reason) : "",
        item.review_id ? "　复核编号 " + item.review_id : "")),
    icon("next")));
  return box("建议先处理",
    facts([["建议人工核查", count(c.manual_questions) + " 题"],
      ["新协议争议", count(c.formal_review_questions) + " 题"],
      ["旧协议复核列表", count(c.legacy_reviews) + " 题"]], "stats"),
    timeReport,
    c.legacy_checked > 0 ? el("p", "note",
      "旧档当前版本已核查 " + count(c.legacy_checked) + " 题，继续保留原冲突和隔离。") : null,
    el("p", "note", tasks.length ? "优先列出正式争议和核验异常，再列旧档冲突。显示前 " + tasks.length + " 题。" :
      "当前没有建议优先人工处理的问题。"),
    tasks.length ? el("div", "entries", choices) : null,
    groups.length ? el("details", "references", el("summary", "", "查看按题归并的处理建议"),
      table("待办分类", ["分类", "题数", "处理方式", "原因"],
        groups.map(r => [show(r.label), count(r.count), label({
          manual: "人工核查", automatic: "自动跟踪", watch: "观察", reference: "归档参考",
        }, r.mode), show(r.reason)]))) : null);
}

function reviewView(data) {
  const reviews = rows(data.reviews);
  const priorities = priorityList(data);
  if (!reviews.length) return el("div", "stack", priorities, box("待人工处理",
    blank("当前没有待复核的问题", "需要人工核验的冲突会列在这里。", destination("#events", "返回事件追踪"))));
  const current = reviews.filter((r) => !oldReview(r)).sort(newest);
  // 旧协议队列已经按冲突、来源变化和到期时间排序，保留服务端次序。
  const old = reviews.filter(oldReview);
  const items = el("div", "entries");
  const filter = choice("复核来源", {
    current: "新协议（" + current.length + "）", legacy: "旧协议（" + old.length + "）",
  }, current.length ? "current" : "legacy", () => draw());
  function draw() {
    const historical = filter.value === "legacy";
    const selected = historical ? old : current;
    items.replaceChildren();
    if (!selected.length) items.append(blank("此队列没有待复核的问题"));
    function more(start) {
      for (const r of selected.slice(start, start + 25)) {
        items.append(questionButton(r, "entry review",
          el("span", "", el("span", "entry-head", badge(r.status || "review"), historical ? "旧协议" : "新协议",
            time(r.created_at)), el("strong", "", show(r.title)), el("span", "reason", show(r.reason)),
            !historical && r.diagnosis ? el("span", "reason", show(r.diagnosis)) : null,
            !historical && r.review_id ? el("small", "",
              "复核编号 ", show(r.review_id), " · 注记 ", count(r.note_count), r.handed_off ? " · 已登记转交" : "") : null,
            el("small", "", show(r.question_id))), icon("next")));
      }
      if (start + 25 < selected.length) {
        const next = button("control more", () => {
          next.remove();
          more(start + 25);
          items.children[start + 25].focus();
        }, "查看更多待复核问题");
        items.append(next);
      }
    }
    more(0);
  }
  draw();
  return el("div", "stack", priorities, box("完整复核列表", el("div", "split", el("p", "note", "请核对判定规则与原始证据。此处只读，复核前不计入正式评分。"), filter),
    current.length ? el("p", "note", "本机运行 foresight-lab review 题号 复核编号 查看原件和注记。人工意见不能直接更改真值。") : null,
    items));
}

function money(n, currency) {
  if (!numeric(n) || n < 0) return empty;
  const amount = n.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 6 });
  return amount + (currency ? " " + currency : "");
}

function budget(health) {
  const { spent, cap, currency } = health;
  const content = box("运行费用", facts([["今日已用", money(spent, currency)], ["每日上限", money(cap, currency)]], "stats"));
  if (numeric(spent) && spent >= 0 && numeric(cap) && cap >= 0) {
    if (cap > 0) {
      const meter = el("progress");
      meter.max = cap;
      meter.value = spent;
      meter.setAttribute("aria-label", "已用预算");
      content.append(meter);
    }
    if (spent >= cap) content.append(el("p", "advisory", spent > cap ? "费用已超过上限。" : "费用已达到上限。"));
    else content.append(el("p", "note", "可用余额 " + money(cap - spent, currency)));
  }
  if (has(health, "month_cap")) content.append(facts([["本月已用", money(health.month_spent, currency)],
    ["月度上限", money(health.month_cap, currency)]], "compact"));
  if (health.uncertain > 0) content.append(el("p", "advisory", count(health.uncertain) + " 笔费用尚未确认，预算按预留金额扣减。"));
  if (health.uncertain_micro > 0) content.append(el("p", "note", "未确认额度 " + money(health.uncertain_micro / 1e6, currency) + "，已计入预算。"));
  if (health.blocked) content.append(el("p", "advisory", health.recovery_blocked ?
    "已恢复至历史快照。费用对账前暂停付费调用。" : "计费冲突或超出预留，暂停付费调用。"));
  if (health.last_error) content.append(el("p", "note", "最近一次模型错误　" + show(health.last_error) + " · ", time(health.last_error_at, true)));
  return content;
}

function healthView(data) {
  const h = data.health;
  const alerts = rows(data.alerts).sort(newest);
  const jobs = rows(h.jobs).sort((a, b) => (instant(b.updated_at) ?? -Infinity) - (instant(a.updated_at) ?? -Infinity));
  const log = el("div", "entries");
  log.id = "notice-history";
  log.tabIndex = -1;
  log.setAttribute("aria-label", "提醒与告警");
  for (const a of alerts) {
    const body = el("div", "", el("div", "entry-head", badge(a.level), time(a.created_at)),
      el("strong", "", show(a.title)), el("p", "", show(a.detail)));
    log.append(a.question_id ? questionButton(a, "entry review", body, icon("next")) : el("article", "entry", body));
  }
  const listView = el("div");
  function showJobs(value) {
    const selected = jobs.filter((j) => !value || value === j.status);
    listView.replaceChildren(selected.length ? table("任务明细", ["任务", "状态", "尝试次数", "更新时间 UTC", "异常信息"],
      selected.map((j) => [label(kindLabels, j.kind), badge(j.status), count(j.attempts), time(j.updated_at, true),
        el("span", "job-error", show(j.error))])) : blank("没有符合条件的任务", "任务执行后会保留尝试次数和异常信息。"));
  }
  showJobs("");
  const status = choice("任务状态", { "": "全部状态", ...Object.fromEntries(jobs
    .filter((j) => j.status).map((j) => [j.status, label(statuses, j.status)])) }, "", showJobs);
  const healthDetail = [];
  const receipts = rows(h.host_receipts);
  const states = {running: "运行中", done: "已完成", checking: "执行中", responding: "已响应",
    responding_degraded: "已响应，业务降级", alerted: "已发出告警", stopped: "已停止",
    stale: "回执过期", failed: "执行异常", invalid: "回执无效"};
  if (h.database) healthDetail.push(["账本", h.database]);
  if (has(h, "age_seconds")) {
    const age = numeric(h.age_seconds) ? fmt(h.age_seconds / 60, 1) + " 分钟" : "无有效心跳";
    healthDetail.push(["心跳距今", age]);
  }
  if (isObject(h.details) && has(h.details, "overdue")) healthDetail.push(["逾期任务", count(h.details.overdue)]);
  if (h.details?.no_source_checks) healthDetail.push(["来源核查", "尚无官方或一手来源记录，离线新库也会显示降级"]);
  if (h.details?.source_clock_error) healthDetail.push(["来源时间", "核查时间晚于系统时钟"]);
  if (h.details?.source_checks_overdue) healthDetail.push(["来源核查", "已连续 26 小时没有新记录"]);
  if (h.details?.business_inactive) healthDetail.push(["业务执行", "近三小时无有效成功记录"]);
  if (isObject(h.details)) for (const [k,label] of Object.entries({
    terminations_24h:"近 24 小时失败记录", recovered_24h:"其中已补偿任务",
    missing_studies:"缺少研究",missing_settlements:"揭晓失联",stalled:"连续重试",stale_sources:"来源过期",
    observed_before_study:"首次研究前已有观测，保留服务缺答",
    invalid_settlements:"核验持续缺少合格来源",
    calendar_errors:"日历异常",critical:"关键告警",pending_review:"新协议待复核",
    rotation_skipped:"轮转异常", stale_exports:"过期导出", missing_exports:"目标目录缺失的导出",
    calendar_holds:"首发日期冲突", calendar_crosscheck_errors:"交叉核对源异常"
  })) if (has(h.details,k)) healthDetail.push([label,count(h.details[k])]);
  if (numeric(h.details?.calendar_checked)) {
    healthDetail.push(["首发日交叉核对",count(h.details.calendar_checked)+" 道在途题，"+count(h.details.calendar_unknown)+" 道尚无独立日期证明"]);
    if (h.details.calendar_source_at) healthDetail.push(["日历证据时点", time(h.details.calendar_source_at, true)]);
    if (numeric(h.details.calendar_last_job_checked)) healthDetail.push(["上次任务核对量", count(h.details.calendar_last_job_checked)+" 题"]);
  }
  if (isObject(h.details?.export_times)) {
    healthDetail.push(["最近自动备份",time(h.details.export_times.backup,true)],
      ["最近分析快照",time(h.details.export_times.analytics,true)]);
  }
  return el("div", "stack", el("div", "columns wide",
    box("系统健康", el("div", "health-status", badge(h.status), el("span", "", "状态更新 ", time(h.updated_at, true)),
      el("span", "", "上次成功 ", time(h.last_success_at, true))),
      facts([["近 24 小时完成率", percent(h.completion_rate)], ["失败任务", count(h.failed_jobs)],
        ["预测覆盖率", percent(h.coverage)], ["数据距今", numeric(h.freshness_hours) && h.freshness_hours >= 0 ?
          fmt(h.freshness_hours, 1) + " 小时" : empty]], "stats"),
      healthDetail.length ? facts(healthDetail, "compact") : null),
    budget(h)),
    receipts.length ? box("服务最近回执",
      el("p", "note", "进程可以正常响应，同时报告数据源异常。巡检告警表示它发现了问题。"),
      table("宿主与独立进程", ["任务", "最近状态", "回执时间 UTC"],
        receipts.map(r => [show(r.label), label(states, r.state), time(r.at, true)]))) : null,
    box("提醒与告警", alerts.length ? log : blank("接口未返回提醒", "系统健康与页面顶部的巡检告警分开记录。")),
    box("任务明细", jobs.length ? status : null, listView));
}

// 预测记录按接口的倒序展示。只有时间与概率均完整时才绘制按实际间隔定位的阶梯图。
function historyPlot(forecasts) {
  if (forecasts.length < 2 || forecasts.some((f) => !validRate(f.probability) || instant(f.created_at) === null)) return null;
  const points = [...forecasts].reverse();
  const start = instant(points[0].created_at);
  const end = instant(points.at(-1).created_at);
  if (end <= start || points.some((f, i) => i && instant(f.created_at) < instant(points[i - 1].created_at))) return null;
  const graph = svg("svg", { viewBox: "0 0 480 128", class: "chart history", role: "img",
    "aria-label": "预测概率随 UTC 时间的变化。每次更新的概率、时间与依据见下方时间线。" });
  for (const p of [0, 0.5, 1]) {
    const y = 114 - p * 100;
    graph.append(svg("line", { x1: 50, x2: 470, y1: y, y2: y }),
      svg("text", { x: 40, y: y + 4, "text-anchor": "end" }, percent(p)));
  }
  const path = svg("path", {});
  graph.append(path);
  let d = "";
  for (const f of points) {
    const x = 50 + 420 * (instant(f.created_at) - start) / (end - start);
    const y = 114 - f.probability * 100;
    d += d ? ` H${x} V${y}` : `M${x} ${y}`;
    graph.append(svg("circle", { cx: x, cy: y, r: 4 }, svg("title", {}, f.created_at + " " + percent(f.probability))));
  }
  path.setAttribute("d", d);
  return el("div", "history-wrap", graph, el("div", "split", time(points[0].created_at, true), time(points.at(-1).created_at, true)));
}

function evidenceCard(doc, cutoff, added = false) {
  const retention = { facts: "仅留事实", summary: "仅留摘要", metadata: "仅留元数据", full: "保留全文" };
  const limit = clockKey(cutoff);
  const clocks = [clockKey(doc.available_at), clockKey(doc.fetched_at)];
  let warning;
  if (limit !== null && clocks.some((t) => t !== null && t > limit)) {
    warning = "证据可得或获取时间晚于本轮信息截止，请复核。";
  } else if (limit !== null && clocks.includes(null)) {
    warning = "缺少有效时间，无法核对本轮证据时点。";
  }
  const fields = [["证据编号", show(doc.id)], ["版本", show(doc.version)], ["留存范围", label(retention, doc.retention)]];
  if (doc.source) fields.push(["来源", show(doc.source)]);
  if (doc.trust) fields.push(["来源类别", label({
    official: "官方", primary: "一手资料", secondary: "二手资料", unverified: "未经核实", market: "市场",
  }, doc.trust)]);
  if (doc.isolation) fields.push(["市场信息", label({
    structured: "结构化隔离", screened: "文本已筛查", blocked: "已隔离", quote: "冻结后报价",
  }, doc.isolation)]);
  if (doc.prior_id) fields.push(["上一版本", show(doc.prior_id)]);
  fields.push(["发布时间", time(doc.published_at, true)], ["首次可得", time(doc.available_at, true)], ["获取时间", time(doc.fetched_at, true)]);
  return el("article", "evidence-card", el("h4", "", added ? el("span", "badge good", "本轮新增") : null, source(doc.url, doc.title)),
    el("p", "", show(doc.summary)), warning ? el("p", "advisory", warning) : null,
    facts(fields));
}

function references(ids, byId, cutoff, added) {
  if (!list(ids).length) return el("p", "note", "未提供本次引用的证据编号。");
  const docs = el("details", "references", el("summary", "", `引用证据（${ids.length}）`));
  for (const id of ids) {
    const match = byId.get(id);
    docs.append(match ? evidenceCard(match, cutoff, list(added).includes(id)) : el("p", "advisory", "未返回证据记录 " + show(id)));
  }
  return docs;
}

// 只有展开指定冻结批次时才请求当时留存的输入，不回访外部网页。
function replayInputs(qid, f) {
  const id = f.freeze_id;
  if (typeof id !== "string" || !id || id === "." || id === "..") return null;
  const output = el("div", "replay");
  const panel = el("details", "references", el("summary", "", "回放本轮实际读取的资料"), output);
  let request;
  async function load() {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    output.replaceChildren(el("p", "note", "正在读取封存资料…"));
    output.setAttribute("aria-busy", "true");
    try {
      const result = await read("/api/v2/replay/" + encodeURIComponent(id), controller);
      if (request !== controller || !output.isConnected) return;
      if (!records(result, ["inputs"]) || result.freeze?.id !== id || result.freeze.question_id !== qid ||
          !clockKey(f.cutoff) || clockKey(result.study?.cutoff) !== clockKey(f.cutoff)) throw new SyntaxError();
      const items = result.inputs.map((reading) => {
        const doc = reading.document;
        if (!isObject(doc) || doc.id !== reading.evidence_id || !list(f.evidence_ids).includes(doc.id)) throw new SyntaxError();
        return el("article", "entry", el("h4", "", show(doc.title)),
          facts([["读取方", show(reading.consumer)], ["证据编号", doc.id], ["版本", show(doc.version)]]),
          el("details", "", el("summary", "", "读取内容"), el("pre", "", JSON.stringify(reading.payload, null, 2) ?? empty)),
          el("details", "", el("summary", "", "留存原件"), el("pre", "", show(doc.content))));
      });
      output.replaceChildren(el("p", "note", items.length ? "按实际留存范围回放，外部原文可能已修订。" : "本轮没有留存的读取记录。"), ...items);
    } catch (error) {
      if (request === controller && output.isConnected) output.replaceChildren(failure(error, load));
    } finally {
      if (request === controller) output.removeAttribute("aria-busy");
    }
  }
  panel.addEventListener("toggle", () => {
    if (panel.open) load();
    else {
      request?.abort();
      request = null;
      output.replaceChildren();
    }
  });
  return panel;
}

function quotesPanel(market, byId) {
  if (!isObject(market)) return null;
  return el("details", "references", el("summary", "", "独立预测冻结后的市场报价"),
    el("p", "note", market.basis === "normal_release_only"
      ? "仅在正常首发条件下可比。缺报时交易所另有处理，本系统会保留未决或转交复核。"
      : "报价时间指市场服务响应时间，不能证明最后一笔变价的时刻。"),
    facts([["来源", show(market.provider)], ["合约", show(market.contract)],
      ["买入报价", percent(market.bid)], ["卖出报价", percent(market.ask)],
      ["报价时间", time(market.observed_at, true)], ["获取时间", time(market.fetched_at, true)]]),
    references(market.evidence_id ? [market.evidence_id] : [], byId));
}

function forecastsPanel(forecasts, byId, q) {
  if (!forecasts.length) return blank("还没有预测记录", "可以查看判定规则与已收集的证据。");
  const feed = el("div", "history-feed");
  for (const [index, f] of forecasts.entries()) {
    const pairs = isObject(f.arms) ? Object.entries(f.arms) : [];
    const methods = isObject(f.versions);
    const columns = methods ? ["同轮方法", "概率", "版本"] : ["同轮方法", "概率"];
    const changes = list(f.changes).map((item) => el("li", "", show(item)));
    const blind = f.strict_blind === true ? "严格盲测" : f.strict_blind === false ? "非严格盲测" : "盲测资格未知";
    const fields = [["记录类型", f.exclusion ? "已隔离，仅供审计" : f.decision === "refuse" ? "研究拒答" : forecastKind({ ...f, cohort: q.cohort })],
      ["上次概率", percent(f.previous)], ["信息截止", time(f.cutoff, true)],
      ["方法与版本", show(f.method)], ["市场隔离", blind]];
    if (f.freeze_id) fields.push(["冻结编号", f.freeze_id]);
    if (f.blind_exclusion) fields.push(["盲测排除原因", f.blind_exclusion]);
    if (f.trigger && f.trigger !== f.reason) fields.push(["触发原因", f.trigger]);
    if (f.baseline_reason) fields.push(["基线算法", f.baseline_reason]);
    if (f.duration_change) fields.push(["时间变化的影响", f.duration_change]);
    if (f.research_reason) fields.push(["研究判断", f.research_reason]);
    if (!f.market && f.quote_issue) fields.push(["市场未配对", show(f.quote_issue.reason) + "，未生成融合对照。"]);
    if (list(f.research_warnings).length) fields.push(["引文核查", list(f.research_warnings).join(" ")]);
    if (q.status === "verified" && numeric(f.brier)) fields.push(["本次 Brier", fmt(f.brier)], ["对数损失", fmt(f.log_loss)]);
    const entry = el("details", "forecast",
      el("summary", "", icon("next"), time(f.created_at, true), el("strong", "", f.exclusion ? "已隔离" : percent(f.probability)), change(f)),
      el("div", "forecast-content", f.exclusion ? el("p", "reason", "禁止计分 · " + show(f.exclusion)) : null,
        f.decision === "refuse" ? el("p", "note", "本轮拒答。下方说明未经独立核实，不作为正式概率。") : null,
        el("p", "reason", show(f.reason)),
        f.display_note ? el("details", "references", el("summary", "", "单位勘误与冻结原文"),
          el("p", "", show(f.display_note)), el("p", "note", show(f.original_reason))) : null,
        changes.length ? el("div", "", el("h4", "", "本轮变化"), el("ul", "", changes)) : null,
        facts(fields),
        pairs.length ? table("同轮预测方法", columns,
          pairs.map(([name, p]) => [label(arms, name), percent(p), ...(methods ? [show(f.versions[name])] : [])])) :
          el("p", "note", "本轮没有返回可比方法。"),
        references(f.evidence_ids, byId, f.cutoff, f.added_ids), replayInputs(q.id, f), quotesPanel(f.market, byId),
        !f.market && f.quote_issue?.evidence_id ? references([f.quote_issue.evidence_id], byId) : null));
    if (index === 0) entry.open = true;
    feed.append(entry);
  }
  return el("section", "detail-panel", el("h3", "", "预测时间线"), historyPlot(forecasts.filter(f => !f.exclusion)),
    el("p", "note", "从新到旧排列，变动以百分点计。展开各次记录可核对当时的信息与依据。"), feed);
}

function situation(s) {
  if (!isObject(s) || ![s.h, s.yes_if_h, s.yes_other].every(validRate)) return null;
  return el("div", "scenario", el("p", "note", "以下是研究时记录的条件概率，单独用于情景对照。"),
    facts([["假设成立概率", percent(s.h)], ["成立时目标概率", percent(s.yes_if_h)],
      ["不成立时目标概率", percent(s.yes_other)]], "stats"),
    s.unknown ? facts([["关键未知量", s.unknown]]) : null);
}

function contextPanel(q, byId) {
  const hypotheses = rows(q.hypotheses).map((h) => el("article", "entry",
    el("div", "entry-head", badge(h.status, { ...statuses, open: "待验证" }),
      el("strong", "", show(h.title)), h.created_at ? time(h.created_at) : null),
    facts([["证伪条件", show(h.falsifier)]]), situation(h.scenario),
    h.verification ? el("div", "", el("p", "note", "独立核验 · ", time(h.verification.created_at, true)),
      el("p", "", show(h.verification.reason)), references(h.verification.evidence_ids, byId)) : null));
  const studies = rows(q.research).map((s) => {
    const claims = rows(s.record?.claims).map((c) => {
      const doc = byId.get(c.evidence_id);
      const stance = c.kind === "observations" ? "引用观测" :
        label({support: "历史命中", against: "历史反例", context: "背景"}, c.stance);
      return el("li", "", el("span", "badge", stance), show(c.statement),
        el("div", "", doc ? source(doc.url, doc.title) : "证据编号 " + show(c.evidence_id)));
    });
    return el("details", "references", el("summary", "", time(s.finished_at, true), " ", label(kindLabels, s.decision)),
      s.decision === "refuse" ? el("p", "note", "拒答说明中的判断未经独立核实。") : null,
      el("p", "", show(s.reason)),
      s.record?.grounding ? el("p", "note", "按本轮实际读取的资料核对。历史命中和反例均不代表未来结果。") : null,
      list(s.record?.warnings).map(w => el("p", "note", show(w))),
      claims.length ? el("ul", "claims", claims) : null);
  });
  const relationships = rows(q.relationships).map((r) => {
    const event = rows(snapshot?.events).find((e) => e.id === r.target);
    const type = label({ fact: "已确认事实", correlation: "统计相关", hypothesis: "待验证假设" }, r.kind);
    const direction = r.kind === "correlation" || r.kind === "fact" ? "关联" :
      r.direction === "upstream" ? "上游" : r.direction === "downstream" ? "下游" : "";
    return el("article", "entry", el("div", "entry-head", el("span", "badge", type),
      direction, el("strong", "", event?.title || show(r.target))),
      facts([["关联依据", show(r.basis)], ["失效条件", show(r.invalidation)]]),
      r.scope?.valid_until ? el("p", "note", "样本从 ", time(r.scope.starts_at, true),
        " 至 ", time(r.scope.ends_at, true), "，有效至 ", time(r.scope.valid_until, true)) :
        r.scope ? el("p", "note", "联动截至 ", time(r.scope.ends_at, true)) : null,
      r.evidence_id ? references(list(r.evidence_ids).length ? r.evidence_ids : [r.evidence_id], byId) : null);
  });
  const events = rows(q.timeline).sort((a, b) => (instant(b.at) ?? -Infinity) - (instant(a.at) ?? -Infinity))
    .map((item) => el("li", "", el("div", "entry-head", el("strong", "", label(kindLabels, item.kind)), time(item.at, true)),
      el("p", "", show(item.detail))));
  return el("div", "detail-panel", el("h3", "", "研究假设"),
    hypotheses.length ? hypotheses : el("p", "note", "尚未记录可证伪的假设。"),
    studies.length ? el("section", "", el("h3", "", "研究记录与正反论据"), studies) : null,
    el("h3", "", "事件关联"), relationships.length ? relationships : el("p", "note", "尚未记录关联事件。"),
    el("h3", "", "事件时间线"), events.length ? el("ol", "timeline", events) : el("p", "note", "尚无事件动态。"));
}

function rulePanel(q, byId) {
  const resolution = isObject(q.resolution) ? q.resolution : {};
  const status = resolution.status ?? q.status;
  const outcome = resolution.outcome;
  const verified = status === "verified" && q.status === "verified";
  const result = !verified ? "未形成正式真值" : outcome === true || outcome === 1 ? "是" :
    outcome === false || outcome === 0 ? "否" : "缺少有效结果";
  const fields = {
    subject: "事件主体", claim: "待核验主张", metric: "指标", measurement: "判定口径", operator: "比较方式",
    threshold: "阈值", unit: "单位", precision: "小数位数", window_start: "窗口起点", window_end: "窗口终点",
    timezone: "规则时区", period: "观察期", source: "官方来源", exceptions: "例外条件", region: "区域",
    delay_policy: "延迟处理", cancel_policy: "取消处理", revision_policy: "修订口径", version: "版本",
    event_id: "事件编号", exclusive_group: "互斥组", implies: "蕴含规则",
  };
  const values = {
    ge: "大于或等于", gt: "大于", le: "小于或等于", lt: "小于", eq: "等于", occurs: "发生",
    first_release: "首次公布", close: "收盘价", touch: "盘中触及", settlement: "结算价",
    event: "事件发生", value: "观测值", wait: "等待", review: "人工复核", void: "作废",
    final: "最终版本", exact: "指定版本", global: "全球",
  };
  function field(key, value) {
    if (key === "source" && typeof value === "string") return source(value, value);
    if (["window_start", "window_end"].includes(key)) return time(value, true);
    if (["measurement", "operator", "delay_policy", "cancel_policy", "revision_policy", "region"].includes(key)) {
      return label(values, value);
    }
    if (Array.isArray(value)) return value.length ? value.map(show).join("、") : "无";
    return show(value);
  }
  const rule = isObject(q.rule) ? q.rule : {};
  const keys = [...new Set([...Object.keys(fields), ...Object.keys(rule)])].filter((key) => has(rule, key));
  const resultFields = [["判定状态", badge(status)], ["核验结果", result], ["理由", show(resolution.reason)]];
  if (resolution.verified_at) resultFields.push(["核验时间", time(resolution.verified_at, true)]);
  const registration = q.registration;
  const plan = registration?.plan;
  const protocol = isObject(plan) ? el("details", "references", el("summary", "", "评测预登记"),
    facts([["协议", show(registration.protocol)], ["登记时间", time(registration.registered_at, true)],
      ["主要指标", show(plan.primary_metric)], ["主提前量", label(horizons, plan.horizon)],
      ["主要对照", label(arms, plan.reference)], ["最低独立事件数", count(plan.min_events)],
      ["最低改善值", fmt(plan.min_gain)], ["最低覆盖率", percent(plan.min_coverage)],
      ["替代概率", percent(plan.fallback)]])) : null;
  return el("div", "detail-panel", el("h3", "", "独立揭晓"),
    facts(resultFields), references(resolution.evidence_ids, byId), protocol,
    el("h3", "", q.cohort === "legacy" ? "旧协议判据" : "冻结判定规则"),
    keys.length ? facts(keys.map((key) => [label(fields, key), field(key, rule[key])])) : el("p", "note", "尚未返回判定规则。"));
}

function archivePanel(q) {
  const a = q.archive_case;
  if (!a?.available || a.eligible_v2 !== false || !isObject(a.scores)) {
    return blank("旧批次不可核对", "找不到原导入批次或原件未通过检查，暂不展示旧标签和分数。");
  }
  const answer = v => v === true ? "是" : v === false ? "否" : "未确认";
  const basis = label({ llm:"模型判定", llm_fallback:"模型兜底", pending:"未判定", missing:"来源缺失",
    legacy_gamma:"旧合约解析", quote:"旧报价", manual_or_other:"人工或其他旧途径" }, a.basis);
  const m = a.polymarket;
  const scores = a.scores;
  const history = { imported:"导入旧题", created:"旧题创建", opens:"窗口开始", closes:"窗口结束",
    legacy_resolved:"旧标签写入", prediction:"旧版签发", audit:"归档审计", pm_end:"原合约截止",
    pm_closed:"合约关闭", pm_settled:"合约结算", gamma_received:"取得市场状态",
    data_received:"取得结算记录", clob_received:"取得合约核对记录" };
  return el("div", "detail-panel", el("h3", "", "导入时的旧记录"),
    facts([["旧标签", answer(a.legacy_outcome)], ["原判定来源", basis],
      ...(m ? [["合约编号", show(m.market_id)], ["市场结算", answer(m.market_outcome)],
        ["结算核对", label({ match:"相符", mismatch:"与旧标签相反",
          unverified:"无法核实", previously_unresolved:"原题无标签" }, m.comparison)]] : [])]),
    m?.comparison === "mismatch" ? el("p", "advisory", "合约结算与旧标签相反。须核对原判据和有效时间，不能用市场结果替换正式真值。") : null,
    list(a.flags).includes("no_logged_citations") ? el("p", "advisory",
      "旧判定日志未记录引文，无法从该日志还原判定证据。") : null,
    el("h3", "", "旧分数复算"),
    el("p", "note", "以原标签重算 Brier，保留原分数。共 ", count(scores.prediction_count),
      " 条预测，已存 ", count(scores.stored_score_count), " 个分数，不符 ", count(scores.mismatch_count),
      " 个，无法复算 ", count(scores.uncheckable_count), " 个。", scores.truncated ? "下表只列出前五条，差异优先。" : ""),
    rows(scores.samples).length ? table("旧预测与复算", ["原编号", "概率", "原 Brier", "复算", "核对"],
      rows(scores.samples).map(r => [show(r.prediction_id), percent(r.legacy_probability),
        fmt(r.legacy_brier, 6), fmt(r.recomputed_brier, 6),
        label({match:"相符", mismatch:"不符", no_stored_score:"未计分", missing_outcome:"缺旧标签",
          invalid_score:"得分异常", invalid_probability:"概率异常"}, r.check)])) : null,
    el("details", "references", el("summary", "", "旧档时间线和批次标识"),
      rows(a.timeline).map(r => el("p", "", label(history, r.kind), "　", time(r.at, true))),
      facts([["审计批次", show(a.run_id)],["原库 SHA-256",show(a.source_sha256)]])));
}

function questionDetail(q) {
  const evidence = rows(q.evidence);
  const byId = new Map(evidence.map((e) => [e.id, e]));
  const forecasts = rows(q.forecasts);
  const latest = forecasts.find((f) => validRate(f.probability));
  const historical = q.cohort === "legacy";
  const context = el("div", "entry-head", q.domain ? domainMark(q.domain) : null, badge(q.status, states),
    el("span", "", historical ? "旧协议归档" : label(cohorts, q.cohort)), el("span", "", "截止 ", time(q.deadline), " UTC"));
  const interruption = ["refuse", "failed", "defer"].includes(q.decision);
  const summary = el("div", "detail-summary", context,
    historical ? el("p", "advisory", "仅供旧协议复核，不计入前瞻战绩。") :
    el("div", "latest", el("span", "", latest ? forecastKind({ ...latest, cohort: q.cohort }) : "暂无预测"),
      el("strong", "", percent(latest?.probability)), latest ? change(latest) : null),
    interruption ? el("p", "advisory", "最近研究" + label(kindLabels, q.decision) + "。",
      q.research_reason || q.reason || "", latest ? "显示的是此前的正式预测。" : "") : null,
    el("small", "", "问题编号 ", q.id));
  const nav = el("div", "subnav");
  nav.setAttribute("role", "group");
  nav.setAttribute("aria-label", "问题详情视图");
  const body = el("div");
  const sections = [
    [historical ? "旧档核查" : "预测记录", () => historical ? archivePanel(q) : forecastsPanel(forecasts, byId, q)],
    [`原始证据 (${evidence.length})`, () => evidence.length ?
      el("section", "detail-panel", el("h3", "", "全部证据"), el("p", "note", "包括其他轮次与揭晓资料。单次预测的引用见对应预测记录。"),
        evidence.map((e) => evidenceCard(e))) : blank("暂无证据", "此问题尚未返回可追溯的来源。")],
    ["假设与关联", () => contextPanel(q, byId)],
    ["规则与揭晓", () => rulePanel(q, byId)],
  ];
  function select(index) {
    for (const [i, item] of [...nav.children].entries()) item.setAttribute("aria-pressed", String(i === index));
    body.replaceChildren(sections[index][1]());
  }
  sections.forEach(([title], index) => nav.append(button("", () => select(index), title)));
  select(!historical && q.status === "review" ? 3 : 0);
  return el("div", "", summary, nav, body);
}

async function openQuestion(id) {
  detailRequest?.abort();
  const controller = new AbortController();
  detailRequest = controller;
  const title = $("#detail-title");
  title.textContent = "预测详情";
  record.replaceChildren(el("p", "loading", "正在读取预测与证据…"));
  record.setAttribute("aria-busy", "true");
  if (!detail.open) detail.showModal();
  title.focus();
  detail.scrollTop = 0;
  try {
    const q = await read("/api/v2/questions/" + encodeURIComponent(id), controller);
    if (controller !== detailRequest || !detail.open) return;
    if (!records(q, ["forecasts", "evidence", "relationships", "hypotheses", "timeline"]) || q.id !== id) throw new SyntaxError();
    const body = questionDetail(q);
    title.textContent = q.title || q.id;
    record.replaceChildren(body);
  } catch (error) {
    if (controller === detailRequest && detail.open) record.replaceChildren(failure(error, () => openQuestion(id)));
  } finally {
    if (controller === detailRequest) record.removeAttribute("aria-busy");
  }
}

function theme(value) {
  const dark = value === "dark";
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  $('meta[name="theme-color"]').content = dark ? "#101b2e" : "#f3f6fb";
  const toggle = $("#theme");
  toggle.replaceChildren(icon(dark ? "sun" : "moon"));
  toggle.title = dark ? "切换到浅色主题" : "切换到深色主题";
  toggle.setAttribute("aria-label", toggle.title);
}

let preferred;
try { preferred = localStorage.getItem("foresight-theme"); } catch { /* 隐私模式仍可切换 */ }
theme(preferred || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));
$("#theme").addEventListener("click", () => {
  theme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
  try { localStorage.setItem("foresight-theme", document.documentElement.dataset.theme); } catch { /* 仅本次生效 */ }
});
for (const a of document.querySelectorAll("#pages a")) a.prepend(icon(a.hash.slice(1)));
$("#legacy").prepend(icon("archive"));
$("#close").append(icon("close"));
$("#close").addEventListener("click", () => detail.close());
detail.addEventListener("click", (event) => {
  if (event.target === detail) detail.close();
});
detail.addEventListener("close", () => {
  if (detail.open) return;
  detailRequest?.abort();
  detailRequest = null;
  record.replaceChildren();
});
app.tabIndex = -1;
$(".skip").addEventListener("click", (event) => {
  event.preventDefault();
  app.focus();
});
window.addEventListener("hashchange", route);
route();
