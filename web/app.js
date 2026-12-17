// Mackie web app. Talks to the API on Railway through /api (Vercel forwards it; see vercel.json).
const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const cap = v => { const s = String(v ?? ""); return s.charAt(0).toUpperCase() + s.slice(1); };
const pct = (v, d = 1) => v == null || isNaN(v) ? "-" : `${v > 0 ? "+" : ""}${(v * 100).toFixed(d)}%`;
const pctPlain = (v, d = 0) => v == null || isNaN(v) ? "-" : `${(v * 100).toFixed(d)}%`;
const money = v => v == null || isNaN(v) ? "-" : `${v < 0 ? "-" : ""}$${Math.abs(v).toLocaleString(undefined, {maximumFractionDigits: 0})}`;
const num = (v, d = 2) => v == null || isNaN(v) ? "-" : Number(v).toFixed(d);
const tone = v => v == null ? "" : v < 0 ? "r" : "g";
const info = tip => `<span class="info" data-tip="${esc(tip)}">i</span>`;

const state = {period: "1M", sel: null, strategies: null, adays: 1, afilter: "All", rkind: "all", rstatus: "all", rsort: "validation", rsel: null, rshown: 50};

// API

function token() { try { return localStorage.getItem("mackie-token") || ""; } catch (e) { return ""; } }

async function api(path, opts = {}) {
  const res = await fetch("/api" + path, {...opts, headers: {"Content-Type": "application/json", Authorization: `Bearer ${token()}`, ...(opts.headers || {})},
                                          body: opts.body && typeof opts.body !== "string" ? JSON.stringify(opts.body) : opts.body});
  if (res.status === 401 && path !== "/login") { showLogin(); throw new Error("Please log in."); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : Array.isArray(data.detail) ? data.detail.map(d => d.msg).join("; ") : `Error ${res.status}`);
  return data;
}

async function waitJob(id, onEvent) {
  let seen = 0;
  for (;;) {
    const j = await api(`/jobs/${id}`);
    j.events.slice(seen).forEach(onEvent || (() => {}));
    seen = j.events.length;
    if (j.status === "done") return j.result;
    if (j.status === "failed") throw new Error(j.error || "Something went wrong.");
    await new Promise(r => setTimeout(r, 1000));
  }
}

function toast(msg) {
  $$(".toast").forEach(x => x.remove());
  const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.appendChild(t);
  setTimeout(() => t.remove(), 3500);
}

function showLogin() {
  if ($(".login")) return;
  const el = document.createElement("div"); el.className = "login";
  el.innerHTML = `<form class="card"><div class="brand" style="padding:0"><div class="logo">M</div>Mackie</div>
    <div class="label">Password</div><input type="password" id="pw" autofocus><div id="pwerr"></div><button class="btn primary">Log in</button></form>`;
  document.body.appendChild(el);
  el.querySelector("form").onsubmit = async e => {
    e.preventDefault();
    try {
      const {token: t} = await api("/login", {method: "POST", body: {password: $("#pw").value}});
      try { localStorage.setItem("mackie-token", t); } catch (err) {}
      el.remove(); route();
    } catch (err) { $("#pwerr").innerHTML = `<div class="err">${esc(err.message)}</div>`; }
  };
}

// Small pieces

function chart(lines, {height = 200, shadeFrom = null} = {}) {
  // lines: [{points: [[label, value], ...], color, dashed}]
  const all = lines.flatMap(l => l.points.map(p => p[1])).filter(v => v != null);
  if (!all.length) return `<div class="empty">Not enough data for a chart yet.</div>`;
  const lo = Math.min(...all), hi = Math.max(...all), span = hi - lo || 1;
  const n = Math.max(...lines.map(l => l.points.length)) - 1 || 1;
  const pts = l => l.points.map((p, i) => p[1] == null ? null : `${(i / n * 1000).toFixed(1)},${(196 - (p[1] - lo) / span * 192).toFixed(1)}`).filter(Boolean).join(" ");
  let shade = "";
  if (shadeFrom) {
    const ref = lines[0].points, i = ref.findIndex(p => p[0] >= shadeFrom);
    if (i >= 0) shade = `<rect x="${i / n * 1000}" y="0" width="${1000 - i / n * 1000}" height="200" fill="var(--soft)"/><text x="${i / n * 1000 + 8}" y="16" fill="var(--muted)" font-size="12">exam</text>`;
  }
  return `<svg viewBox="0 0 1000 200" preserveAspectRatio="none" style="width:100%;height:${height}px">${shade}
    <g stroke="var(--line)"><line x1="0" y1="1" x2="1000" y2="1"/><line x1="0" y1="67" x2="1000" y2="67"/><line x1="0" y1="133" x2="1000" y2="133"/><line x1="0" y1="199" x2="1000" y2="199"/></g>
    ${lines.map(l => `<polyline fill="none" stroke="${l.color}" stroke-width="${l.dashed ? 2 : 3}" ${l.dashed ? 'stroke-dasharray="6 6"' : ""} vector-effect="non-scaling-stroke" points="${pts(l)}"/>`).join("")}</svg>`;
}

function md(text) {
  const lines = esc(text).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>").split("\n");
  let out = "", list = false;
  for (const line of lines) {
    const item = line.match(/^\s*[-*] (.*)/);
    if (item) { if (!list) { out += "<ul>"; list = true; } out += `<li>${item[1]}</li>`; continue; }
    if (list) { out += "</ul>"; list = false; }
    if (line.trim()) out += `<p>${line}</p>`;
  }
  return out + (list ? "</ul>" : "");
}

const statusPill = s => `<span class="pill ${esc(s[1])}" title="${esc(s[2] || "")}">${esc(s[0])}</span>`;

// Home

// Where the money comes from: the account against SPY, split into the Claude desk and each approved strategy
function moneyCard(m) {
  if (!m || m.error || !m.periods) return "";
  const P = [["today", "Today"], ["month", "This month"], ["start", "Since start"]];
  const cell = v => `<td class="${tone(v)}" style="text-align:right;white-space:nowrap">${v == null ? "-" : `${v > 0 ? "+" : ""}${money(v)}`}</td>`;
  const head = P.map(([, l]) => `<th style="text-align:right">${l}</th>`).join("");
  const acct = `<tr><td><b>Account</b></td>${P.map(([k]) => `<td style="text-align:right;white-space:nowrap"><b class="${tone(m.periods[k].account_pct)}">${pct(m.periods[k].account_pct, 2)}</b></td>`).join("")}<td></td></tr>
    <tr><td class="m">S&amp;P 500</td>${P.map(([k]) => `<td class="m" style="text-align:right">${pct(m.periods[k].spy_pct, 2)}</td>`).join("")}<td></td></tr>`;
  const fills = f => f ? `${f.fills} fill${f.fills === 1 ? "" : "s"}, ${num(f.avg_slippage_bps, 1)} bp vs backtest` : "";
  const rows = m.rows.map(r => `<tr><td><div style="font-weight:500">${esc(r.name)}</div>${r.key !== "claude" && r.reason ? `<div class="m wrap" style="font-size:12px">${esc(r.reason)}</div>` : ""}${r.fills ? `<div class="m" style="font-size:12px">${esc(fills(r.fills))}</div>` : ""}</td>
      ${P.map(([k]) => cell(r[k])).join("")}<td class="m" style="text-align:right;white-space:nowrap">${pctPlain(r.share)}</td></tr>`).join("");
  const sleeve = m.sleeve && m.sleeve.share > 0 ? `Approved strategies trade ${pctPlain(m.sleeve.share)} of the account (worth ${money(m.sleeve.equity)} now)${m.sleeve.cash_weight ? `, ${pctPlain(m.sleeve.cash_weight)} of it kept in cash` : ""}.` : "No strategy is approved yet, so the Claude desk trades the whole account.";
  return `<div class="card"><h3 style="margin-bottom:4px">Where the money comes from ${info("Dollars made or lost by each part of the account. Approved strategies are tracked in their own ledger; the Claude desk is everything else. The last column is each part's share of the account.")}</h3>
    <div class="m" style="font-size:13px;margin-bottom:8px">${esc(sleeve)}</div>
    <div style="overflow-x:auto"><table class="tbl" style="width:100%;border-collapse:collapse;font-size:14px"><thead><tr><th style="text-align:left"></th>${head}<th style="text-align:right">Share</th></tr></thead>
    <tbody>${acct}${rows}</tbody></table></div></div>`;
}

// System health and Risk right now (/api/status). They load on their own, so a slow answer from Alpaca never holds up
// the rest of Home, and are kept for half a minute, so changing the chart's period doesn't ask again.
async function loadStatus() {
  if (state.status && Date.now() - state.statusAt < 30e3) return state.status;
  try { state.status = await api("/status"); state.statusAt = Date.now(); return state.status; }
  catch (err) { if (/log in/i.test(err.message)) throw err; return {health: {error: err.message}, risk: {error: err.message}}; }
}
const statusSlot = (id, title) => `<div id="${id}"><div class="card"><h3 style="margin-bottom:4px">${title}</h3><div class="loading">Loading...</div></div></div>`;
function fillStatus() {
  loadStatus().then(st => {
    if ($("#home-health")) $("#home-health").innerHTML = healthCard(st.health);
    if ($("#home-risk")) $("#home-risk").innerHTML = riskCard(st.risk);
  }).catch(() => {});
}
const TONE = {ok: "g", warn: "a", bad: "r", idle: "m"};
const HEALTH_PILL = {ok: "OK", warn: "Check", bad: "Problem", idle: "Not yet"};
function healthCard(h) {
  const tip = "The same checks that send you the Telegram alarms, so the two always agree. Green: working. Amber: worth a look. Red: needs you.";
  if (!h || h.error || !h.rows) return `<div class="card"><h3 style="margin-bottom:4px">System health</h3><div class="empty">Not available right now${h && h.error ? ` (${esc(h.error)})` : ""}. The rest of the page still works.</div></div>`;
  const bad = h.rows.filter(r => r.state === "bad").length, warn = h.rows.filter(r => r.state === "warn").length;
  const overall = bad ? ["r", `${bad} problem${bad > 1 ? "s" : ""}`] : warn ? ["a", `${warn} to check`] : ["g", "All running"];
  return `<div class="card"><div style="display:flex;align-items:center;gap:8px;margin-bottom:12px"><h3 style="flex:1">System health ${info(tip)}</h3><span class="pill ${overall[0]}">${overall[1]}</span></div>
    <div class="hlist">${h.rows.map(r => `<div class="hrow ${esc(r.state)}"><b>${esc(r.label)}</b><div class="desc wrap">${esc(r.text)}</div><span class="pill ${TONE[r.state] || "m"}">${HEALTH_PILL[r.state] || ""}</span></div>`).join("")}</div></div>`;
}
function riskCard(r) {
  const tip = "How close the account is to the limits in Settings, measured the same way as the code that enforces them. Green: plenty of room. Amber: close. Red: at or over the limit.";
  if (!r || r.error || !r.lines) return `<div class="card"><h3 style="margin-bottom:4px">Risk right now</h3><div class="empty">Not available right now${r && r.error ? ` (${esc(r.error)})` : ""}. The rest of the page still works.</div></div>`;
  const src = r.source || {};
  const from = src.from === "alpaca" ? "Live from Alpaca" : src.from === "saved" ? `Alpaca couldn't be reached: from the account value saved ${new Date(src.ts).toLocaleString([], {weekday: "short", hour: "2-digit", minute: "2-digit"})}` : "";
  const share = v => `${(v * 100).toFixed(1).replace(/\.0$/, "").replace(/^-0$/, "0")}%`;  // 0.545 -> 54.5%, 0.07 -> 7%
  const line = l => {
    const t = TONE[l.state] || "m";
    let figure = `<span class="m">Not available</span>`, width = 0, bar = t;
    if (l.key === "spy" && l.available) { figure = `${num(l.value)} <span class="m">SPY = 1</span>`; width = Math.min(1, Math.abs(l.value) / 1.5); bar = "ac"; }
    else if (l.key === "spy" && l.days_needed) { figure = `<span class="m">${l.days} of ${l.days_needed} days</span>`; width = l.days / l.days_needed; }
    else if (l.available) { figure = `<span class="${t === "g" ? "" : t}">${share(l.value)}</span> <span class="m">of ${share(l.limit)}</span>`; width = Math.min(1, l.used || 0); }
    return `<div class="rline"><div class="top"><b>${esc(l.label)}</b><span class="fig">${figure}</span></div>
      <div class="meter ${bar}"><i style="width:${(width * 100).toFixed(1)}%"></i></div><div class="desc wrap">${esc(l.text)}</div></div>`;
  };
  return `<div class="card"><div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px"><h3 style="flex:1;white-space:nowrap">Risk right now ${info(tip)}</h3>${from ? `<span class="m wrap" style="font-size:12px">${esc(from)}</span>` : ""}</div>
    ${r.halted ? `<div class="err" style="margin-bottom:12px">New trades are stopped: ${esc(r.halted)}. Open positions keep their stops and can still be closed.</div>` : ""}
    <div class="rgrid">${r.lines.map(line).join("")}</div></div>`;
}

