// Terminal page: charts, quotes, fundamentals, macro and news for any market (API: mackie/web/terminal.py).
// Loaded before app.js, which adds TERMINAL_VIEW to its views; everything here runs only once the page is opened.

const T = {symbol: "SPY", range: "6M", chart: null, ready: false, searchTimer: null, watch: [], amber: false};
try { T.symbol = localStorage.getItem("mackie-t-symbol") || T.symbol; T.range = localStorage.getItem("mackie-t-range") || T.range; T.amber = !!localStorage.getItem("mackie-t-amber"); } catch (e) {}

const T_RANGES = ["1D", "5D", "1M", "6M", "1Y", "5Y", "Max"];
const tnum = (v, d) => v == null ? "-" : Number(v).toLocaleString(undefined, {minimumFractionDigits: d ?? (Math.abs(v) >= 1000 ? 0 : 2), maximumFractionDigits: d ?? (Math.abs(v) >= 1000 ? 0 : Math.abs(v) < 1 ? 4 : 2)});
const tchg = v => v == null ? `<span class="m">-</span>` : `<span class="${v < 0 ? "r" : "g"}">${v > 0 ? "+" : ""}${(v * 100).toFixed(2)}%</span>`;
const tspark = (pts, w = 64, h = 20) => {
  const v = (pts || []).filter(x => x != null);
  if (v.length < 2) return "";
  const lo = Math.min(...v), hi = Math.max(...v), s = hi - lo || 1;
  const d = v.map((x, i) => `${(i / (v.length - 1) * w).toFixed(1)},${(h - 1 - (x - lo) / s * (h - 2)).toFixed(1)}`).join(" ");
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}"><polyline fill="none" stroke="${v[v.length - 1] >= v[0] ? "var(--green)" : "var(--red)"}" stroke-width="1.5" points="${d}"/></svg>`;
};
const terr = (sel, err) => { const el = document.querySelector(sel); if (el && !/log in/i.test(err.message)) el.innerHTML = `<div class="err">${esc(err.message)}</div>`; };

let chartLib = null;
function loadChartLib() {
  if (window.LightweightCharts) return Promise.resolve();
  return chartLib ||= new Promise((ok, fail) => {
    const s = document.createElement("script");
    s.src = "https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js";
    s.onload = ok; s.onerror = () => { chartLib = null; fail(new Error("Couldn't load the chart library.")); };
    document.head.appendChild(s);
  });
}

function tinit() {
  if (T.ready) return;
  T.ready = true;
  const view = document.getElementById("v-terminal");
  document.getElementById("t-ranges").innerHTML = T_RANGES.map(r => `<button data-r="${r}" class="${r === T.range ? "on" : ""}">${r}</button>`).join("");
  view.addEventListener("click", e => {
    const r = e.target.closest("[data-r]");
    if (r) { T.range = r.dataset.r; try { localStorage.setItem("mackie-t-range", T.range); } catch (x) {}
      $$("#t-ranges button").forEach(b => b.classList.toggle("on", b === r)); return drawChart().catch(err => terr("#t-chart", err)); }
    const open = e.target.closest("[data-sym]");
    if (open && !e.target.closest("[data-unwatch]")) { e.preventDefault(); return openSymbol(open.dataset.sym); }
    const un = e.target.closest("[data-unwatch]");
    if (un) return saveWatch(T.watch.filter(s => s !== un.dataset.unwatch));
    if (e.target.id === "t-watch-add") return saveWatch([...T.watch, T.symbol]);
    if (e.target.id === "t-idea-send") return sendIdea(e.target);
    if (e.target.id === "t-amber") return setAmber(!T.amber);
    if (e.target.id === "t-bt-run") return runBacktest();
    if (e.target.id === "t-bt-idea") { const box = document.getElementById("t-idea"); box.value = T.btIdea || ""; box.focus(); box.scrollIntoView({block: "center"}); }
  });
  view.addEventListener("change", e => { if (e.target.id === "t-bt-rule") drawBtForm(); });
  addEventListener("hashchange", () => document.documentElement.classList.toggle("amber", T.amber && location.hash === "#terminal"));
  setAmber(T.amber);
  loadBtRules().catch(err => terr("#t-bt-form", err));
  const box = document.getElementById("t-search");
  box.addEventListener("input", () => {
    clearTimeout(T.searchTimer);
    const q = box.value.trim();
    if (!q) return hideResults();
    T.searchTimer = setTimeout(() => api(`/terminal/search?q=${encodeURIComponent(q)}`).then(showResults).catch(() => hideResults()), 300);
  });
  box.addEventListener("keydown", e => {
    if (e.key === "Enter" && box.value.trim()) runCommand(box.value.trim());
    if (e.key === "Escape") hideResults();
  });
  document.addEventListener("click", e => { if (!e.target.closest(".tsearch")) hideResults(); });
  document.querySelectorAll("[data-theme-set]").forEach(b => b.addEventListener("click", () => { if (document.getElementById("v-terminal").classList.contains("on")) setTimeout(() => drawChart().catch(() => {}), 50); }));
}

