"""The morning report: one message covering the stocks desk, last night's research and what it all cost.

Written by the code from what's already stored (no Claude call, so it's free). Sent to Telegram once a day after
REPORT_HOUR_UTC (default 12, about 7-8am in New York) and saved in agent_journal (kind "report", desk "all") for
the dashboard.
"""
from datetime import timedelta

from .scoreboard import line as scoreboard_line
from .store import _as_time, now

STATE = "daily_report"


def _pct(new, old):
    return 100 * (new / old - 1) if new and old else None


def _fmt(p):
    return "n/a" if p is None else f"{p:+.2f}%"


def _stocks(store, since):
    """Stocks account change over the last day, and SPY's, from the equity snapshots."""
    snaps = sorted(store.recent("equity_snapshots", since=since - timedelta(hours=6), limit=5000),
                   key=lambda r: _as_time(r.get("ts")))
    if len(snaps) < 2:
        return None
    before = [r for r in snaps if _as_time(r.get("ts")) <= since]
    first = before[-1] if before else snaps[0]  # the snapshot closest to 24 hours ago
    last = snaps[-1]
    return {"equity": float(last["equity"]), "pct": _pct(float(last["equity"]), float(first["equity"])),
            "spy_pct": _pct(last.get("spy_price"), first.get("spy_price"))}


SHOW = 8  # paper strategies listed by name; the rest are counted


def _strategy_of(order):
    return str(((order.get("details") or {}) if isinstance(order.get("details"), dict) else {}).get("strategy") or "").strip()


def being_tested(store, orders):
    """Lines saying which strategies are being tested and how: the Claude desk's playbook (judgment rules agreed in
    the desk chat, never backtested), the research strategies on the paper desk (run exactly as coded) and the
    shadow desk (failed one research rule, run to check that rule). `orders` are the desk's trades in the last day."""
    from .agent.trader import active_playbook
    from .paper import strategies

    out = ["Being tested:"]
    book = active_playbook(store)
    used = {}
    for o in orders:
        used[_strategy_of(o).lower()] = used.get(_strategy_of(o).lower(), 0) + 1
    if book:
        from .research.playbook_tests import label

        out.append("Claude desk playbook (agreed in the desk chat, run on Claude's judgment; each is backtested by "
                   "research, and paused if it fails):")
        for p in book:
            n = sum(v for k, v in used.items() if k and (k in p["name"].lower() or p["name"].lower() in k))
            out.append(f"- {p['name']} ({label(p)}): {n} trade{'' if n == 1 else 's'} in the last day")
    mine = used.get("", 0)
    if mine:
        out.append(f"- Claude's own calls (no playbook strategy): {mine} trade{'' if mine == 1 else 's'}")
    items = strategies(store)
    paper = sorted([s for s in items if s.get("status") in ("paper", "awaiting")],
                   key=lambda s: -float((s.get("stats") or {}).get("growth") or 0))
    if paper:
        out.append(f"Paper desk (passed every research rule, run exactly as coded): {len(paper)}")
        for s in paper[:SHOW]:
            st = s.get("stats") or {}
            perf = (f"{100 * st['growth']:+.1f}% vs SPY {100 * float(st.get('spy_growth') or 0):+.1f}%, "
                    f"{st.get('trades', 0)} trades" if st.get("growth") is not None else "no paper days yet")
            wait = ", waiting for your decision" if s.get("status") == "awaiting" else ""
            m = s.get("months", 0)
            out.append(f"- {s.get('name')} ({s.get('kind', 'swing')}, {m} month{'' if m == 1 else 's'} on paper): {perf}{wait}")
        if len(paper) > SHOW:
            out.append(f"- and {len(paper) - SHOW} more (Strategies page)")
    shadow = [s for s in items if s.get("status") == "shadow"]
    if shadow:
        out.append(f"Shadow desk (failed one research rule, run to check that rule): {len(shadow)}")
    if not (book or mine or paper or shadow):
        out.append("- nothing yet")
    from .agent.gate import latest

    g = latest(store)
    held = [c["name"] for c in (g or {}).get("calls", {}).values() if c["call"] == "hold"]
    if held:
        out.append(f"Gate ({g['date']}, market {g['reader']['state']}) held: " + ", ".join(held[:5])
                   + (f" and {len(held) - 5} more" if len(held) > 5 else ""))
    return out