async function renderHome() {
  const body = $("#home-body");
  const h = await api(`/home?period=${state.period}`);
  const hour = new Date().getHours();
  $("#greet").textContent = `Good ${hour < 12 ? "morning" : hour < 18 ? "afternoon" : "evening"}, Marco`;
  const trades = h.trades.length ? h.trades.map(t => `<div class="trade"><span class="tag ${t.side === "BUY" ? "g" : "r"}">${t.side}</span>
      <div style="flex:1;min-width:0"><div style="font-weight:500">${esc(t.what)}</div><div class="m" style="font-size:12px">${esc(t.bot)} · ${new Date(t.ts).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"})}</div></div>
      <b>${t.amount ? money(t.amount) : ""}</b></div>`).join("") : `<div class="empty">No trades yet.</div>`;
  const t = h.trader || {};
  const trader = `<div class="list-row"><div class="f"><div class="name">Claude</div><div class="desc">${t.share > 0 ? `Makes the trading decisions with ${pctPlain(t.share)} of the account` : "Overseer only: makes no trades (Settings > Who trades)"}</div></div>
      ${t.share > 0 ? statusPill(t.last ? ["Trading", "g", ""] : ["Starting", "a", "Claude starts at the next market open."]) : statusPill(["Not trading", "m", ""])}<div class="ret"><a href="#claude" class="ac" style="font-weight:600;font-size:13px;text-decoration:none">Open</a></div></div>`;
  const ask = t.waiting ? `<a href="#claude" class="card waiting" style="text-decoration:none;color:inherit;display:block"><b>Claude is waiting for you</b><div class="desc" style="margin-top:4px">${t.waiting} trade${t.waiting > 1 ? "s" : ""} to approve or decline. Tap to review.</div></a>` : "";
  const latest = t.last ? `<div class="card claude"><div class="ac" style="font-weight:600;font-size:13px">Claude's latest decision</div>
      <div class="bubble plain">${md(t.last.summary.slice(0, 600))}</div><a href="#claude" class="btn primary" style="display:inline-block;text-decoration:none">See all decisions</a></div>` : "";
  const claude = ask + (latest || (h.claude ? `<div class="card claude"><div class="ac" style="font-weight:600;font-size:13px">Claude's latest research notes</div>
      <p>${esc(h.claude)}</p><a href="#research" class="btn primary" style="display:inline-block;text-decoration:none">Open Research</a></div>` : ""));
  if (h.empty) {
    body.innerHTML = `${statusSlot("home-health", "System health")}<div class="card"><h3>No account history yet</h3><div class="empty">Once the worker has recorded the account, your account value and the S&amp;P comparison appear here.</div></div>
      ${statusSlot("home-risk", "Risk right now")}
      <div class="row"><div class="card" style="flex:1"><h3 style="margin-bottom:8px">Who's trading</h3>${trader}</div>${claude ? `<div class="col side">${claude}</div>` : ""}</div>`;
    fillStatus();
    return;
  }
  const diff = h.spy_value != null ? h.value - h.spy_value : null;
  const ahead = diff != null && diff >= 0;
  const curve = h.curve;
  body.innerHTML = `${statusSlot("home-health", "System health")}<div class="card col" style="gap:20px;padding:28px">
      <div class="row" style="gap:48px;align-items:flex-start;flex-wrap:wrap">
        <div><div class="label">Your portfolio</div><div class="big">${money(h.value)}</div><b class="${tone(h.change)}">${pct(h.change)} since ${new Date(h.since).toLocaleDateString([], {month: "short", day: "numeric"})}</b></div>
        <div><div class="label">S&amp;P 500 (same money) ${info("What your starting money would be worth if you had simply bought SPY at the start of this period.")}</div><div class="big">${money(h.spy_value)}</div><b class="m">${pct(h.spy_change)}</b></div>
        ${diff == null ? "" : `<div class="verdict" style="${ahead ? "" : "background:var(--red-bg);color:var(--red)"}"><b>${ahead ? "You're ahead" : "You're behind"}</b>${ahead ? "Beating" : "Trailing"} the S&amp;P by ${money(Math.abs(diff))} (${pctPlain(Math.abs(diff) / h.start, 1)})</div>`}
      </div>
      ${chart([{points: curve.map(c => [c[0], c[2]]), color: "var(--slate)", dashed: true}, {points: curve.map(c => [c[0], c[1]]), color: "var(--accent)"}])}
      <div class="legend"><span style="--c:var(--accent)">Your account</span><span style="--c:var(--slate)">S&amp;P 500</span></div>
    </div>
    <div class="stats">
      <div class="card stat"><div class="label">Today</div><div class="v ${tone(h.today_pl)}">${money(h.today_pl)}</div><div class="h">Profit or loss since yesterday's close</div></div>
      <div class="card stat"><div class="label">Trades today</div><div class="v">${h.trades_today}</div><div class="h">Placed by Claude</div></div>
      <div class="card stat"><div class="label">Open positions</div><div class="v">${h.open_positions}</div><div class="h">Holdings right now</div></div>
      <div class="card stat"><div class="label">Risk used ${info("How much of today's loss limit (in Settings) has been used up. At 100% new trades stop for the day.")}</div><div class="v">${pctPlain(h.risk_used)}</div><div class="h">Of your daily loss limit</div></div>
    </div>
    ${statusSlot("home-risk", "Risk right now")}
    ${moneyCard(h.money)}
    <div class="row">
      <div class="card" style="flex:1;min-width:0"><div style="display:flex;align-items:center;margin-bottom:8px"><h3 style="flex:1">Who's trading</h3><a href="#strategies" class="ac" style="font-weight:600;font-size:13px;text-decoration:none">Strategies</a></div>${trader}</div>
      <div class="col side"><div class="card"><h3 style="margin-bottom:8px">${h.trades_are_today ? "Today's trades" : "Latest trades"}</h3>${trades}</div>${claude}</div>
    </div>`;
  fillStatus();
}

// Strategies

async function loadStrategies() { state.strategies = await api("/strategies"); return state.strategies; }

async function renderStrategies() {
  const s = await loadStrategies();
  if (!state.sel || !s.paper.some(p => p.id === state.sel.id)) state.sel = s.paper[0] ? {kind: "paper", id: s.paper[0].id} : null;
  drawStrategies();
}

const P_PILL = {paper: ["m", "On paper"], awaiting: ["a", "Ready for you"], graduated: ["g", "Approved"], retired: ["r", "Retired"], declined: ["r", "Declined"]};
function drawStrategies() {
  const s = state.strategies;
  const isSel = (kind, id) => state.sel && state.sel.kind === kind && state.sel.id === id;
  const paperCards = s.paper.map(p => `<div class="card scard ${isSel("paper", p.id) ? "sel" : ""}" data-paper="${p.id}">
      <div style="display:flex;align-items:flex-start;gap:8px;flex-wrap:wrap"><span class="name wrap" style="font-size:16px;font-weight:700;flex:1;min-width:0">${esc(p.title)}</span><span class="pill ac">${p.kind === "day" ? "Day trade" : "Swing"}</span>${P_PILL[p.status] ? `<span class="pill ${P_PILL[p.status][0]}">${P_PILL[p.status][1]}</span>` : ""}</div>
      <div class="desc wrap" style="margin:0">Trades ${p.plain.markets.map(m => `<b>${esc(m.ticker)}</b>`).join(", ") || "-"}. ${esc(p.plain.buy.split(". ")[0].replace(/\.$/, ""))}.</div>
      ${p.plain.warning ? `<div class="hint" style="color:var(--amber, #b45309)">${esc(p.plain.warning)}</div>` : ""}
      ${p.research.prop_size != null ? `<div class="hint wrap">On a prop account: run it at ${Math.round(p.research.prop_size * 100)}% size ${info("The largest size that kept its worst day and worst drop, in every tested year, inside 80% of a prop firm's 5% daily and 10% total loss limits.")}</div>` : ""}
      <div class="metrics"><div><div class="k">On paper ${info("Growth since it started paper trading, against SPY over the same days.")}</div><div class="v ${tone(p.growth)}">${pct(p.growth)}</div><div class="m" style="font-size:12px">SPY ${pct(p.spy_growth)}</div></div>
        <div><div class="k">Time on paper ${info("It needs this long, and enough trades, before you're asked to approve it.")}</div><div class="v">${p.months} of ${p.months_needed} mo</div><div class="m" style="font-size:12px">${p.trades} of ${p.trades_needed} trades</div></div>
        <div><div class="k">Test Sharpe ${info("Return above cash per unit of risk in the 2013-2019 test years (day trades: 2022-2023). Higher is better; compare with SPY.")}</div><div class="v">${num(p.research.sharpe)}</div><div class="m" style="font-size:12px">SPY ${num(p.research.spy_sharpe)}</div></div></div></div>`).join("");
  $("#slist").innerHTML = paperCards || `<div class="card"><div class="empty">No strategy is on the paper desk yet. Strategies land here once they pass every research test.</div></div>`;
  drawPanel();
}