// Command line: a ticker opens it; a few short commands do the rest (HELP lists them)

const T_HELP = [["AAPL", "open a ticker (any market: D05.SI, 7203.T, ^N225, GC=F, EURUSD=X)"], ["AAPL 1Y", "open it on a range (1D 5D 1M 6M 1Y 5Y MAX)"],
  ["NEWS AAPL", "its news"], ["FA AAPL", "its key numbers and yearly results"], ["BT AAPL TREND 10", "quick backtest: rule (TREND, CROSS, BREAKOUT, DIP, MOMENTUM) and years"],
  ["ADD AAPL / RM AAPL", "add to or remove from the watchlist"], ["MACRO", "US macro panel"], ["IDEA text", "send an idea to research"], ["AMBER", "black and amber screen on or off"], ["HELP", "this list"]];
const BT_ALIAS = {trend: "trend", cross: "cross", breakout: "breakout", dip: "mean_reversion", mean_reversion: "mean_reversion", momentum: "absolute_momentum", absolute_momentum: "absolute_momentum"};
const isTicker = w => /^[A-Za-z0-9.^=_-]{1,20}$/.test(w);
const scrollTo = id => document.getElementById(id).scrollIntoView({behavior: "smooth", block: "start"});

function cmdHint(html) { const el = document.getElementById("t-cmdhint"); el.innerHTML = html; el.hidden = !html; }

function runCommand(text) {
  const box = document.getElementById("t-search"), words = text.split(/\s+/), cmd = words[0].toUpperCase(), arg = words[1], rest = words.slice(1).join(" ");
  clearTimeout(T.searchTimer); box.value = ""; hideResults(); cmdHint("");
  const need = () => { cmdHint(`<b>${esc(cmd)}</b> needs a ticker, e.g. <code>${esc(cmd)} AAPL</code>`); };
  if (cmd === "HELP" || cmd === "?") return cmdHint(`<table class="thelp">${T_HELP.map(([c, d]) => `<tr><td><code>${esc(c)}</code></td><td>${esc(d)}</td></tr>`).join("")}</table>`);
  if (cmd === "AMBER") return setAmber(!T.amber);
  if (cmd === "MACRO") return scrollTo("t-macro");
  if (cmd === "IDEA") { const b = document.getElementById("t-idea"); b.value = rest; b.scrollIntoView({block: "center"}); return b.focus(); }
  if (cmd === "NEWS" || cmd === "N") { if (!arg) return need(); openSymbol(arg); return setTimeout(() => scrollTo("t-news"), 300); }
  if (cmd === "FA" || cmd === "DES") { if (!arg) return need(); openSymbol(arg); return setTimeout(() => scrollTo("t-profile"), 300); }
  if (cmd === "ADD") return saveWatch([...T.watch, (arg || T.symbol).toUpperCase()]);
  if (cmd === "RM") return saveWatch(T.watch.filter(s => s !== (arg || T.symbol).toUpperCase()));
  if (cmd === "BT") {
    if (arg && arg.toUpperCase() !== T.symbol) openSymbol(arg);
    const rule = BT_ALIAS[(words[2] || "").toLowerCase()], yrs = Number(words[3]);
    if (rule && document.getElementById("t-bt-rule")) { document.getElementById("t-bt-rule").value = rule; drawBtForm(); }
    if (yrs) document.getElementById("t-bt-years").value = yrs;
    scrollTo("t-bt");
    return setTimeout(() => runBacktest(), 200);
  }
  const rng = arg && T_RANGES.find(r => r.toUpperCase() === arg.toUpperCase());
  if (words.length <= 2 && isTicker(words[0]) && (words.length === 1 || rng)) {
    if (rng) { T.range = rng; $$("#t-ranges button").forEach(b => b.classList.toggle("on", b.dataset.r === rng)); }
    return openSymbol(words[0]);
  }
  api(`/terminal/search?q=${encodeURIComponent(text)}`).then(({items}) => items.length ? openSymbol(items[0].symbol) : cmdHint(`Nothing matches "${esc(text)}". Type <code>HELP</code> for commands.`)).catch(() => cmdHint("Search isn't working right now."));
}

