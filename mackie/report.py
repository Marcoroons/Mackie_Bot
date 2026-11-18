"""The morning report: one message covering both desks, last night's research and what it all cost.

Written by the code from what's already stored (no Claude call, so it's free). Sent to Telegram once a day after
REPORT_HOUR_UTC (default 12, about 7-8am in New York) and saved in agent_journal (kind "report", desk "all") for
the dashboard.
"""
from datetime import timedelta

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


def _crypto(crypto, prev):
    """Crypto account and BTC, compared with the numbers saved at the last report."""
    if crypto is None:
        return None
    try:
        equity = float(crypto.account()["equity"])
        btc = crypto.latest_prices(["BTC/USD"]).get("BTC/USD")
    except Exception as e:  # Alpaca down: the rest of the report still goes out
        return {"error": str(e)[:120]}
    return {"equity": equity, "btc": btc, "pct": _pct(equity, prev.get("crypto_equity")),
            "btc_pct": _pct(btc, prev.get("btc"))}


def build(store, settings, crypto=None):
    """Returns (report text, numbers to remember for tomorrow)."""
    from .research.factory import STATE as FACTORY
    from .research.optimise import near_misses

    t = now()
    since = t - timedelta(days=1)
    prev = store.get_state(STATE) or {}
    lines = [f"Daily report, {t:%a %d %b}"]

    s = _stocks(store, since)
    lines.append("")
    lines.append("Stocks desk: " + (f"${s['equity']:,.0f}, {_fmt(s['pct'])} in the last day (SPY {_fmt(s['spy_pct'])})"
                                   if s else "no account snapshots yet"))
    c = _crypto(crypto, prev) if settings.crypto_on else None
    if c and c.get("error"):
        lines.append(f"Crypto desk: couldn't read the account ({c['error']})")
    elif c:
        lines.append(f"Crypto desk: ${c['equity']:,.0f}, " + (f"{_fmt(c['pct'])} since the last report (BTC {_fmt(c['btc_pct'])})"
                     if c["pct"] is not None else "the change is tracked from the next report"))
    else:
        lines.append("Crypto desk: off")

    orders = [o for o in store.recent("orders", ts_col="submitted_at", since=since, limit=500)
              if o.get("bot") in ("claude", "claude-crypto") and o.get("status") != "rejected_by_risk"]
    lines.append("")
    if orders:
        lines.append(f"Trades ({len(orders)}):")
        for o in sorted(orders, key=lambda o: _as_time(o.get("submitted_at")))[:12]:
            desk = "crypto" if o["bot"] == "claude-crypto" else "stocks"
            why = str(o.get("reason") or "")[:90]
            lines.append(f"- {desk}: {o.get('side')} {o.get('symbol')}" + (f" ({why})" if why else ""))
    else:
        lines.append("Trades: none in the last day")

    for desk in ("stocks", "crypto"):
        review = next((j for j in store.recent("agent_journal", since=since, limit=300)
                       if j.get("kind") == "review" and (j.get("desk") or "stocks") == desk), None)
        if review:
            lines.append("")
            lines.append(f"{desk.capitalize()} review: {str(review['text']).strip()[:400]}")

    f = store.get_state(FACTORY) or {}
    last = f.get("last") or {}
    trials = store.rows("research_trials", order="id", desc=True, limit=2000)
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
    cost = {d: sum(float(r.get("cost") or 0) for r in runs if (r.get("desk") or "stocks") == d) for d in ("stocks", "crypto")}
    research = float(last.get("cost") or 0) if fresh else 0.0
    lines.append("")
    lines.append(f"Claude spend: ${cost['stocks'] + cost['crypto'] + research:.2f} (stocks ${cost['stocks']:.2f}, "
                 f"crypto ${cost['crypto']:.2f}, research ${research:.2f})")
    remember = {"crypto_equity": c.get("equity") if c else prev.get("crypto_equity"),
                "btc": c.get("btc") if c else prev.get("btc")}
    return "\n".join(lines), remember


def send_due(store, settings, crypto=None, hour=12, t=None):
    """Sends today's report once, after `hour` UTC. Returns the text, or None if it wasn't due."""
    from .notify import notify

    t = t or now()
    prev = store.get_state(STATE) or {}
    if t.hour < hour or prev.get("date") == t.date().isoformat():
        return None
    text, remember = build(store, settings, crypto)
    store.set_state(STATE, {**remember, "date": t.date().isoformat()})
    store.insert("agent_journal", {"ts": t, "kind": "report", "desk": "all", "text": text})
    title, _, body = text.partition("\n\n")
    notify(title, "Your daily report is ready. Tap to read it.", detail=body, store=store)
    return text