function drawPanel() {
  const s = state.strategies, sel = state.sel, panel = $("#spanel");
  const p = sel && s.paper.find(x => x.id === sel.id);
  panel.style.display = p ? "" : "none";
  if (p) {
    const x = p.plain, r = p.research;
    const row = (label, text) => text ? `<div class="what wrap"><div class="m" style="font-size:12px;font-weight:600;margin-bottom:4px">${label}</div>${esc(text)}</div>` : "";
    const yr = v => v == null ? "-" : `${pct(v)} a year`;
    $("#spanel").innerHTML = `<div><h3 class="wrap" style="font-size:18px">${esc(p.title)}</h3><div class="m" style="font-size:13px;margin-top:4px">${p.kind === "day" ? "Day trade" : "Swing strategy"} on the paper desk since ${esc(p.started)}, run exactly as coded.</div></div>
      ${p.idea ? row("The idea", p.idea) : ""}
      <div class="what wrap"><div class="m" style="font-size:12px;font-weight:600;margin-bottom:4px">What it trades</div>${x.markets.map(m => `<div><b>${esc(m.ticker)}</b>: ${esc(m.name)}</div>`).join("")}</div>
      ${row("When it buys", x.buy)}${row("When it sells", x.sell)}${row("How much it puts in", x.size)}${row("Idle money", x.cash)}${row("How often", `${x.when} ${x.direction}`)}
      ${x.warning ? `<div class="hint wrap" style="color:var(--amber, #b45309)">${esc(x.warning)}</div>` : ""}
      <div class="what wrap"><div class="m" style="font-size:12px;font-weight:600;margin-bottom:4px">How it scored</div>
        Test years: ${yr(r.growth)} vs SPY ${yr(r.spy_growth)}${r.cash_growth != null ? ` and cash ${yr(r.cash_growth)}` : ""}; Sharpe ${num(r.sharpe)} vs SPY ${num(r.spy_sharpe)}.<br>
        ${r.locked_note ? esc(r.locked_note) : `Locked test (${p.kind === "day" ? "2024" : "2020"} on): ${yr(r.holdout_growth)} vs SPY ${yr(r.holdout_spy_growth)}; Sharpe ${num(r.holdout_sharpe)} vs SPY ${num(r.holdout_spy_sharpe)}.`}<br>
        On paper: ${pct(p.growth)} vs SPY ${pct(p.spy_growth)}${p.band ? `; the backtest expected ${pct(p.band.low)} to ${pct(p.band.high)} by now` : ""}.</div>
      ${r.factors ? row("Skill or factor bet", r.factors) : ""}
      ${p.status === "graduated" ? `<div class="what wrap"><div class="m" style="font-size:12px;font-weight:600;margin-bottom:4px">Trading the account</div>
        ${p.kind === "day" ? "Day strategies don't trade the account yet; this one keeps running on paper." : `Share of the strategy money: ${p.allocation == null ? "worked out tonight" : pctPlain(p.allocation)}${p.allocation_reason ? ` (${esc(p.allocation_reason)})` : ""}.<br>
        Fills vs backtest: ${p.fills ? `${p.fills.fills} fills, on average ${num(p.fills.avg_slippage_bps, 1)} bp from the price the backtest assumes (${num(p.fills.vs_decision_bps, 1)} bp from the price when the order was sent)` : "no fills yet"}.`}</div>` : ""}
      ${p.reason ? `<div class="hint wrap">${esc(p.reason)}</div>` : ""}
      <div class="hint">${p.trial_id ? `<a href="#research" data-rid="${p.trial_id}" class="ac">See every test it took</a> · ` : ""}Approve or decline it on the <a href="#claude" class="ac">Claude page</a> once it's ready.</div>`;
  }
}

$("#spanel").addEventListener("click", e => { const a = e.target.closest("[data-rid]"); if (a) { state.rsel = Number(a.dataset.rid); state.rstatus = "all"; state.rkind = "all"; } });
$("#slist").onclick = e => {
  const p = e.target.closest("[data-paper]");
  if (!p) return;
  state.sel = {kind: "paper", id: Number(p.dataset.paper)};
  drawStrategies();
};

// Activity

async function renderActivity() {
  const a = await api(`/activity?days=${state.adays}`);
  const f = [["All", "All"], ["Trades", "trade"], ["Claude", "research"], ["Changes", "change"], ["Alerts", "alert"]];
  $("#afilters").innerHTML = f.map(([l, k]) => `<button class="chip ${k === state.afilter ? "on" : ""}" data-f="${k}">${l}</button>`).join("");
  let day = "";
  const items = a.items.filter(i => state.afilter === "All" || i.kind === state.afilter);
  $("#alist").innerHTML = items.length ? items.map(i => {
    const d = new Date(i.ts), label = d.toDateString() === new Date().toDateString() ? "Today" : d.toLocaleDateString([], {weekday: "long", month: "short", day: "numeric"});
    const h = label !== day ? `<div class="day">${label}</div>` : ""; day = label;
    return h + `<div class="act"><span class="time">${d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}</span><span class="ico ${i.tone}"><span class="${i.tone}">${esc(i.icon)}</span></span>
      <div style="flex:1;min-width:0"><div class="name" style="font-size:14px">${esc(i.title)}</div><div class="desc" style="margin-top:2px">${esc(i.detail || "")}</div></div><span class="amt">${i.amount ? money(i.amount) : ""}</span></div>`;
  }).join("") : `<div class="empty">Nothing in this period.</div>`;
  const s = a.summary, alerts = a.items.filter(i => i.kind === "alert").slice(0, 3);
  $("#aside").innerHTML = `<div class="card" style="display:flex;flex-direction:column;gap:14px"><h3>${{1: "Today", 7: "This week", 30: "This month"}[state.adays]}</h3>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px">
        <div><div class="label">Trades</div><div style="font-size:24px;font-weight:700">${s.trades}</div></div>
        <div><div class="label">Blocked by risk rules</div><div style="font-size:24px;font-weight:700">${s.blocked}</div></div>
        <div><div class="label">Failed runs</div><div style="font-size:24px;font-weight:700" class="${s.failed_runs ? "r" : ""}">${s.failed_runs}</div></div>
      </div></div>
    <div class="card" style="display:flex;flex-direction:column;gap:10px"><h3>Needs you</h3>${alerts.length ? alerts.map(i =>
      `<div class="toggle-row"><span class="ico ${i.tone}">!</span><div class="f"><b>${esc(i.title)}</b><div class="desc" style="margin-top:2px">${esc((i.detail || "").slice(0, 160))}</div></div></div>`).join("") : `<div class="empty">Nothing right now.</div>`}</div>`;
}
$("#afilters").onclick = e => { const c = e.target.closest("[data-f]"); if (c) { state.afilter = c.dataset.f; renderActivity(); } };
$("#aperiod").onclick = e => { const b = e.target.closest("[data-d]"); if (!b) return; state.adays = Number(b.dataset.d); $$("#aperiod button").forEach(x => x.classList.toggle("on", x === b)); renderActivity(); };

// Claude (the trader)