function setAmber(on) {
  T.amber = !!on;
  try { localStorage.setItem("mackie-t-amber", T.amber ? "1" : ""); } catch (e) {}
  document.documentElement.classList.toggle("amber", T.amber && location.hash === "#terminal");
  const b = document.getElementById("t-amber"); if (b) b.classList.toggle("on", T.amber);
  if (T.chart) setTimeout(() => drawChart().catch(() => {}), 30);
  if (T.btResult) drawBt(T.btResult);
}

// Quick backtest panel

async function loadBtRules() { T.btRules = await api("/terminal/backtest"); drawBtForm(); }
function drawBtForm() {
  const sel = document.getElementById("t-bt-rule"), rule = sel ? sel.value : "trend", r = T.btRules.rules.find(x => x.rule === rule) || T.btRules.rules[0];
  const years = document.getElementById("t-bt-years")?.value || T.btRules.years.default, short = document.getElementById("t-bt-short")?.checked;
  document.getElementById("t-bt-form").innerHTML = `<label>Rule <select id="t-bt-rule" class="chip">${T.btRules.rules.map(x => `<option value="${x.rule}"${x.rule === r.rule ? " selected" : ""}>${esc(x.name)}</option>`).join("")}</select></label>
    ${r.params.map(p => `<label>${esc(p.name.replace(/_/g, " "))} <input type="number" class="tnum-in" data-bt-param="${p.name}" min="${p.low}" max="${p.high}" value="${p.default}"></label>`).join("")}
    <label>Years <input type="number" class="tnum-in" id="t-bt-years" min="${T.btRules.years.low}" max="${T.btRules.years.high}" value="${esc(years)}"></label>
    <label class="tcheck"><input type="checkbox" id="t-bt-short"${short ? " checked" : ""}> Short too</label>
    <button class="btn primary" id="t-bt-run">Test on ${esc(T.symbol)}</button>`;
}
async function runBacktest() {
  if (!T.btRules) return;
  const out = document.getElementById("t-bt-out"), params = {};
  document.querySelectorAll("[data-bt-param]").forEach(i => { params[i.dataset.btParam] = Number(i.value); });
  out.innerHTML = `<div class="loading">Testing ${esc(T.symbol)}...</div>`;
  try {
    T.btResult = await api(`/terminal/backtest/${encodeURIComponent(T.symbol)}`, {method: "POST", body: {rule: document.getElementById("t-bt-rule").value, params,
      years: Number(document.getElementById("t-bt-years").value), short: document.getElementById("t-bt-short").checked}});
    drawBt(T.btResult);
  } catch (err) { terr("#t-bt-out", err); }
}
function drawBt(d) {
  if (d.symbol !== T.symbol) return;
  T.btIdea = d.idea;
  const a = d.rule_stats, b = d.hold_stats, row = (l, f) => `<tr><td>${l}</td><td class="tnums">${f(a)}</td><td class="tnums">${f(b)}</td></tr>`;
  const p = v => v == null ? "-" : `${v > 0 ? "+" : ""}${(v * 100).toFixed(1)}%`;
  const date = t => new Date(t * 1000).toISOString().slice(0, 10);
  const maxAbs = Math.max(...d.yearly.flatMap(y => [Math.abs(y.rule), Math.abs(y.hold)]), 0.01);
  document.getElementById("t-bt-out").innerHTML = `<div class="desc"><b>${esc(d.explain)}</b> ${esc(d.from)} to ${esc(d.to)}, ${(d.cost * 100).toFixed(2)}% a side, ${d.trades.toLocaleString()} trades, in the market ${Math.round(d.in_market * 100)}% of days.</div>
    <div class="legend"><span style="--c:var(--accent)">The rule</span><span style="--c:var(--slate)">Buy and hold</span></div>
    ${chart([{points: d.curve.map(c => [date(c.t), c.rule]), color: "var(--accent)"}, {points: d.curve.map(c => [date(c.t), c.hold]), color: "var(--slate)", dashed: true}], {height: 180})}
    <div class="row tpair"><table class="ttable" style="flex:1"><thead><tr><th></th><th>Rule</th><th>Hold</th></tr></thead><tbody>
      ${row("Growth a year", s => p(s?.growth))}${row("Sharpe (not above cash)", s => s ? s.sharpe.toFixed(2) : "-")}${row("Swings a year", s => p(s?.vol).replace("+", ""))}${row("Worst drop", s => p(s?.worst_drop))}</tbody></table>
    <div class="tyears" style="flex:1">${d.yearly.map(y => `<div class="tyr"><span class="m">${y.year}</span><i class="${y.rule < 0 ? "neg" : ""}" style="width:${Math.abs(y.rule) / maxAbs * 45}%"></i><span class="tnums ${y.rule < 0 ? "r" : "g"}">${p(y.rule)}</span><span class="tnums m">${p(y.hold)}</span></div>`).join("")}</div></div>
    <div class="verdict" style="${d.beats_hold ? "" : "background:var(--soft);color:var(--ink)"}"><b>${d.beats_hold ? "Better than holding on risk-adjusted return" : "Not better than just holding"}</b>${esc(d.warning)}</div>
    ${d.idea ? `<button class="btn" id="t-bt-idea">Put this in the research idea box</button>` : ""}`;
}

