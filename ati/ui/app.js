"use strict";

const strategies = {
  TR: "趋势回调恢复",
  BR: "平台整理突破",
  OR: "恐慌性超跌修复",
  DV: "多指标与量能底背离",
};

const statusText = {
  NO_RUN: "今日尚未运行",
  BLOCKED: "行情不足，暂停推荐",
  NO_CANDIDATE: "今日暂无推荐",
  DISABLED: "策略已停用",
  PAUSED: "暂停推荐",
  OBSERVE: "暂停推荐",
  ERROR: "暂时无法读取数据",
};

const dateTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "long", day: "numeric",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function strategyCard(id, strategy) {
  const card = element("article", null, "strategy card");
  const header = element("header", null, "strategy-heading");
  header.append(element("span", id, `tag tag-${id}`), element("h2", strategies[id]));
  card.append(header);

  const candidates = strategy.candidates?.slice(0, 3) || [];
  if (strategy.status !== "VALID" || !candidates.length) {
    const message = statusText[strategy.status] || statusText.NO_CANDIDATE;
    const state = strategy.status === "BLOCKED" ? "state blocked" : "state";
    card.append(element("p", message, state));
    return card;
  }

  const list = element("ul", null, "candidate-list");
  for (const candidate of candidates) {
    const row = element("li");
    const security = element("div", null, "security");
    security.append(element("strong", candidate.name || candidate.security_id));
    if (candidate.name && candidate.name !== candidate.security_id) {
      security.append(element("span", candidate.security_id, "code"));
    }
    row.append(security);
    if (candidate.reason) row.append(element("p", candidate.reason, "reason"));
    list.append(row);
  }
  card.append(list);
  return card;
}

function renderWatchlist(rows) {
  const content = document.querySelector("#watch-content");
  document.querySelector("#watch-count").textContent = rows
    ? `共 ${rows.length} 只证券` : statusText.ERROR;
  if (!rows?.length) {
    content.replaceChildren(element("p", rows ? "暂无观察证券" : "请稍后重试", "card empty"));
    return;
  }
  const wrap = element("div", null, "card table-wrap");
  wrap.tabIndex = 0;
  wrap.setAttribute("role", "region");
  wrap.setAttribute("aria-label", "观察证券列表");
  const table = element("table");
  const head = element("thead");
  const labels = element("tr");
  for (const label of ["证券", "策略", "首次入选", "最近入选", "到期日期"]) {
    const th = element("th", label);
    th.scope = "col";
    labels.append(th);
  }
  head.append(labels);
  const body = element("tbody");
  for (const item of rows) {
    const row = element("tr");
    const security = element("td", null, "watch-security");
    security.append(element("strong", item.name || item.security_id), element("span", item.security_id, "code"));
    const tags = element("td");
    for (const id of item.strategy_ids) {
      const tag = element("span", id, `tag tag-${id}`);
      tag.title = strategies[id] || id;
      tags.append(tag);
    }
    row.append(security, tags);
    for (const date of [item.first_seen, item.last_seen, item.expires_on]) {
      row.append(element("td", date?.slice(0, 10) || "—", "date"));
    }
    body.append(row);
  }
  table.append(head, body);
  wrap.append(table);
  content.replaceChildren(wrap);
}

function render(payload) {
  document.querySelector("#mode").hidden = payload.mode !== "demo";
  const cutoff = new Date(payload.cutoff);
  const timestamp = payload.cutoff && Number.isFinite(cutoff.getTime())
    ? `数据时间 ${dateTime.format(cutoff)} · 北京时间` : "";
  const message = payload.status === "VALID" ? "" : statusText[payload.status];
  document.querySelector("#updated").textContent = [timestamp, message].filter(Boolean).join(" · ");
  const cards = Object.keys(strategies).map(id => strategyCard(id,
    payload.strategies?.[id] || {status: payload.status}));
  document.querySelector("#strategies").replaceChildren(...cards);
  renderWatchlist(payload.watchlist);
}

async function loadDashboard() {
  const refresh = document.querySelector("#refresh");
  refresh.disabled = true;
  try {
    const response = await fetch("/api/dashboard", {cache: "no-store"});
    if (!response.ok) throw new Error("dashboard unavailable");
    render(await response.json());
  } catch {
    render({status: "ERROR"});
  } finally {
    refresh.disabled = false;
  }
}

function showView() {
  const active = location.hash === "#watchlist" ? "watchlist" : "today";
  for (const link of document.querySelectorAll("nav a")) {
    const selected = link.hash === `#${active}`;
    document.querySelector(link.hash).hidden = !selected;
    if (selected) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

window.addEventListener("hashchange", showView);
document.querySelector("#refresh").addEventListener("click", loadDashboard);
showView();
loadDashboard();