const KIND = {open: "Planned the day", check: "Checked the market", review: "Reviewed the day"};
const runTitle = r => KIND[r.kind] || r.kind;
function reportCard(r) {
  if (!r) return `<div class="card"><h3 style="margin-bottom:4px">Daily report</h3><div class="empty">The first report arrives tomorrow morning, here and on Telegram.</div></div>`;
  const [title, ...rest] = r.text.split("\n");
  return `<div class="card"><h3 style="margin-bottom:4px">${esc(title)} ${info("Every morning: the stocks desk against SPY, the 3-month test, the trades, the desk's review, last night's research and what Claude cost. Also sent to Telegram (send /report to get it again).")}</h3>
    <div class="desc" style="white-space:pre-wrap">${esc(rest.join("\n").trim())}</div></div>`;
}
const PAPER_PILL = {awaiting: ["g", "Your decision"], paper: ["m", "On paper"], graduated: ["g", "Approved"], retired: ["r", "Retired"], declined: ["r", "Declined"]};
const ppct = v => v == null ? "-" : `${v >= 0 ? "+" : ""}${(v * 100).toFixed(1)}%`;
// Puts a sparse series on the dates of `ref` (each point takes the latest value at or before its date)
function alignTo(ref, pts) {
  if (!pts || !pts.length) return [];
  let j = -1;
  return ref.map(([d]) => { while (j + 1 < pts.length && pts[j + 1][0] <= d) j++; return [d, j >= 0 ? pts[j][1] : null]; });
}
const mcText = m => m ? `Reshuffling its backtest over ${m.days} days: usually ${ppct(m.low)} to ${ppct(m.high)}, losing money ${Math.round(m.loss_chance * 100)}% of the time; a drop past ${ppct(m.rare_drop)} would retire it` : "";
function paperCard(p) {
  const f = p.pipeline;
  const rows = p.strategies.map(x => `<div class="version" style="flex-direction:column;gap:6px" data-paper="${x.id}">
      <div style="display:flex;gap:8px;align-items:center;width:100%"><b class="wrap" style="flex:1;min-width:0">${esc(x.name.replace(/_/g, " "))}</b><span class="pill ${PAPER_PILL[x.status][0]}">${PAPER_PILL[x.status][1]}</span></div>
      <div class="desc">${x.kind === "day" ? "Day trade" : "Swing"} · month ${x.months} of ${x.months_needed} · ${x.trades} of ${x.trades_needed} trades · ${ppct(x.growth)} on paper${x.band ? ` (backtest expected ${ppct(x.band.low)} to ${ppct(x.band.high)}, ${x.in_range ? "inside" : "outside"} that range)` : ""}</div>
      ${x.equity && x.equity.length > 1 ? `<div>${chart([{points: x.spy_equity, color: "var(--slate)", dashed: true}, {points: alignTo(x.equity, x.fan_low), color: "var(--line)", dashed: true}, {points: alignTo(x.equity, x.fan_high), color: "var(--line)", dashed: true}, {points: x.equity, color: "var(--accent)"}], {height: 90})}
        <div class="hint">$100k on paper: ${money(x.equity.at(-1)[1])}${x.spy_growth != null ? ` · SPY over the same days ${ppct(x.spy_growth)} (dashed)` : ""}${x.sharpe != null ? ` · Sharpe ${num(x.sharpe)}` : ""}${x.trial_id ? ` · <a href="#research" data-research-open="${x.trial_id}">research scores</a>` : ""}</div>${x.monte_carlo ? `<div class="hint">${esc(mcText(x.monte_carlo))}. Light dashed lines: the usual range.</div>` : ""}</div>` : ""}
      ${x.reason ? `<div class="hint">${esc(x.reason)}</div>` : ""}${x.error ? `<div class="err">${esc(x.error)}</div>` : ""}
      ${x.status === "awaiting" ? `<div style="display:flex;gap:8px"><button class="btn primary" data-paper-decide="1">Approve</button><button class="btn" data-paper-decide="0">Decline</button></div>` : ""}</div>`).join("");
  return `<div class="card"><h3 style="margin-bottom:4px">Paper desk ${info("Strategies that passed every research test run here exactly as coded, each in its own $100,000 paper book, scored every night on the day's prices. Swing strategies need 2 months and day strategies 3 (change it in Settings), then you approve or decline. A strategy that falls more than 1.5 times its worst backtest drop, or deeper than its backtest reshuffled 1,000 times does 99% of the time, is retired automatically.")}</h3>
    <div class="desc" style="margin-bottom:6px">${f.tested} tested · ${f.near_misses} near-misses · ${f.passed_research} passed research${f.passed_not_on_paper ? ` (${f.passed_not_on_paper} older ones re-tested tonight)` : ""} · ${f.on_paper} on paper · ${f.awaiting} waiting for you · ${f.graduated} approved</div>
    ${rows || `<div class="empty">Nothing on paper yet. Strategies arrive here when they pass every research test.</div>`}</div>`;
}
const MOOD = {calm: ["g", "Calm"], cautious: ["m", "Cautious"], stressed: ["r", "Stressed"]};
function marketCard(m) {
  if (!m) return "";
  const cut = m.exposure_now < m.max_exposure;
  return `<div class="card"><h3 style="margin-bottom:4px">Market mood <span class="pill ${MOOD[m.level][0]}">${MOOD[m.level][1]}</span> ${info("Worked out by code every night from SPY: is it under its 200-day average, and are its daily swings at least 1.5 times their usual size over the last five years? One sign is cautious, both is stressed. While stressed, the stocks desk may only invest part of its usual cap (Settings).")}</h3>
    <div class="desc">${esc(m.text)}.</div>
    <div class="hint">SPY ${ppct(m.spy_vs_200d)} vs its 200-day average · swings ${num(m.swings_vs_usual)}x usual · ${ppct(m.spy_from_high)} from its 1-year high · as of ${esc(m.as_of)}</div>
    <div class="hint">${cut ? `Stocks desk cap cut to ${pctPlain(m.exposure_now)} of the account (usually ${pctPlain(m.max_exposure)}).` : `Stocks desk cap: ${pctPlain(m.exposure_now)} of the account.`}</div>${readerBlock(m.reader)}</div>`;
}
const STATES = {calm: ["g", "Calm"], choppy: ["a", "Choppy"], rough: ["r", "Rough"]};
function readerBlock(r) {
  if (!r) return "";
  const look = k => { const x = (r.looks || {})[k] || {}; return `${STATES[k][1].toLowerCase()} was ${pctPlain(x.share_of_days)} of days, moving about ${pctPlain(x.typical_move, 1)} a day, in runs of about ${Math.round(x.usual_length_days || 0)} days`; };
  return `<div class="reader"><h3 style="margin-bottom:4px">Market reader <span class="pill ${STATES[r.state][0]}">${STATES[r.state][1]} ${pctPlain(r.probs[r.state])}</span> <span class="pill m">Unproven</span> ${info("A second opinion on the market's state, from a model that learns three states from SPY's daily returns: calm, choppy and rough. It is refitted each month on the 15 years before that month, and each day's reading uses prices up to that day only, so the record below is what it would really have said at the time. It can say which state the market is in now. It cannot say when that will change. Each night the gate (a part of Claude) reads it and says, for each coded strategy, go or hold (keep or cut, but don\'t add). Holds are applied to approved strategies only; on paper they are recorded so the gate can be scored against what the strategies really did.")}</h3>
    <div class="desc">${Object.keys(STATES).map(k => `${STATES[k][1]} ${pctPlain(r.probs[k])}`).join(" · ")}. In this state for ${r.days_in_state} trading day${r.days_in_state === 1 ? "" : "s"} (since ${esc(r.since)}).</div>
    <div class="strip" title="The last ${(r.recent || []).length} trading days, oldest first">${(r.recent || []).map(d => `<i class="${STATES[d.state][0]}" title="${esc(d.date)}: ${STATES[d.state][1]}"></i>`).join("")}</div>
    <div class="hint">In the years it learned from (${esc(r.fitted_on)}): ${Object.keys(STATES).map(look).join("; ")}. As of ${esc(r.as_of)}.</div>${gateBlock(r.gate)}</div>`;
}
function gateBlock(g) {
  if (!g) return "";
  const held = g.held || [];
  return `<div class="hint" style="margin-top:6px"><b>Gate (${esc(g.date)}):</b> ${held.length ? `held ${held.length} of ${g.of} strategies.` : `all ${g.of} strategies may trade as coded.`} ${esc(g.summary || "")}</div>
    ${held.slice(0, 5).map(h => `<div class="hint">${esc(h.name)}${h.applied ? "" : " (paper: recorded only)"}: ${esc(h.why)}</div>`).join("")}`;
}
function limitsCard(items) {
  if (!items || !items.length) return "";
  const pend = items.filter(p => p.status === "pending"), done = items.filter(p => p.status !== "pending").slice(0, 3);
  return `<div class="card ${pend.length ? "waiting" : ""}"><h3 style="margin-bottom:4px">Limit changes Claude asked for ${info("Claude can't change a safety limit. When it thinks one is wrong, it asks with its evidence, and nothing changes unless you approve. A declined change can't be asked for again for a week.")}</h3>
    ${pend.map(p => `<div class="version" style="flex-direction:column;gap:6px" data-limit="${p.id}"><b>${esc(p.label)}: ${esc(p.current_text)} → ${esc(p.value_text)}</b>
      <div class="desc">${esc(p.reason)}</div><div class="hint">Asked by the ${esc(p.by)} ${when(p.ts)}</div>
      <div style="display:flex;gap:8px"><button class="btn primary" data-limit-decide="1">Approve</button><button class="btn" data-limit-decide="0">Decline</button></div></div>`).join("")}
    ${done.map(p => `<div class="version"><div class="f desc">${esc(p.label)}: ${esc(p.current_text)} → ${esc(p.value_text)}</div><span class="pill ${{approved: "g", declined: "r"}[p.status] || "m"}">${esc(cap(p.status))}</span></div>`).join("")}</div>`;
}
function researchCard(r) {
  const last = r.last;
  return `<div class="card"><h3 style="margin-bottom:4px">Research factory ${info("Each night Claude designs strategies in one half-price batch and the code backtests every one on history since 1995. Claude designs them from fixed building blocks (trend, momentum, mean reversion, breakouts, a market filter, sizing), guided by everything tested so far. About 30% of each night's batch is day-trade strategies (entry rules like opening-range breakouts, gap fades and VWAP reversion, with stops, targets and day filters), tested on 5-minute bars since 2016 with the same rules: training 2016-2021, validation 2022-2023, locked holdout 2024+, and at least 40 trades in the validation years. A strategy is promoted only if, in order: it makes a steady profit of its own on data it wasn't built on (a Sharpe above cash of at least 0.5, or 1.0 for a day trade, and a return that SPY's move doesn't explain); earns at least 4% a year more than cash there (a day trade: grows 4% a year); keeps at least half its training Sharpe in those test years; beats cash (a day trade: makes money) in more than half of its training and test years; has no more than 8 settings that could be tuned; still looks real after counting every strategy tried; survives its settings being nudged 20%; keeps that Sharpe at double the trading costs; passes the Monte Carlo reshuffles and the past sell-offs; and then clears the same bar again on the locked holdout years. Until 24 Nov 2026 the bar was a higher Sharpe than SPY, which nothing passed. Promoted strategies go to the paper desk and run exactly as coded.")}</h3>
    <div class="mini"><div><div class="k">Per night</div><div class="v">${r.per_day}</div></div><div><div class="k">Tested so far</div><div class="v">${r.total_tested}</div></div><div><div class="k">Day trades</div><div class="v">${r.day_tested || 0}</div></div><div><div class="k">Promoted</div><div class="v g">${r.promoted.length}</div></div></div>
    <div class="desc" style="margin-top:6px">${r.waiting ? "Tonight's batch is with Claude; the code tests it as soon as it's back." : last ? `Last batch ${when(last.ts)}: ${last.tested} tested${last.day_tested ? ` (${last.day_tested} day trades)` : ""}, ${last.promoted} promoted, $${num(last.cost)}.` : "The first batch goes out tonight."}</div>
    <div class="desc" style="margin-top:6px">Nothing is thrown away. ${r.near_misses ? `${r.near_misses} near-miss${r.near_misses === 1 ? " is" : "es are"} being optimised` : "No near-misses to optimise yet"}${r.improved_versions ? `, and ${r.improved_versions} improved version${r.improved_versions === 1 ? " has" : "s have"} been tested so far` : ""}. ${info("A near-miss came within 15% of SPY's validation Sharpe but failed a rule. Each night the code tunes its settings on the 1995-2012 data only, and Claude proposes improved versions that fix the reason it failed. Every improved version is tested like a new strategy.")}</div>
    ${r.improvements.length ? `<div class="hint" style="margin-top:6px">Best improvements (validation Sharpe): ${r.improvements.map(b => `${esc(b.parent)} ${b.before} → ${b.after}${b.how === "tuned" ? " (tuned)" : ""}`).join("; ")}</div>` : ""}
    ${r.promoted.length ? `<div class="hint" style="margin-top:6px">Promoted: ${esc(r.promoted.map(p => p.name).join(", "))}</div>` : ""}
    <div style="margin-top:8px"><a class="btn" href="#research">Browse every strategy</a></div></div>`;
}
function scoreCard(b) {
  const tip = "marco's 3-month test of the Claude desk: the account's growth since the test started against SPY's over the same days, updated every night. On the last day you get one Telegram message with the result: if Claude beat SPY, keep it trading; if not, switch it to overseer only (Settings > Who trades). Nothing switches on its own.";
  if (!b) return `<div class="card"><h3 style="margin-bottom:4px">3-month test vs SPY ${info(tip)}</h3><div class="empty">Starts with tonight's nightly run.</div></div>`;
  const done = Boolean(b.verdict_sent), ahead = b.growth != null && b.spy_growth != null ? b.growth > b.spy_growth : null;
  return `<div class="card"><div style="display:flex;align-items:center;gap:8px"><h3 style="flex:1">3-month test vs SPY ${info(tip)}</h3>${ahead == null ? "" : `<span class="pill ${ahead ? "g" : "r"}">${ahead ? "Ahead" : "Behind"}</span>`}</div>
    <div class="mini"><div><div class="k">Claude desk</div><div class="v ${tone(b.growth)}">${ppct(b.growth)}</div></div><div><div class="k">SPY</div><div class="v ${tone(b.spy_growth)}">${ppct(b.spy_growth)}</div></div><div><div class="k">${done ? "Ended" : "Days left"}</div><div class="v">${done ? esc(b.end) : b.days_left}</div></div></div>
    <div class="desc" style="margin-top:6px">${done ? (b.beat_spy ? "Claude beat SPY: the recommendation is to keep it trading." : "Claude didn't beat SPY: the recommendation is to switch it to overseer only in Settings > Who trades.") : `Since ${esc(b.start)}, ends ${esc(b.end)}. ${money(b.start_equity)} at the start, ${money(b.equity)} now.`}</div></div>`;
}
const when = ts => new Date(ts).toLocaleString([], {weekday: "short", hour: "2-digit", minute: "2-digit"});
function actionHtml(a) {
  const i = a.input || {}, r = a.result || {};
  if (a.tool === "place_trade") return `<div class="toggle-row"><span class="tag ${r.done ? (i.direction === "short" ? "r" : "g") : "a"}">${r.done ? (i.direction === "short" ? "SHORT" : "BUY") : "BLOCKED"}</span>
      <div class="f"><b>${esc(i.symbol)}</b> ${r.done ? `${r.qty} shares at ${money(r.price)}, stop ${money(r.stop)}, target ${money(r.target)}, ${esc(i.hold)} trade` : esc(r.why || r.error || "")}<div class="desc" style="margin-top:2px">${esc(i.reason)}</div></div></div>`;
  if (a.tool === "close_position") return `<div class="toggle-row"><span class="tag ${r.done ? "r" : "a"}">CLOSE</span><div class="f"><b>${esc(i.symbol)}</b><div class="desc" style="margin-top:2px">${esc(i.reason)}${r.done ? "" : ` (${esc(r.why || r.error)})`}</div></div></div>`;
  if (a.tool === "write_journal") return `<div class="toggle-row"><span class="tag">${esc(cap(i.kind))}</span><div class="f desc">${esc(i.text)}</div></div>`;
  return `<div class="toggle-row"><span class="tag a">!</span><div class="f desc">${esc(a.tool)}: ${esc(r.error || "")}</div></div>`;
}
const deskLog = msgs => msgs.length ? msgs.map(m => m.role === "user" ? `<div class="msg me"><div class="bubble">${esc(m.text.replace(/^\(from telegram\) /, ""))}</div></div>`
  : `<div class="msg"><div class="av">C</div><div class="bubble">${md(m.text)}</div></div>`).join("")
  : `<div class="empty">Talk to Claude like a trading partner: suggest a strategy, ask what it's doing, or tell it to stay out of something. Strategies you agree on go in the playbook and run at every check.</div>`;