function showResults({items}) {
  const el = document.getElementById("t-results");
  el.innerHTML = items.length ? items.map(i => `<a href="#terminal" data-sym="${esc(i.symbol)}"><b>${esc(i.symbol)}</b><span class="f">${esc(i.name)}</span><span class="m">${esc(i.exchange)} · ${esc(i.kind)}</span></a>`).join("")
    : `<div class="m" style="padding:10px">No matches. Press Enter to try it as a ticker.</div>`;
  el.hidden = false;
}
function hideResults() { const el = document.getElementById("t-results"); if (el) el.hidden = true; }

function openSymbol(sym) {
  T.symbol = String(sym).trim().toUpperCase();
  try { localStorage.setItem("mackie-t-symbol", T.symbol); } catch (e) {}
  document.getElementById("t-search").value = "";
  hideResults();
  drawSymbol();
  drawWatch(T.watchQuotes || []);
}

async function renderTerminal() {
  tinit();
  api("/terminal/markets").then(drawMarkets).catch(err => terr("#t-markets", err));
  api("/terminal/macro").then(drawMacro).catch(err => terr("#t-macro", err));
  loadWatch().catch(err => terr("#t-watch-list", err));
  drawSymbol();
}

function drawSymbol() {
  drawChart().catch(err => terr("#t-chart", err));
  api(`/terminal/profile/${encodeURIComponent(T.symbol)}`).then(drawProfile).catch(err => { terr("#t-profile", err); document.getElementById("t-title").innerHTML = `<h2>${esc(T.symbol)}</h2>`; });
  api(`/terminal/financials/${encodeURIComponent(T.symbol)}`).then(drawFinancials).catch(err => terr("#t-fin", err));
  api(`/terminal/news/${encodeURIComponent(T.symbol)}`).then(drawNews).catch(err => terr("#t-news", err));
  T.btResult = null;
  const out = document.getElementById("t-bt-out"); if (out) out.innerHTML = `<div class="empty">Pick a rule and press Test, or type <code>BT ${esc(T.symbol)} TREND 10</code>.</div>`;
  if (T.btRules) drawBtForm();
  document.getElementById("t-idea").placeholder = `e.g. Buy ${T.symbol} when it closes above its 50-day average and the VIX is falling.`;
}

function drawMarkets({tiles}) {
  const groups = [...new Set(tiles.map(t => t.group))];
  document.getElementById("t-markets").innerHTML = groups.map(g => `<div class="tgroup"><div class="tlabel">${esc(g)}</div>${tiles.filter(t => t.group === g).map(t =>
    `<a href="#terminal" class="ttile" data-sym="${esc(t.symbol)}"><div class="tn">${esc(t.name)}</div><div class="tv">${tnum(t.last)} ${tchg(t.change)}</div>${tspark(t.spark)}</a>`).join("")}</div>`).join("");
}