def build(store, settings):
    """Returns (report text, numbers to remember for tomorrow: none since the crypto desk was parked)."""
    from .research.factory import STATE as FACTORY
    from .research.optimise import near_misses

    t = now()
    since = t - timedelta(days=1)
    lines = [f"Daily report, {t:%a %d %b}"]

    s = _stocks(store, since)
    lines.append("")
    lines.append("Stocks desk: " + (f"${s['equity']:,.0f}, {_fmt(s['pct'])} in the last day (SPY {_fmt(s['spy_pct'])})"
                                   if s else "no account snapshots yet"))
    board = scoreboard_line(store)
    if board:
        lines.append(board)
    from .executor import money_line

    money = money_line(store)
    if money:
        lines.append(money)

    orders = [o for o in store.recent("orders", ts_col="submitted_at", since=since, limit=500)
              if o.get("bot") == "claude" and o.get("status") != "rejected_by_risk"]
    lines.append("")
    if orders:
        lines.append(f"Trades ({len(orders)}):")
        for o in sorted(orders, key=lambda o: _as_time(o.get("submitted_at")))[:12]:
            why = str(o.get("reason") or "")[:90]
            tag = _strategy_of(o)
            lines.append(f"- {o.get('side')} {o.get('symbol')}" + (f" [{tag}]" if tag else "")
                         + (f" ({why})" if why else ""))
    else:
        lines.append("Trades: none in the last day")
    lines += [""] + being_tested(store, orders)

    review = next((j for j in store.recent("agent_journal", since=since, limit=300)
                   if j.get("kind") == "review" and (j.get("desk") or "stocks") == "stocks"), None)
    if review:
        lines.append("")
        lines.append(f"Stocks review: {str(review['text']).strip()[:400]}")

    f = store.get_state(FACTORY) or {}
    last = f.get("last") or {}
    from .trials import index

    trials = index(store)[:2000]
    fresh = bool(last.get("ts")) and _as_time(last["ts"]) >= since
    promoted = [x["name"] for x in trials if x.get("status") == "promoted" and x.get("ts") and _as_time(x["ts"]) >= since]
    lines.append("")
    if fresh:
        lines.append(f"Research: {last.get('tested', 0)} strategies tested, {last.get('improved', 0)} of them improved "
                     f"versions of near-misses; {len(near_misses(trials, 10_000))} near-misses left to optimise.")
    else:
        lines.append("Research: no batch finished in the last day.")
    lines.append("New on the paper desk: " + ", ".join(promoted) if promoted else "Nothing new passed every test.")
    from .paper import pipeline

    p = pipeline(store)
    lines.append(f"Paper desk: {p['on_paper']} running as coded, {p['awaiting']} waiting for your decision, "
                 f"{p['graduated']} approved.")

    runs = store.recent("agent_runs", since=since, limit=2000)
    stocks = sum(float(r.get("cost") or 0) for r in runs if (r.get("desk") or "stocks") == "stocks")
    research = float(last.get("cost") or 0) if fresh else 0.0
    lines.append("")
    lines.append(f"Claude spend: ${stocks + research:.2f} (stocks ${stocks:.2f}, research ${research:.2f})")
    return "\n".join(lines), {}


def send_due(store, settings, hour=12, t=None):
    """Sends today's report once, after `hour` UTC. Returns the text, or None if it wasn't due."""
    from .notify import notify

    t = t or now()
    prev = store.get_state(STATE) or {}
    if t.hour < hour or prev.get("date") == t.date().isoformat():
        return None
    text, remember = build(store, settings)
    store.set_state(STATE, {**remember, "date": t.date().isoformat()})
    store.insert("agent_journal", {"ts": t, "kind": "report", "desk": "all", "text": text})
    title, _, body = text.partition("\n\n")
    notify(title, "Your daily report is ready. Tap to read it.", detail=body, store=store)
    return text