const STATUS_PILL = {active: ["g", "Running"], paused: ["a", "Paused"], retired: ["m", "Retired"]};
const playHtml = s => `<div class="version" style="flex-direction:column;gap:6px" data-play="${s.id}">
    <div style="display:flex;gap:8px;align-items:center;width:100%"><b class="wrap" style="flex:1;min-width:0">${esc(s.name.replace(/_/g, " "))}</b><span class="pill ${STATUS_PILL[s.status][0]}">${STATUS_PILL[s.status][1]}</span></div>
    <div class="desc">${esc(s.rules)}</div>
    <div class="hint">${s.desk === "crypto" ? "Crypto desk · " : ""}${s.source === "research" ? "From research · " : ""}${esc(cap(s.hold))} trades${s.symbols?.length ? ` · ${esc(s.symbols.join(", "))}` : ""} · ${esc(s.why)}</div>
    <div style="display:flex;gap:8px">${s.status === "active" ? `<button class="btn" data-play-status="paused">Pause</button>` : `<button class="btn" data-play-status="active">Run it</button>`}
      ${s.status !== "retired" ? `<button class="btn" data-play-status="retired">Retire</button>` : ""}</div></div>`;
async function renderClaude() {
  const [c, desk] = await Promise.all([api("/claude"), api("/desk").catch(() => ({messages: [], playbook: []}))]);
  const book = desk.playbook.filter(s => s.status !== "retired").concat(desk.playbook.filter(s => s.status === "retired").slice(-3));
  const mode = c.configured ? {claude: "Trades the whole account", share: "Trades 60% of the account; the rest stays in cash", code: "Overseer only: makes no trades"}[c.mode] : "Off: add ANTHROPIC_API_KEY on Railway";
  const on = c.configured && c.share > 0;
  const plan = c.plan || c.last_plan;
  const runs = c.runs.filter(r => r.status !== "running");
  const pos = c.positions.filter(p => !p.error);
  const waiting = c.proposals.filter(p => p.status === "pending");
  const answered = c.proposals.filter(p => p.status !== "pending").slice(0, 8);
  const mins = p => Math.max(0, Math.round((new Date(p.expires_at) - Date.now()) / 60000));
  const proposalHtml = p => `<div class="proposal" data-id="${p.id}">
      <div style="display:flex;gap:8px;align-items:center"><span class="tag ${p.direction === "short" ? "r" : "g"}">${p.direction === "short" ? "SHORT" : "BUY"}</span>
        <b style="flex:1;font-size:16px">${esc(p.symbol)}</b><span class="pill a">${mins(p)} min left</span></div>
      <div class="mini">
        <div><div class="k">Amount</div><div class="v">${money(p.qty * p.price)}</div></div>
        <div><div class="k">Stop ${info("If the price moves this far against the trade, Alpaca closes it automatically.")}</div><div class="v r">-${num(p.stop_pct, 1)}%</div></div>
        <div><div class="k">Target</div><div class="v g">+${num(p.target_pct, 1)}%</div></div>
        <div><div class="k">Lose at stop ${info("Roughly what you'd lose if the stop is hit.")}</div><div class="v">${money(p.qty * p.price * p.stop_pct / 100)}</div></div>
      </div>
      <div class="bubble plain">${md(p.report || p.reason)}</div>
      <div class="hint">${esc(cap(p.hold))} trade · ${p.qty} shares at about ${money(p.price)} · safety net: ${esc(p.guard || "ok")}</div>
      <input class="note" placeholder="Note for Claude (optional), e.g. why you're declining">
      <div style="display:flex;gap:8px"><button class="btn primary" data-approve="1">Approve and trade</button><button class="btn" data-approve="0">Decline</button></div></div>`;
  const ins = c.instructions || {};
  const approvalNote = c.approval_mode === "ask" ? "Claude asks you before every new trade. Closing a trade and the automatic stops don't wait for you."
    : "Claude trades as soon as it sees a setup and sends you each trade with its report. You can make it ask first in Settings > Claude's trades.";
  $("#claude-body").innerHTML = `<div class="row">
    <div class="col" style="flex:1;min-width:0;gap:16px">
      ${waiting.length ? `<div class="card waiting"><h3>Waiting for you</h3><div class="m" style="font-size:13px">Claude wants to make ${waiting.length === 1 ? "this trade" : "these trades"}. Nothing happens until you approve.</div>${waiting.map(proposalHtml).join("")}</div>` : ""}
      <div class="card"><div style="display:flex;align-items:center;gap:8px"><h3 style="flex:1">Talk to Claude ${info("The same conversation as on Telegram. Claude can look up prices and news, save strategies to the playbook, update its instructions and run a check now. It doesn't place trades from the chat.")}</h3>
          ${desk.messages.length ? `<button class="btn" id="desk-reset">New conversation</button>` : ""}</div>
        <div class="chat" id="desk-log" style="max-height:420px;overflow-y:auto;margin:8px 0">${deskLog(desk.messages)}</div>
        <div style="display:flex;gap:8px;align-items:flex-end"><textarea id="desk-input" class="field-text" rows="2" style="flex:1" placeholder="e.g. Let's try opening range breakouts on NVDA and AMD, small size."></textarea><button class="btn primary" id="desk-send">Send</button></div></div>
      <div class="card claude"><div style="display:flex;align-items:center;gap:8px"><h3 style="flex:1">${c.plan || !plan ? "Today's plan" : "Latest plan"}</h3>${plan ? `<span class="m" style="font-size:12px">${when(plan.ts)}</span>` : ""}</div>
        ${plan ? `<div class="bubble plain">${md(plan.text)}</div>` : `<div class="empty">Claude writes a plan at its first check after the market opens.</div>`}</div>
      <div class="card"><h3 style="margin-bottom:4px">Decisions ${info("Every time Claude looks at the market it records what it did and why, including checks where it decided to do nothing.")}</h3>
        ${runs.length ? runs.map(r => `<div class="version" style="flex-direction:column;gap:8px">
            <div style="display:flex;gap:8px;align-items:center;width:100%"><b style="flex:1">${esc(runTitle(r))}</b>
              ${r.status === "ok" ? "" : `<span class="pill r">${esc(cap(r.status))}</span>`}
              <span class="m" style="font-size:12px">${when(r.ts)} · $${num(r.cost)}</span></div>
            ${r.summary ? `<div class="bubble plain">${md(r.summary)}</div>` : ""}
            ${(r.actions || []).filter(a => a.tool !== "write_journal" || a.input?.kind !== "plan").map(actionHtml).join("")}</div>`).join("")
          : `<div class="empty">${on ? "No decisions yet. Claude starts at the next market open, or press Check now." : "Claude isn't trading. Turn it on in Settings > Who trades."}</div>`}
      </div>
    </div>
    <div class="col side">
      ${scoreCard(c.scoreboard)}
      ${reportCard(c.report)}
      <div class="card"><h3 style="margin-bottom:4px">Playbook ${info("Strategies you agreed on with Claude. It runs every one marked Running at each check, at the same time, and tags each trade with the strategy it came from.")}</h3>
        ${book.length ? book.map(playHtml).join("") : `<div class="empty">No strategies yet. Agree on one with Claude in the chat and it shows up here.</div>`}</div>
      <div class="card set"><h3>Instructions for Claude ${info("Claude reads this at every check and follows it, as long as it fits inside the safety net.")}</h3>
        <textarea id="instructions" class="field-text" placeholder="e.g. Stay out of Tesla. Be careful this week, the Fed meets on Wednesday.">${esc(ins.text || "")}</textarea>
        <div style="display:flex;align-items:center;gap:8px"><button class="btn primary" id="save-instructions">Save</button><span class="m" style="font-size:12px">${ins.updated_at ? `Saved ${when(ins.updated_at)}` : ""}</span></div>
      </div>
      <div class="card set"><h3>Status</h3>
        <div class="toggle-row"><div class="f"><b>Approvals</b><div class="desc" style="margin-top:2px">${esc(approvalNote)}</div></div><span class="pill ${c.approval_mode === "ask" ? "g" : "a"}">${c.approval_mode === "ask" ? "You approve" : "Automatic"}</span></div>
        <div class="toggle-row"><div class="f"><b>Claude</b><div class="desc" style="margin-top:2px">${esc(mode)}</div></div><span class="pill ${on ? "g" : "a"}">${on ? "On" : "Off"}</span></div>
        <div class="toggle-row"><div class="f"><b>How often</b><div class="desc" style="margin-top:2px">A plan at the open, a check every ${c.every_minutes} minutes, and a review after the close.</div></div></div>
        <div class="toggle-row"><div class="f"><b>Last run</b><div class="desc" style="margin-top:2px">${c.last_run ? `${esc(runTitle(c.last_run))}, ${when(c.last_run.ts)}` : "Not yet"}</div></div></div>
        <div class="toggle-row"><div class="f"><b>Cost today ${info("What Claude's API calls cost today. At the daily cap in Settings, Claude stops checking until tomorrow; the stops on open trades keep working.")}</b>
          <div class="meter"><i style="width:${Math.min(100, 100 * c.spend.today / c.spend.cap)}%"></i></div>
          <div class="desc" style="margin-top:4px">$${num(c.spend.today)} of $${num(c.spend.cap)} · $${num(c.spend.month)} this month</div></div></div>
      </div>
      ${marketCard(c.market)}${limitsCard(c.limit_proposals)}
      ${paperCard(c.paper)}
      ${researchCard(c.research)}
      <div class="card"><h3 style="margin-bottom:4px">Stock positions</h3>${c.positions.some(p => p.error) ? `<div class="err">Couldn't read positions from Alpaca.</div>` : ""}
        ${pos.length ? pos.map(p => `<div class="version" style="flex-direction:column;gap:4px"><div style="display:flex;width:100%;gap:8px"><b style="flex:1">${esc(p.symbol)} <span class="m" style="font-weight:500">${p.side} ${Math.abs(p.qty)}</span></b><b class="${tone(p.pl)}">${money(p.pl)}</b></div>
            <div class="desc">${p.reason ? esc(p.reason) : "Not opened by Claude."}${p.stop ? ` Stop ${money(p.stop)}, target ${money(p.target)}, ${esc(p.hold)} trade.` : ""}</div></div>`).join("") : `<div class="empty">Nothing open.</div>`}</div>
      ${answered.length ? `<div class="card"><h3 style="margin-bottom:4px">Your answers</h3>${answered.map(p => `<div class="version"><div class="f"><b>${esc(p.symbol)}</b> <span class="m">${esc(p.direction)}</span>${p.note ? `<div class="desc">${esc(p.note)}</div>` : ""}</div>
          <span class="pill ${{approved: "g", declined: "r", failed: "r"}[p.status] || "m"}">${esc(cap(p.status))}</span></div>`).join("")}</div>` : ""}
      <div class="card"><h3 style="margin-bottom:4px">Lessons ${info("What Claude learned in its evening reviews. It reads these every morning before planning.")}</h3>
        ${c.lessons.length ? c.lessons.map(l => `<div class="version"><div class="f desc">${esc(l.text)}</div><span class="m" style="font-size:11px;white-space:nowrap">${new Date(l.ts).toLocaleDateString([], {month: "short", day: "numeric"})}</span></div>`).join("") : `<div class="empty">None yet. Claude adds them after the close.</div>`}</div>
    </div></div>`;
}
$("#claude-body").addEventListener("click", async e => {
  if (e.target.id === "save-instructions") {
    try { await api("/claude/instructions", {method: "PUT", body: {text: $("#instructions").value}}); toast("Saved. Claude reads it at its next check."); renderClaude(); }
    catch (err) { toast(err.message); }
  }
  if (e.target.id === "desk-send") return deskSend();
  if (e.target.id === "desk-reset") { await api("/desk/reset", {method: "POST"}); return renderClaude(); }
  const ps = e.target.closest("[data-play-status]");
  if (ps) {
    try { await api(`/playbook/${ps.closest("[data-play]").dataset.play}`, {method: "POST", body: {status: ps.dataset.playStatus}}); toast({active: "Claude runs it from the next check.", paused: "Paused.", retired: "Retired."}[ps.dataset.playStatus]); }
    catch (err) { toast(err.message); }
    return renderClaude();
  }
  const ld = e.target.closest("[data-limit-decide]");
  if (ld) {
    const approve = ld.dataset.limitDecide === "1";
    try { await api(`/limits/${ld.closest("[data-limit]").dataset.limit}`, {method: "POST", body: {approve, note: ""}}); toast(approve ? "Approved: the new limit applies from Claude's next check." : "Declined: the limit stays as it is."); }
    catch (err) { toast(err.message); }
    return renderClaude();
  }
  const ro = e.target.closest("[data-research-open]");
  if (ro) { state.rsel = Number(ro.dataset.researchOpen); return; }
  const pd = e.target.closest("[data-paper-decide]");
  if (pd) {
    const approve = pd.dataset.paperDecide === "1";
    try { await api(`/paper/${pd.closest("[data-paper]").dataset.paper}`, {method: "POST", body: {approve, note: ""}}); toast(approve ? "Approved: marked ready for real money, small size first." : "Declined and retired."); }
    catch (err) { toast(err.message); }
    return renderClaude();
  }
  const b = e.target.closest("[data-approve]");
  if (!b) return;
  const card = b.closest(".proposal"), approve = b.dataset.approve === "1";
  card.querySelectorAll("button").forEach(x => x.disabled = true);
  try {
    await api(`/claude/proposals/${card.dataset.id}`, {method: "POST", body: {approve, note: card.querySelector(".note").value}});
    toast(approve ? "Approved. The trade is placed." : "Declined. Claude will see your note.");
  } catch (err) { toast(err.message); }
  renderClaude();
});
async function deskSend() {
  const input = $("#desk-input"), text = input.value.trim(), log = $("#desk-log");
  if (!text) return;
  input.value = ""; $("#desk-send").disabled = true;
  if (log.querySelector(".empty")) log.innerHTML = "";
  log.insertAdjacentHTML("beforeend", `<div class="msg me"><div class="bubble">${esc(text)}</div></div><div class="progress" id="desk-working"><div class="bar"><i></i></div><div>Claude is thinking...</div></div>`);
  log.scrollTop = log.scrollHeight;
  try { await waitJob((await api("/desk", {method: "POST", body: {text}})).job); await renderClaude(); const l = $("#desk-log"); if (l) l.scrollTop = l.scrollHeight; }
  catch (err) { toast(err.message); $("#desk-working")?.remove(); input.value = text; $("#desk-send").disabled = false; }
}
$("#claude-body").addEventListener("keydown", e => { if (e.target.id === "desk-input" && e.key === "Enter" && !e.shiftKey) { e.preventDefault(); deskSend(); } });
$("#claude-check").onclick = async () => {
  const b = $("#claude-check"); b.disabled = true; b.textContent = "Claude is checking...";
  try { const r = await waitJob((await api("/claude/check", {method: "POST"})).job); toast(r.status === "ok" ? "Claude finished its check." : `Claude: ${r.summary}`); renderClaude(); }
  catch (err) { toast(err.message); }
  finally { b.disabled = false; b.textContent = "Check now"; }
};

// Settings

let settingsData = null;
async function renderSettings() {
  const s = settingsData = await api("/settings");
  const pctKeys = ["daily_loss_limit", "max_drawdown", "max_position_pct", "risk_per_trade", "max_exposure", "stress_exposure"];
  const tips = {daily_loss_limit: "Stop all new trades for the day after the account loses this much.", max_drawdown: "Stop new trades if the account falls this far from its high.",
                max_position_pct: "Largest share of the account in a single position.", risk_per_trade: "Most one trade may lose if its stop is hit, as a share of the trader's money.",
                max_exposure: "Most of the account invested at once, longs and shorts added up. Over 100% uses margin (borrowed money).",
                stress_exposure: "While the market gauge says stressed (SPY under its 200-day average and swinging much more than usual), the stocks desk may only use this share of the cap above. 100% turns the cut off.",
                agent_daily_spend: "Claude stops checking for the day once its API calls have cost this much. Stops on open trades keep working.",
                max_trades_per_day: "Most new trades Claude may open in one day, so it can't overtrade.",
                graduate_months_day: "Months a day-trading strategy runs on paper before you're asked to approve it.",
                graduate_months_swing: "Months a swing strategy runs on paper before you're asked to approve it.",
                graduate_trades_day: "Fewest paper trades a day-trading strategy needs before you're asked about it.",
                graduate_trades_swing: "Fewest paper trades a swing strategy needs before you're asked about it.",
                strategy_share: "Share of the account that approved swing strategies trade, split between them by the allocator. Taken only once a strategy is approved; the Claude desk keeps the rest.",
                research_per_day: "How many strategies Claude designs each night for the code to backtest. About $0.40 per 100 on Sonnet, sent as one half-price batch."};
  const slider = (k, step, wrap) => { const l = s.limits[k], v = s.values[k];
    return `<div class="field" style="margin-bottom:18px"><label>${esc(l.label)} ${info(tips[k])}<span class="val" data-val="${k}">${fmtSetting(k, v)}</span></label>
      <input type="range" name="${k}" min="${l.low}" max="${l.high}" step="${step}" value="${v}"><div class="hint">${esc(tips[k])}</div></div>`; };
  const risk = pctKeys.map(k => slider(k, k === "max_exposure" ? 0.05 : 0.0005)).join("");
  const modes = Object.entries(s.modes).map(([k, label]) => `<button data-mode="${k}" class="${s.values.trader_mode === k ? "on" : ""}" title="${esc(label)}">${{claude: "Claude", share: "Share", code: "Overseer"}[k]}</button>`).join("");
  const conn = Object.entries({alpaca: "Alpaca", supabase: "Supabase", claude: "Claude", telegram: "Telegram"}).filter(([k]) => s.connections[k]).map(([k, n]) => `<div class="conn"><div class="f"><b>${n}</b><div class="desc" style="margin-top:2px">${esc(s.connections[k].detail)}</div></div>
      <span class="pill ${s.connections[k].ok ? "g" : "r"}">${s.connections[k].ok ? "Connected" : "Not connected"}</span></div>`).join("");
  const beat = s.worker.heartbeat ? new Date(s.worker.heartbeat) : null, alive = beat && Date.now() - beat < 5 * 60e3;
  $("#mode").innerHTML = s.paper ? "<b>Paper trading</b>Practice money only. No real trades." : "<b>Real money</b>The bots trade a live account.";
  $("#settings-body").innerHTML = `<div class="col">
      <div class="card set"><h3>Appearance</h3><div class="field"><label>Theme</label><div class="seg" style="width:max-content"><button data-theme-set="light">Light</button><button data-theme-set="dark">Dark</button><button data-theme-set="system">Match my device</button></div></div></div>
      <div class="card set"><h3>Safety net</h3><div class="m" style="font-size:13px;margin-top:-4px">Hard limits in the code. Claude decides each trade inside these and can't change them. The defaults are sensible, so you don't need to touch them.</div><div id="risk">${risk}</div></div></div>
    <div class="col">
      <div class="card set"><h3>Claude</h3>
        <div class="field"><label>Who trades ${info("Claude: Claude makes every trading decision. Share: Claude trades 60% and the rest stays in cash. Overseer: Claude makes no trades; you can still talk to it.")}</label>
          <div class="seg" style="width:max-content" id="trader-mode">${modes}</div><div class="hint" id="mode-hint">${esc(s.modes[s.values.trader_mode] || "")}</div></div>
        <div class="field"><label>Claude's trades ${info("Ask me first: Claude sends you each new trade with a full report, and nothing happens until you approve. On its own: Claude trades without asking.")}</label>
          <div class="seg" style="width:max-content" id="approval-mode">${Object.keys(s.approval_modes).map(k => `<button data-approval="${k}" class="${s.values.approval_mode === k ? "on" : ""}">${{ask: "Ask me first", auto: "On its own"}[k]}</button>`).join("")}</div></div>
        <div id="claude-limits">${slider("agent_daily_spend", 0.5)}${slider("max_trades_per_day", 1)}</div>
      </div>
      <div class="card set"><h3>Research and paper</h3>
        <div class="toggle-row"><div class="f"><b>Nightly research</b><div class="desc" style="margin-top:2px">Off: Claude designs no new strategies, so research costs nothing. The paper desk, shadows and the 8pm report keep running.</div></div><button class="switch ${s.values.research_enabled ? "on" : ""}" id="research-on"></button></div>
        <div id="desk-limits">${slider("strategy_share", 0.05)}${slider("research_per_day", 10)}${slider("graduate_months_swing", 1)}${slider("graduate_months_day", 1)}${slider("graduate_trades_swing", 5)}${slider("graduate_trades_day", 10)}</div>
      </div>
      <div class="card set"><h3>Trading</h3>
        <div class="toggle-row"><div class="f"><b>Bots are trading</b><div class="desc" style="margin-top:2px">Turn off to stop all new trades at once. Open positions keep their stops and can still be closed.</div></div><button class="switch ${s.values.trading_enabled ? "on" : ""}" id="trading"></button></div>
        <div class="toggle-row"><div class="f"><b>${s.paper ? "Paper account" : "Live account"}</b><div class="desc" style="margin-top:2px">Switching to real money is done on Railway on purpose (ALPACA_PAPER), so it can't happen by accident.</div></div><span class="pill ${s.paper ? "a" : "r"}">${s.paper ? "Paper" : "Real money"}</span></div>
        <div class="toggle-row"><div class="f"><b>Always-on worker</b><div class="desc" style="margin-top:2px">${alive ? `Running. Last check-in ${beat.toLocaleTimeString()}.` : beat ? `Last seen ${beat.toLocaleString()}.` : "Not seen yet. It starts with the Railway service."}</div></div><span class="pill ${alive ? "g" : "a"}">${alive ? "Running" : "Not running"}</span></div>
      </div>
      <div class="card set"><h3>Connections</h3>${conn}</div>
      ${s.history.length ? `<div class="card set"><h3>Recent changes</h3>${s.history.slice().reverse().map(h => `<div class="desc">${new Date(h.ts).toLocaleString()}: ${esc(h.changes.join("; "))}</div>`).join("")}</div>` : ""}
    </div>`;
  applyTheme(pref);
}
$("#settings-body").addEventListener("input", e => {
  if (e.target.type === "range") $(`[data-val="${e.target.name}"]`).textContent = fmtSetting(e.target.name, Number(e.target.value));
});
$("#settings-body").addEventListener("click", e => {
  if (e.target.id === "trading" || e.target.id === "research-on") e.target.classList.toggle("on");
  const ap = e.target.closest("[data-approval]");
  if (ap) $$("#approval-mode button").forEach(b => b.classList.toggle("on", b === ap));
  const m = e.target.closest("[data-mode]");
  if (m) { $$("#trader-mode button").forEach(b => b.classList.toggle("on", b === m)); $("#mode-hint").textContent = settingsData.modes[m.dataset.mode]; }
});
function fmtSetting(k, v) {
  if (k === "agent_daily_spend") return `$${Number(v).toFixed(2)}`;
  if (["max_trades_per_day", "research_per_day", "graduate_trades_day", "graduate_trades_swing"].includes(k)) return `${v}`;
  if (k.startsWith("graduate_months")) return `${v} months`;
  return `${(v * 100).toFixed(2).replace(/\.?0+$/, "")}%`;
}
$("#save-settings").onclick = async () => {
  const body = {}, on = $("#trading").classList.contains("on");
  if (on !== settingsData.values.trading_enabled) body.trading_enabled = on;
  const research = $("#research-on").classList.contains("on");
  if (research !== settingsData.values.research_enabled) body.research_enabled = research;
  const mode = $("#trader-mode .on")?.dataset.mode;
  if (mode && mode !== settingsData.values.trader_mode) body.trader_mode = mode;
  const approval = $("#approval-mode .on")?.dataset.approval;
  if (approval && approval !== settingsData.values.approval_mode) body.approval_mode = approval;
  $$("#risk input[type=range], #claude-limits input[type=range], #desk-limits input[type=range]").forEach(i => { const v = Math.round(Number(i.value) * 1e4) / 1e4;
    if (Math.abs(v - settingsData.values[i.name]) > 1e-9) body[i.name] = v; });
  if (!Object.keys(body).length) return toast("Nothing changed.");
  try { await api("/settings", {method: "PUT", body}); toast("Saved. The trader uses these from its next check."); renderSettings(); }
  catch (err) { toast(err.message); }
};

// Theme

let pref = "light";
function applyTheme(p) {
  pref = p; const dark = p === "dark" || (p === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  $$("[data-theme-set]").forEach(b => b.classList.toggle("on", b.dataset.themeSet === p || (p === "system" && b.closest(".theme") && b.dataset.themeSet === (dark ? "dark" : "light"))));
  try { localStorage.setItem("mackie-theme", p); } catch (e) {}
}
document.addEventListener("click", e => { const b = e.target.closest("[data-theme-set]"); if (b) applyTheme(b.dataset.themeSet); });
try { applyTheme(localStorage.getItem("mackie-theme") || "light"); } catch (e) { applyTheme("light"); }

// Research: every strategy tested

const R_STATUS = [["all", "All"], ["promoted", "Passed every test"], ["near", "Near-misses"], ["improved", "Improved versions"], ["failed", "Failed"]];
const R_PILL = {promoted: ["g", "Passed"], failed_holdout: ["r", "Failed locked test"], not_better: ["a", "Not better"], tested: ["m", "Failed"]};
const sh = v => v == null ? "-" : num(v);
const rankText = r => r.rank ? `#${r.rank.place.toLocaleString()} of ${r.rank.of.toLocaleString()} ${r.kind === "day" ? "day trades" : "swing"}` : "";
async function renderChecks() {
  const r = await api("/research/checks");
  const kinds = state.rkind === "all" ? ["swing", "day"] : [state.rkind];
  const funnel = (w, k) => {
    const f = r.funnel[w][k];
    if (!f.total) return `<div class="hint">No ${k === "day" ? "day trades" : "swing strategies"} tested ${w === "recent" ? `in the last ${r.funnel.days} days` : "yet"}.</div>`;
    const worst = f.rules.filter(x => x.reached).reduce((a, b) => (b.failed > a.failed ? b : a), f.rules[0]);
    return `<div class="desc"><b>${k === "day" ? "Day trades" : "Swing"}, ${w === "recent" ? `last ${r.funnel.days} days` : "all time"}:</b> ${f.total.toLocaleString()} tested, ${f.passed.toLocaleString()} passed every rule.
      ${f.rules.filter(x => x.reached).map(x => `${esc(x.label)} ${x.failed.toLocaleString()} of ${x.reached.toLocaleString()} failed (${pctPlain(x.pass_rate)} pass)`).join(" · ")}.
      ${worst.failed ? ` Most are lost at: ${esc(worst.label.toLowerCase())}.` : ""}</div>`;
  };
  const cal = r.calibration;
  const s = r.shadows;
  $("#rchecks").innerHTML = `<h3>Checks on the rules</h3>
    <div class="hint">Are the tests throwing away strategies that would have made money? Three ways to tell.</div>
    <div class="desc" style="margin-top:6px"><b>1. Where strategies drop out</b></div>
    ${kinds.map(k => funnel("recent", k) + funnel("all", k)).join("")}
    <div class="desc" style="margin-top:6px"><b>2. Known strategies through the same rules</b>${cal ? ` <span class="hint">${new Date(cal.ts).toLocaleDateString([], {month: "short", day: "numeric"})}</span>` : ""}</div>
    ${cal ? cal.results.map(x => `<div class="desc">${esc(x.name)}: Sharpe ${sh(x.sharpe)} vs SPY ${sh(x.spy_sharpe)}, ${esc(x.result)}.</div>`).join("")
      + `<div class="hint">${cal.passed === cal.results.length ? "All of them pass: the bar may be too low." : cal.passed === 0 ? "None of them pass: the bar may be too high." : `${cal.passed} of ${cal.results.length} pass.`}</div>`
      : `<div class="hint">Runs after tonight's research.</div>`}
    <div class="desc" style="margin-top:6px"><b>3. Shadow paper desk</b></div>
    <div class="desc">Strategies that failed only the luck check, Monte Carlo or the sell-off test (the best of each idea) keep running on paper, never graduating: ${s.running} running, ${s.finished} finished${s.finished ? `, ${s.beat_spy} of them beat SPY` : ""}${s.retired ? `, ${s.retired} stopped early` : ""}.</div>
    ${s.finished ? `<div class="hint">${s.beat_spy / s.finished >= 0.5 ? "Most shadows beat SPY: those two rules may be too strict." : "Most shadows didn't beat SPY: those two rules look right so far."}</div>` : `<div class="hint">A verdict needs the same months on paper as a real strategy.</div>`}`;
}
const IDEA_PILL = {waiting: ["a", "Waiting for tonight"], sent: ["g", "Sent to Claude"]};
async function renderIdeas() {
  const {ideas} = await api("/ideas");
  $("#rideas").innerHTML = `<h3>Suggest an idea ${info("Describe a strategy in your own words. The next nightly research batch asks Claude to design testable strategies from every waiting idea, and the code puts them through the same tests as everything else. You can also send /idea on Telegram.")}</h3>
    <textarea id="idea-text" class="field-text" rows="2" placeholder="e.g. Buy gold miners when gold is above its 200-day average and the dollar is falling."></textarea>
    <div style="display:flex;align-items:center;gap:8px"><button class="btn primary" id="idea-send">Send to research</button><span class="m" style="font-size:12px">Claude designs strategies from it in tonight's batch.</span></div>
    ${ideas.length ? `<div>${ideas.map(i => `<div class="version"><div class="f desc wrap">${esc(i.text)}<div class="hint">${new Date(i.ts).toLocaleDateString([], {month: "short", day: "numeric"})}${i.sent ? ` · sent ${new Date(i.sent).toLocaleDateString([], {month: "short", day: "numeric"})}` : ""}</div></div>
      <span class="pill ${(IDEA_PILL[i.status] || ["m", ""])[0]}">${esc((IDEA_PILL[i.status] || ["m", cap(i.status)])[1])}</span></div>`).join("")}</div>` : ""}`;
}
$("#rideas").addEventListener("click", async e => {
  if (e.target.id !== "idea-send") return;
  const text = $("#idea-text").value.trim();
  if (!text) return toast("Write the idea first.");
  e.target.disabled = true;
  try { await api("/ideas", {method: "POST", body: {text}}); toast("Saved. Tonight's research batch includes it."); await renderIdeas(); }
  catch (err) { toast(err.message); e.target.disabled = false; }
});
async function renderResearch() {
  renderIdeas().catch(showError("#rideas"));
  renderChecks().catch(showError("#rchecks"));
  const q = new URLSearchParams({kind: state.rkind, status: state.rstatus, sort: state.rsort, limit: state.rshown});
  const r = await api(`/research?${q}`);
  const c = r.counts;
  $("#rfilters").innerHTML = R_STATUS.map(([k, l]) => `<button class="chip ${k === state.rstatus ? "on" : ""}" data-rs="${k}">${l}${c[k] != null ? ` ${c[k].toLocaleString()}` : ""}</button>`).join("")
    + `<span class="grow"></span><select id="rsort" class="chip"><option value="validation">Best validation Sharpe</option><option value="edge">Most ahead of SPY</option><option value="newest">Newest</option></select>`;
  $("#rsort").value = state.rsort;
  $("#rlist").innerHTML = r.items.length ? r.items.map(x => `<div class="version" style="cursor:pointer;flex-direction:column;gap:4px${x.id === state.rsel ? ";background:var(--soft)" : ""}" data-rid="${x.id}">
      <div style="display:flex;gap:8px;align-items:center;width:100%"><b class="wrap" style="flex:1;min-width:0">${esc(x.name.replace(/_/g, " "))}</b><span class="pill ac">${x.kind === "day" ? "Day" : "Swing"}</span>${x.near ? `<span class="pill a">Near-miss</span>` : R_PILL[x.status] ? `<span class="pill ${R_PILL[x.status][0]}">${R_PILL[x.status][1]}</span>` : ""}${x.paper ? `<span class="pill g">On paper</span>` : ""}</div>
      <div class="desc">Validation Sharpe ${sh(x.sharpe)} vs SPY ${sh(x.spy_sharpe)}${x.trades != null ? ` · ${x.trades} trades` : ""} · ${esc(x.why)}${x.parent_id ? " · improved version" : ""}</div>
      <div class="hint">${rankText(x)} · ${new Date(x.ts).toLocaleDateString([], {month: "short", day: "numeric"})}${x.origin === "tuned" ? " · tuned by code" : ""}</div></div>`).join("")
    + (r.total > r.items.length ? `<button class="btn" id="rmore" style="margin-top:8px">Show more (${(r.total - r.items.length).toLocaleString()} left)</button>` : "")
    : `<div class="empty">Nothing here yet. Strategies appear after each night's research batch.</div>`;
  if (!state.rsel && r.items.length) state.rsel = r.items[0].id;
  if (state.rsel) await renderResearchDetail(state.rsel);
}
const scoreRow = (label, years, s) => s ? `<div class="desc"><b>${label}</b> <span class="hint">${years}</span><br>Sharpe ${sh(s.sharpe)} vs SPY ${sh(s.spy_sharpe)} · ${ppct(s.growth)} a year · worst drop ${ppct(s.worst_drop)}${s.trades != null ? ` · ${s.trades.toLocaleString()} trades` : ""}</div>` : "";
async function renderResearchDetail(id) {
  const d = await api(`/research/${id}`);
  const link = x => `<a href="#research" data-rid="${x.id}">${esc(x.name)}</a>`;
  $("#rside").innerHTML = `<div class="card" style="display:flex;flex-direction:column;gap:10px">
    <div style="display:flex;gap:8px;align-items:center"><h3 class="wrap" style="flex:1;min-width:0">${esc(d.name.replace(/_/g, " "))}</h3>${R_PILL[d.status] ? `<span class="pill ${R_PILL[d.status][0]}">${R_PILL[d.status][1]}</span>` : ""}</div>
    ${d.hypothesis ? `<div class="desc"><b>Idea:</b> ${esc(d.hypothesis)}</div>` : ""}
    ${d.plain ? `<div class="desc"><b>Trades:</b> ${d.plain.markets.map(m => `<b>${esc(m.ticker)}</b> (${esc(m.name)})`).join(", ")}</div>
    <div class="desc"><b>Buys:</b> ${esc(d.plain.buy)}</div><div class="desc"><b>Sells:</b> ${esc(d.plain.sell)}</div>
    <div class="desc"><b>Size:</b> ${esc(d.plain.size)} ${esc(d.plain.cash)}</div><div class="desc"><b>How often:</b> ${esc(d.plain.when)} ${esc(d.plain.direction)}</div>
    ${d.plain.warning ? `<div class="hint" style="color:var(--amber, #b45309)">${esc(d.plain.warning)}</div>` : ""}` : d.rules ? `<div class="desc"><b>Rules:</b> ${esc(d.rules)}</div>` : ""}
    <div class="desc"><b>Result:</b> ${esc(d.why)}.${d.rank ? ` Ranked ${rankText(d)} by validation Sharpe${d.rank.of > 1 ? `, better than ${Math.round(d.rank.beats * 100)}% of them` : ""}.` : ""}</div>
    ${scoreRow("Training", d.years.train, d.scores.train)}${scoreRow("Validation", d.years.validation, d.scores.validation)}${scoreRow("Locked test", d.years.holdout, d.scores.holdout)}
    ${d.checks?.length ? `<div class="desc"><b>Checks:</b> ${d.checks.map(c => `${esc(c.label)} ${c.passed ? "✓" : "✗"} (${esc(c.text)})`).join("; ")}.</div>` : ""}
    ${d.capacity ? `<div class="desc"><b>Capacity:</b> ${d.capacity.dollars != null ? `about ${money(d.capacity.dollars)} before its average trade is more than ${Math.round((d.capacity.share || 0.01) * 100)}% of ${esc(d.capacity.market)}'s median day of trading (shown only, not a rule)` : `not known: ${esc(d.capacity.note)}`}.</div>` : ""}
    ${d.factors ? `<div class="desc"><b>Skill or factor bet:</b> ${esc(d.factors)} Shown only, not a rule.</div>` : ""}
    ${d.monte_carlo ? `<div class="desc"><b>Monte Carlo:</b> ${d.monte_carlo.against === "cash" ? "made money above cash" : "beat SPY"} in ${Math.round((d.monte_carlo.edge_chance || 0) * 100)}% of 1,000 reshuffles of its validation years (needs ${Math.round(d.monte_carlo.need * 100)}%)${d.monte_carlo.without_lucky != null ? `; without its best 5% of trades it made ${ppct(d.monte_carlo.without_lucky)}` : ""}${d.monte_carlo.shuffled_drop != null ? `; the same trades in a bad order drop ${ppct(d.monte_carlo.shuffled_drop)}` : ""}.</div>` : ""}
    ${d.downturns ? `<div class="desc"><b>In sell-offs:</b> ${[...(d.downturns.crises || []), ...(d.downturns.locked || [])].map(c => `${esc(c.name)} ${ppct(c.growth)} vs SPY ${ppct(c.spy_growth)}`).join("; ") || "it wasn't trading during any of them"}.${d.downturns.regimes ? ` Sharpe on calm days ${sh(d.downturns.regimes.calm?.sharpe)}, on stressed days (SPY under its 200-day average) ${sh(d.downturns.regimes.stressed?.sharpe)}.` : ""}</div>` : ""}
    ${d.scores.holdout ? "" : `<div class="hint">The locked test only runs for strategies that pass every other rule, and once per idea: improved versions of an idea share its one result.</div>`}
    ${d.paper ? `<div class="desc"><b>Paper desk:</b> ${esc(cap(d.paper.status))}. <a href="#claude">See it on the Claude page</a>.</div>` : ""}
    ${d.parent ? `<div class="desc"><b>Improved from:</b> ${link(d.parent)} (validation Sharpe ${sh(d.parent.sharpe)})</div>` : ""}
    ${d.children.length ? `<div class="desc"><b>Improved versions:</b> ${d.children.map(x => `${link(x)} (${sh(x.sharpe)}, ${esc(R_PILL[x.status]?.[1] || "tested")})`).join(", ")}</div>` : ""}</div>`;
}
$("#rkind").onclick = e => { const b = e.target.closest("[data-k]"); if (!b) return; state.rkind = b.dataset.k; state.rsel = null; state.rshown = 50; $$("#rkind button").forEach(x => x.classList.toggle("on", x === b)); renderResearch().catch(showError("#rlist")); };
$("#rfilters").addEventListener("click", e => { const b = e.target.closest("[data-rs]"); if (!b) return; state.rstatus = b.dataset.rs; state.rsel = null; state.rshown = 50; renderResearch().catch(showError("#rlist")); });
$("#rfilters").addEventListener("change", e => { if (e.target.id !== "rsort") return; state.rsort = e.target.value; state.rsel = null; renderResearch().catch(showError("#rlist")); });
$("#v-research").addEventListener("click", e => {
  if (e.target.id === "rmore") { state.rshown += 50; return renderResearch().catch(showError("#rlist")); }
  const row = e.target.closest("[data-rid]");
  if (!row) return;
  e.preventDefault();
  state.rsel = Number(row.dataset.rid);
  $$("#rlist [data-rid]").forEach(x => x.style.background = Number(x.dataset.rid) === state.rsel ? "var(--soft)" : "");
  renderResearchDetail(state.rsel).catch(showError("#rside"));
});

// Routing

$("#period").onclick = e => { const b = e.target.closest("[data-p]"); if (!b) return; state.period = b.dataset.p; $$("#period button").forEach(x => x.classList.toggle("on", x === b)); renderHome().catch(showError("#home-body")); };
const showError = sel => err => { if (!/log in/i.test(err.message)) $(sel).innerHTML = `<div class="err">${esc(err.message)}</div>`; };
const views = {home: [renderHome, "#home-body"], claude: [renderClaude, "#claude-body"], research: [renderResearch, "#rlist"], strategies: [renderStrategies, "#slist"], activity: [renderActivity, "#alist"], preferences: [renderSettings, "#settings-body"], ...(window.TERMINAL_VIEW ? {terminal: window.TERMINAL_VIEW} : {})};
function route() {
  const v = (location.hash || "#home").slice(1), ok = views[v] ? v : "home";
  $$(".view").forEach(s => s.classList.toggle("on", s.id === "v-" + ok));
  $$("nav a").forEach(a => a.classList.toggle("on", a.dataset.v === ok));
  window.scrollTo(0, 0);
  views[ok][0]().catch(showError(views[ok][1]));
}
addEventListener("hashchange", route);
route();