async function loadWatch() {
  const w = await api("/terminal/watchlist");
  T.watch = w.symbols; T.watchQuotes = w.quotes;
  drawWatch(w.quotes);
}
async function saveWatch(symbols) {
  try { const w = await api("/terminal/watchlist", {method: "PUT", body: symbols}); T.watch = w.symbols; T.watchQuotes = w.quotes; drawWatch(w.quotes); }
  catch (err) { toast(err.message); }
}
function drawWatch(quotes) {
  document.getElementById("t-watch-list").innerHTML = quotes.length ? quotes.map(q => `<a href="#terminal" class="twrow${q.symbol === T.symbol ? " on" : ""}" data-sym="${esc(q.symbol)}">
      <b class="f">${esc(q.symbol)}</b><span class="tnums">${tnum(q.last)}</span><span class="tnums tc">${tchg(q.change)}</span><button class="tx" data-unwatch="${esc(q.symbol)}" title="Remove">×</button></a>`).join("")
    : `<div class="empty">Nothing yet. Open a ticker and press "Add".</div>`;
  const add = document.getElementById("t-watch-add");
  add.textContent = `+ Add ${T.symbol}`;
  add.disabled = T.watch.includes(T.symbol);
}

function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
function sma(bars, n) {
  const out = []; let sum = 0;
  bars.forEach((b, i) => { sum += b.c; if (i >= n) sum -= bars[i - n].c; if (i >= n - 1) out.push({time: b.t, value: sum / n}); });
  return out;
}

async function drawChart() {
  const el = document.getElementById("t-chart");
  el.innerHTML = `<div class="loading">Loading chart...</div>`;
  const [d] = await Promise.all([api(`/terminal/chart/${encodeURIComponent(T.symbol)}?range=${T.range}`), loadChartLib()]);
  if (d.symbol !== T.symbol) return;
  el.innerHTML = "";
  if (T.chart) { T.chart.remove(); T.chart = null; }
  const LC = window.LightweightCharts;
  const line = cssVar("--line"), up = cssVar("--green"), down = cssVar("--red");
  const chart = LC.createChart(el, {autoSize: true, layout: {background: {color: "transparent"}, textColor: cssVar("--muted"), fontFamily: "Inter, sans-serif"},
    grid: {vertLines: {color: line}, horzLines: {color: line}}, rightPriceScale: {borderColor: line}, crosshair: {mode: 0},
    timeScale: {borderColor: line, timeVisible: d.intraday, secondsVisible: false}});
  const candles = chart.addCandlestickSeries({upColor: up, downColor: down, borderUpColor: up, borderDownColor: down, wickUpColor: up, wickDownColor: down});
  candles.setData(d.bars.map(b => ({time: b.t, open: b.o, high: b.h, low: b.l, close: b.c})));
  const vol = chart.addHistogramSeries({priceScaleId: "vol", priceFormat: {type: "volume"}, lastValueVisible: false, priceLineVisible: false});
  chart.priceScale("vol").applyOptions({scaleMargins: {top: 0.82, bottom: 0}});
  vol.setData(d.bars.map(b => ({time: b.t, value: b.v, color: b.c >= b.o ? up + "55" : down + "55"})));
  const legend = [];
  if (!d.intraday) {
    [[50, T.amber ? "#4FC3F7" : cssVar("--accent")], [200, cssVar("--amber")]].forEach(([n, color]) => {
      const pts = sma(d.bars, n);
      if (pts.length) { chart.addLineSeries({color, lineWidth: 1.5, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false}).setData(pts); legend.push(`<span style="--c:${color}">${n}-bar average</span>`); }
    });
  }
  chart.timeScale().fitContent();
  T.chart = chart;
  const last = d.bars[d.bars.length - 1], hi = Math.max(...d.bars.map(b => b.h)), lo = Math.min(...d.bars.map(b => b.l));
  document.getElementById("t-chart-foot").innerHTML = `<div class="legend">${legend.join("")}</div><span class="grow"></span>
    <span class="m tnums">${T.range}: ${tchg(d.change)} · high ${tnum(hi)} · low ${tnum(lo)} · ${esc(d.interval)} bars · last ${new Date(last.t * 1000).toLocaleString([], {month: "short", day: "numeric", hour: d.intraday ? "2-digit" : undefined, minute: d.intraday ? "2-digit" : undefined})}</span>`;
}

function drawProfile(p) {
  if (p.symbol !== T.symbol) return;
  document.getElementById("t-title").innerHTML = `<div><h2>${esc(p.name)} <span class="m tsym">${esc(p.symbol)}</span></h2>
    <div class="m tmeta">${[p.exchange, p.currency, p.sector, p.country].filter(Boolean).map(esc).join(" · ")}</div></div>
    <div class="tprice"><b class="tnums">${tnum(p.price)}</b> ${tchg(p.change)}<div class="m tmeta">today, delayed</div></div>`;
  document.getElementById("t-profile").innerHTML = `<h3>Key numbers</h3>${p.stats.length ? `<div class="tstats">${p.stats.map(s => `<div><div class="k">${esc(s.label)}</div><div class="v tnums">${esc(s.value)}</div></div>`).join("")}</div>` : `<div class="empty">No company numbers for this one (indexes, currencies and futures don't have them).</div>`}
    ${p.analysts ? `<div class="desc">Analysts (${esc(p.analysts.count ?? "?")}): average target ${tnum(p.analysts.target)} ${esc(p.currency)}, view "${esc(String(p.analysts.view).replace(/_/g, " "))}". Shown only: analyst targets are a weak signal.</div>` : ""}
    ${p.about ? `<details class="desc"><summary>About</summary>${esc(p.about)}</details>` : ""}`;
}

function drawFinancials(f) {
  if (f.symbol !== T.symbol) return;
  document.getElementById("t-fin").innerHTML = `<h3>Yearly results</h3>${f.rows.length ? `<table class="ttable"><thead><tr><th></th>${f.years.map(y => `<th>${esc(y)}</th>`).join("")}</tr></thead>
    <tbody>${f.rows.map(r => `<tr><td>${esc(r.label)}</td>${r.values.map(v => `<td class="tnums">${esc(v ?? "-")}</td>`).join("")}</tr>`).join("")}</tbody></table>` : `<div class="empty">No yearly results for this one.</div>`}`;
}

function drawNews({symbol, items}) {
  if (symbol !== T.symbol) return;
  document.getElementById("t-news").innerHTML = `<h3>News: ${esc(symbol)}</h3>${items.length ? items.map(n => `<div class="tnewsrow"><a href="${esc(n.url)}" target="_blank" rel="noopener noreferrer">${esc(n.headline)}</a>
    <div class="m tmeta">${esc(n.source)}${n.ts ? ` · ${new Date(n.ts).toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"})}` : ""}</div></div>`).join("") : `<div class="empty">No recent news.</div>`}`;
}

function drawMacro({items}) {
  document.getElementById("t-macro").innerHTML = `<h3>US macro ${info("From FRED, the St. Louis Fed's free data service. Rates and spreads update daily; inflation, jobs and unemployment monthly.")}</h3>${items.map(m => m.error ? `<div class="tmrow"><span class="f">${esc(m.name)}</span><span class="m">unavailable</span></div>`
    : `<div class="tmrow"><span class="f">${esc(m.name)}<div class="m tmeta">${esc(m.date)}${m.year_ago != null ? ` · a year ago ${tnum(m.year_ago, 2)}${m.unit === "k" ? "k" : "%"}` : ""}</div></span>${tspark(m.spark, 56, 18)}<b class="tnums">${tnum(m.value, m.unit === "k" ? 0 : 2)}${m.unit === "k" ? "k" : "%"}</b></div>`).join("")}`;
}

async function sendIdea(btn) {
  const box = document.getElementById("t-idea"), text = box.value.trim();
  if (!text) return toast("Write the idea first.");
  btn.disabled = true;
  try { await api("/ideas", {method: "POST", body: {text: `${text} (from the Terminal, looking at ${T.symbol})`}}); box.value = ""; toast("Saved in the idea box on the Research page."); }
  catch (err) { toast(err.message); }
  btn.disabled = false;
}

window.TERMINAL_VIEW = [renderTerminal, "#t-chart"];
