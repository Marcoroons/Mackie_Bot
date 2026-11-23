"""What each page of the website shows, built from the Supabase tables."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from ..store import now

ET = ZoneInfo("America/New_York")
PERIODS = {"1W": 7, "1M": 30, "1Y": 365, "All": None}
CHART_POINTS = 240  # most points on Home's chart, whatever the period
# Who placed an order. The first three are the old code bots (removed in Nov 2026); their past orders keep the names.
BOT_NAMES = {"intraday": "Minute trader", "weekly": "Weekly rotation", "news": "News reader", "claude": "Claude",
             "strategies": "Approved strategies"}


def _t(v):
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t


def _today_start():
    return datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _order_row(o, s):
    side = (o.get("side") or "").lower()
    qty, notional = _num(o.get("qty")), _num(o.get("notional"))
    what = f"{abs(qty):g} {o['symbol']}" if qty else f"${notional:,.0f} of {o['symbol']}" if notional else o["symbol"]
    label = {"sell_short": "SHORT", "close": "CLOSE"}.get(side, "BUY" if "buy" in side else "SELL")
    return {"side": label, "what": what, "bot": BOT_NAMES.get(o.get("bot"), o.get("bot")),
            "ts": str(o.get("submitted_at")), "status": o.get("status"), "reason": o.get("reason"),
            "amount": notional}


def loss_used(value, last_equity, s):
    """How much of today's loss limit is used: 0 = none, 1 = the limit is hit and new trades stop for the day."""
    if not last_equity or value is None:
        return 0.0
    return max(0.0, -(value - last_equity) / last_equity) / s.daily_loss_limit


def held_at(store, stamp):
    """The positions saved with the account snapshot taken at `stamp` (the worker saves both with the same time).
    None are saved while nothing is held, so the newest saved positions can be older than the newest snapshot."""
    at = _t(stamp)
    return [p for p in store.recent("position_snapshots", "ts", since=at.to_pydatetime(), limit=200) if _t(p["ts"]) == at]


class _KeySnapshots:
    """The store as money_split (mackie/executor.py) reads it. It asks for the whole account history, which Supabase
    cuts to the newest 1,000 snapshots (about two and a half trading days), so "this month" and "since start" were
    measured from a few days ago. It only uses four of those rows: the first ever, the last before this month, the
    last before today and the newest. This answers that one read with exactly those, in four small requests."""

    def __init__(self, store, t):
        self.store = store
        self.day = t.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0)

    def __getattr__(self, name):
        return getattr(self.store, name)

    def recent(self, table, ts_col="ts", since=None, limit=500, **more):
        if table != "equity_snapshots" or since is not None or more:
            return self.store.recent(table, ts_col, since=since, limit=limit, **more)
        read = self.store.recent
        rows = (read(table, ts_col, limit=1) + read(table, ts_col, before=self.day, limit=1)
                + read(table, ts_col, before=self.day.replace(day=1), limit=1)
                + self.store.rows(table, order=ts_col, limit=1))
        return list({r.get("id", i): r for i, r in enumerate(rows)}.values())


def home(store, s, period="1M"):
    days = PERIODS.get(period, 30)
    at = now()
    since = at - timedelta(days=days) if days else None
    # The whole period, thinned as it is read: the worker saves a value every minute the market is open, and
    # Supabase returns at most 1,000 rows a request, so reading every row only ever reached back a few days.
    eq = store.sample("equity_snapshots", "ts", since=since, n=CHART_POINTS, columns="id,ts,equity,spy_price,last_equity")
    out = {"period": period}
    orders = [o for o in store.recent("orders", "submitted_at", limit=50) if o.get("status") != "rejected_by_risk"]
    today = [o for o in orders if _t(o["submitted_at"]) >= _today_start()]
    out["trades"] = [_order_row(o, s) for o in (today or orders)[:8]]
    out["trades_are_today"] = bool(today)
    rounds = store.recent("research_rounds", "ts", limit=1)
    out["claude"] = rounds[0]["notes"][:600] if rounds and rounds[0].get("notes") else None
    try:  # where the money comes from: the Claude desk and each approved strategy (mackie/executor.py)
        from ..executor import money_split

        out["money"] = money_split(_KeySnapshots(store, at), at)
    except Exception as e:  # the split is nice to have; the home page must still load
        out["money"] = {"error": str(e)[:200]}
    if not eq:
        out["empty"] = True
        return out
    first, last = eq[0], eq[-1]
    value, start = _num(last["equity"]), _num(first["equity"])
    spy0, spy1 = _num(first.get("spy_price")), _num(last.get("spy_price"))
    spy_value = start * spy1 / spy0 if spy0 and spy1 else None
    curve = []
    for r in eq:
        spy = _num(r.get("spy_price"))
        curve.append([str(r["ts"]), _num(r["equity"]), start * spy / spy0 if spy and spy0 else None])
    last_equity = _num(last.get("last_equity"))
    today_pl = value - last_equity if last_equity else None
    out.update({"value": value, "start": start, "change": value / start - 1 if start else None,
                "spy_value": spy_value, "spy_change": spy_value / start - 1 if spy_value and start else None,
                "curve": curve, "today_pl": today_pl, "trades_today": len(today),
                "risk_used": loss_used(value, last_equity, s),
                "open_positions": len(held_at(store, last["ts"])), "since": str(first["ts"])})
    return out


def activity(store, s, days=1):
    since = now() - timedelta(days=days)
    items = []
    for o in store.recent("orders", "submitted_at", since=since, limit=500):
        row = _order_row(o, s)
        if o.get("status") == "rejected_by_risk":
            items.append({"ts": row["ts"], "kind": "alert", "icon": "!", "tone": "a",
                          "title": f"Blocked a {row['side'].lower()} of {o['symbol']}",
                          "detail": f"{row['bot']}: {o.get('reason') or 'risk limit'}"})
        else:
            verb = {"BUY": "Bought", "SHORT": "Shorted", "CLOSE": "Closed"}.get(row["side"], "Sold")
            items.append({"ts": row["ts"], "kind": "trade", "icon": "↑" if row["side"] == "BUY" else "↓",
                          "tone": "g" if row["side"] == "BUY" else "r",
                          "title": f"{verb} {row['what']}",
                          "detail": f"{row['bot']}: {o.get('reason') or ''}".strip(": "),
                          "amount": row["amount"]})
    for r in store.recent("agent_runs", "ts", since=since, limit=300):
        if r.get("status") in ("ok", "refused", "error") and (r.get("kind") != "check" or r.get("actions")
                                                              or r.get("status") != "ok"):
            title = {"open": "Claude planned the day", "review": "Claude reviewed the day"}.get(
                r.get("kind"), "Claude checked the market")
            items.append({"ts": str(r["ts"]), "kind": "research", "icon": "✦", "tone": "r" if r["status"] == "error" else "ac",
                          "title": title if r["status"] == "ok" else f"{title} (problem)",
                          "detail": (r.get("summary") or "")[:400]})
    for r in store.recent("research_rounds", "ts", since=since, limit=50):
        items.append({"ts": str(r["ts"]), "kind": "research", "icon": "✦", "tone": "ac",
                      "title": "Claude finished a research round", "detail": (r.get("notes") or "")[:300]})
    for h in (store.get_state("settings") or {}).get("history", []):
        if _t(h["ts"]) >= since:
            items.append({"ts": h["ts"], "kind": "change", "icon": "⚙", "tone": "ac", "title": "You changed settings",
                          "detail": "; ".join(h.get("changes", []))})
    items.sort(key=lambda i: _t(i["ts"]), reverse=True)
    trades = [i for i in items if i["kind"] == "trade"]
    return {"items": items[:300], "summary": {"trades": len(trades), "blocked": sum(i["title"].startswith("Blocked") for i in items),
                                              "failed_runs": sum(i["title"].endswith("(problem)") for i in items)}}


def claude_page(store, s, broker=None):
    """Everything the Claude page shows: its plan, decisions with reasons, lessons, positions and what it costs."""
    from ..agent.trader import et_day_start, proposals, spent_today
    from .status import month_spend  # reads every run this month, however many: one request stops at 1,000

    day = et_day_start()
    journal = store.recent("agent_journal", limit=300)
    plans = [j for j in journal if j.get("kind") == "plan" and (j.get("desk") or "stocks") == "stocks"]
    runs = [r for r in store.recent("agent_runs", limit=120)
            if r.get("kind") != "chat" and (r.get("desk") or "stocks") == "stocks"][:60]  # the crypto desk is parked
    trades = [dict(_order_row(o, s), details=o.get("details")) for o in store.recent("orders", "submitted_at", limit=300)
              if o.get("bot") == "claude"][:40]
    state = store.get_state("claude")
    mine = state.get("positions", {})
    positions = []
    if broker is not None:
        try:
            from ..executor import desk_view

            for sym, p in desk_view(store, broker.positions()).items():  # the desk's own shares only
                m = mine.get(sym, {})
                positions.append({"symbol": sym, "qty": p["qty"], "side": "short" if p["qty"] < 0 else "long",
                                  "price": p["current_price"], "entry": p["avg_entry_price"], "pl": p["unrealized_pl"],
                                  "value": p["market_value"], "hold": m.get("hold"), "stop": m.get("stop"),
                                  "target": m.get("target"), "reason": m.get("reason"), "opened": m.get("opened")})
        except Exception as e:  # Alpaca down: the page still shows the journal
            positions = [{"error": str(e)[:200]}]
    last = runs[0] if runs else None
    return {
        "mode": s.trader_mode, "share": s.claude_share, "configured": bool(s.anthropic_key),
        "approval_mode": s.approval_mode,
        "instructions": store.get_state("claude_instructions") or {},
        "playbook": (store.get_state("claude_playbook") or {}).get("strategies") or [],
        "proposals": [{k: v for k, v in p.items() if k != "agent_run"} for p in proposals(store, limit=40)],
        "every_minutes": s.agent_every_minutes, "model": s.claude_model,
        "plan": plans[0] if plans and _t(plans[0]["ts"]) >= day else None,
        "last_plan": plans[0] if plans else None,
        "notes": [j for j in journal if j.get("kind") == "note"][:20],
        "lessons": [j for j in journal if j.get("kind") == "lesson"][:30],
        "runs": [{**{k: r.get(k) for k in ("id", "ts", "kind", "status", "summary", "actions", "cost", "tool_calls")},
                  "desk": r.get("desk") or "stocks"} for r in runs],
        "scoreboard": _scoreboard(store),
        "research": _factory(store, s),
        "paper": _paper_desk(store, s),
        "limit_proposals": _limit_proposals(store),
        "market": _market_card(store, s),
        "report": next(({"ts": j.get("ts"), "text": j.get("text")} for j in journal if j.get("kind") == "report"), None),
        "last_run": last and {"ts": last.get("ts"), "kind": last.get("kind"), "status": last.get("status"), "desk": last.get("desk") or "stocks"},
        "trades": trades, "positions": positions,
        "spend": {"today": spent_today(store), "cap": s.agent_daily_spend, "month": month_spend(store)["desk"]},
    }


def _scoreboard(store):
    """The Claude desk's 3-month test against SPY (mackie/scoreboard.py), or None before its first nightly run."""
    from ..scoreboard import STATE

    sb = store.get_state(STATE) or {}
    return sb if sb.get("start") else None


def _thin(points, keep=120):
    """Every nth point of a chart series, always keeping the last one."""
    if len(points) <= keep:
        return points
    step = -(-len(points) // keep)
    out = points[::step]
    return out if out[-1] == points[-1] else out + [points[-1]]


def _market_card(store, s):
    from ..market import current, exposure_cap

    g = current(store)
    if not g:
        return None
    try:  # the market reader (mackie/regime.py) and the gate's calls on it (mackie/agent/gate.py)
        from ..regime import current as reader

        read = reader(store)
        from ..agent.gate import latest

        night = latest(store)
        if read and night:
            read["gate"] = {"date": night["date"], "summary": night.get("summary"), "of": len(night["calls"]),
                            "held": [{"name": c["name"], "why": c["why"], "applied": c["applied"]}
                                     for c in night["calls"].values() if c["call"] == "hold"]}
    except Exception:
        read = None
    return {**g, "max_exposure": s.max_exposure, "exposure_now": exposure_cap(s, store), "reader": read}


def _limit_proposals(store):
    from ..limits import proposals, show

    items = sorted(proposals(store), key=lambda p: p["ts"], reverse=True)
    recent = [p for p in items if p["status"] == "pending"] + [p for p in items if p["status"] != "pending"][:5]
    return [{**p, "current_text": show(p["key"], p["current"]), "value_text": show(p["key"], p["value"])} for p in recent]


def _paper_desk(store, s):
    from ..allocator import current as current_allocation
    from ..executor import fills_vs_backtest
    from ..paper import needs, pipeline, strategies

    fills, alloc = fills_vs_backtest(store), current_allocation(store)
    items = []
    for x in strategies(store):
        if str(x["status"]).startswith("shadow"):  # shadows are shown on the Research page's rule checks
            continue
        if x["status"] in ("retired", "declined") and x.get("decided", "") < (now() - timedelta(days=30)).isoformat():
            continue
        st = x.get("stats") or {}
        months, trades = needs(s, x["kind"])
        items.append({"id": x["id"], "name": x["name"], "kind": x["kind"], "status": x["status"],
                      "started": x["started"], "months": x.get("months", 0), "months_needed": months,
                      "trades": st.get("trades", 0), "trades_needed": trades, "growth": st.get("growth"),
                      "band": st.get("band"), "in_range": st.get("in_range"), "worst_drop": st.get("worst_drop"),
                      "holdings": st.get("holdings", {}), "reason": x.get("reason"), "error": x.get("error"),
                      "trial_id": x.get("trial_id"), "sharpe": st.get("sharpe"), "spy_growth": st.get("spy_growth"),
                      "equity": _thin(st.get("equity") or []), "spy_equity": _thin(st.get("spy_equity") or []),
                      "monte_carlo": st.get("monte_carlo"), "fan_low": st.get("fan_low") or [],
                      "fan_high": st.get("fan_high") or [],
                      "allocation": (alloc.get("weights") or {}).get(str(x["id"])),
                      "allocation_reason": (alloc.get("reasons") or {}).get(str(x["id"])),
                      "fills": fills.get(str(x["id"]))})
    order = {"awaiting": 0, "paper": 1, "graduated": 2, "retired": 3, "declined": 3}
    return {"strategies": sorted(items, key=lambda i: (order.get(i["status"], 9), i["started"])),
            "pipeline": pipeline(store)}


def _factory(store, s):
    from ..research.factory import STATE
    from ..research.intraday import is_day
    from ..research.optimise import near_misses
    from ..trials import index

    state = store.get_state(STATE) or {}
    trials = index(store)
    by_id = {t.get("id"): t for t in trials}
    sharpe = lambda t: (t.get("validation") or {}).get("sharpe")  # noqa: E731
    better = [{"name": t["name"], "parent": by_id[t["parent_id"]]["name"], "how": t.get("origin"),
               "before": round(sharpe(by_id[t["parent_id"]]), 2), "after": round(sharpe(t), 2)}
              for t in trials if t.get("parent_id") in by_id and sharpe(t) is not None
              and sharpe(by_id[t["parent_id"]]) is not None and sharpe(t) > sharpe(by_id[t["parent_id"]])]
    return {"per_day": s.research_per_day, "model": s.research_model, "waiting": bool(state.get("batch_id")),
            "last": state.get("last"), "total_tested": len(trials),
            "day_tested": sum(1 for t in trials if is_day(t)), "day_near_misses": len(near_misses(trials, 10_000, kind="day")),
            "near_misses": len(near_misses(trials, 10_000)), "improved_versions": sum(1 for t in trials if t.get("parent_id")),
            "improvements": sorted(better, key=lambda b: b["after"] - b["before"], reverse=True)[:5],
            "promoted": [{"name": t["name"], "ts": t.get("ts")} for t in trials if t.get("status") == "promoted"][:10]}


# Research: every strategy tested, for browsing (the website's Research page)

def _kind(t):
    from ..research.intraday import is_day

    return "day" if is_day(t) else "swing"


def _research_row(t, rank=None, paper=None):
    from ..research.loop import why_failed
    from ..research.optimise import REASONS

    tr, v = t.get("train") or {}, t.get("validation") or {}
    failed = why_failed(t)
    return {"id": t.get("id"), "name": t.get("name"), "kind": _kind(t), "origin": t.get("origin") or "claude",
            "parent_id": t.get("parent_id"), "status": t.get("status"), "failed_at": failed,
            "why": "passed every test" if t.get("status") == "promoted" else _borrowed_fail(t) or REASONS.get(failed, ""),
            "ts": t.get("ts"), "train_sharpe": tr.get("sharpe"), "sharpe": v.get("sharpe"),
            "spy_sharpe": v.get("spy_sharpe"), "dsr": t.get("dsr"), "trades": v.get("trades"),
            "monte_carlo": t.get("monte_carlo"), "downturns": t.get("downturns"),
            "rank": rank, "paper": paper}


def _locked(t):
    return (t.get("checks") or {}).get("locked") or None


def _borrowed_fail(t):
    """Why a version stopped at the locked test without taking it: its idea had already failed it."""
    x = _locked(t)
    if x and not x.get("passed") and t.get("failed_at") == "holdout":
        return (f"it passed every other test, but its idea's one locked test was already taken by "
                f"{x.get('name') or 'an earlier version'}, which failed")
    return None


def _locked_note(t):
    """For a winner that never took the locked test itself: whose result stands for it."""
    x = _locked(t)
    if x and x.get("passed"):
        return (f"Locked test: not run again. An idea gets it once, and {x.get('name') or 'an earlier version'} "
                "already passed it; this version was compared with that winner instead.")
    return None


def _ranks(trials):
    """Each trial's place among its own kind by validation Sharpe: share of others it beats (0 to 1)."""
    out = {}
    for kind in ("swing", "day"):
        mine = sorted((t for t in trials if _kind(t) == kind and (t.get("validation") or {}).get("sharpe") is not None),
                      key=lambda t: t["validation"]["sharpe"])
        for i, t in enumerate(mine):
            out[t.get("id")] = {"beats": round(i / max(len(mine) - 1, 1), 3), "place": len(mine) - i, "of": len(mine)}
    return out


def _on_paper(store):
    from ..paper import strategies

    return {x.get("trial_id"): {"id": x["id"], "status": x["status"]} for x in strategies(store) if x.get("trial_id")}


def research_list(store, kind="all", status="all", q="", sort="validation", offset=0, limit=50):
    """Every strategy tested, filtered and sorted, with counts for the filter chips."""
    from ..research.optimise import near_misses
    from ..trials import full, index

    trials = index(store)  # the small columns of every trial: enough to filter, sort, rank and count
    ranks, paper = _ranks(trials), _on_paper(store)
    near = {t["id"] for t in near_misses(trials, len(trials))}

    def keep(t):
        if kind in ("swing", "day") and _kind(t) != kind:
            return False
        if status == "promoted" and t.get("status") != "promoted":
            return False
        if status == "near" and t.get("id") not in near:
            return False
        if status == "failed" and (t.get("status") == "promoted" or t.get("id") in near):
            return False
        if status == "improved" and not t.get("parent_id"):
            return False
        return not q or q.lower() in str(t.get("name") or "").lower()

    picked = [t for t in trials if keep(t)]
    keys = {"validation": lambda t: (t.get("validation") or {}).get("sharpe") or -99,
            "edge": lambda t: ((t.get("validation") or {}).get("sharpe") or -99) - ((t.get("validation") or {}).get("spy_sharpe") or 0),
            "newest": lambda t: t.get("id") or 0}
    picked.sort(key=keys.get(sort, keys["validation"]), reverse=True)
    counts = {"all": len(trials), "swing": sum(_kind(t) == "swing" for t in trials),
              "day": sum(_kind(t) == "day" for t in trials),
              "promoted": sum(t.get("status") == "promoted" for t in trials), "near": len(near),
              "improved": sum(1 for t in trials if t.get("parent_id"))}
    shown = picked[offset:offset + limit]
    whole = full(store, [t.get("id") for t in shown])  # every column, for just the rows on this page
    return {"total": len(picked), "counts": counts,
            "items": [{**_research_row(whole.get(t.get("id"), t), ranks.get(t.get("id")), paper.get(t.get("id"))),
                       "near": t.get("id") in near} for t in shown]}


def _checks(t):
    """The rules a trial reached, in order, with the numbers behind them: [{rule, label, passed, text}].
    Trials scored before a rule existed just don't list it."""
    from ..research.checks import LABELS

    c, out = t.get("checks") or {}, []

    def add(rule, x, text):
        out.append({"rule": rule, "label": LABELS[rule], "passed": bool(x.get("passed")), "text": text})

    if c.get("money"):
        x = c["money"]
        what = "growth" if _kind(t) == "day" else "above cash"
        add("money", x, f"{x['edge']:+.1%} a year {what} in the validation years (needs {x['need']:+.0%})")
    if c.get("walk_forward"):
        x = c["walk_forward"]
        add("walk_forward", x, "training Sharpe not above 0, nothing to compare" if x["ratio"] is None else
            f"validation Sharpe is {x['ratio']:.0%} of the training Sharpe {x['train_sharpe']:.2f} (needs {x['need']:.0%})")
    if c.get("consistency"):
        x = c["consistency"]
        add("consistency", x, f"ahead in {x['good_years']} of {x['years']} training and validation years (needs more than half)")
    if c.get("params"):
        x = c["params"]
        add("params", x, f"{x['count']} settings that could be tuned (at most {x['max']})")
    if c.get("prop"):
        x = c["prop"]
        add("prop", x, "too little history to judge" if x["edge"] is None else
            f"at {x['size']:.0%} size (worst day {x.get('worst_day', 0):.1%}, worst drop {x.get('worst_drop', 0):.1%} at "
            f"full size; limits {x['daily_limit']:.0%} a day and {x['drawdown_limit']:.0%} in total, 80% used) it earns "
            f"{x['edge']:+.1%} a year in the validation years (needs {x['need']:+.0%})" + _challenge(x))
    if c.get("costs"):
        x = c["costs"]
        add("costs", x, "no validation result at double costs" if x["sharpe"] is None else
            f"at {x['multiple']:g}x costs, validation Sharpe {x['sharpe']:.2f} vs SPY {x['spy_sharpe']:.2f}"
            + (f" (needs over {x['need']:.2f})" if x.get("need") is not None and x["need"] > x["spy_sharpe"] else ""))
    if c.get("locked"):
        x = c["locked"]
        add("holdout", x, f"not run again: an idea gets the locked test once, and {x.get('name') or 'an earlier version'} "
            f"already took it and {'passed' if x.get('passed') else 'failed'}. "
            + ("This version was compared with the idea's winner instead." if x.get("passed") else
               "Later versions of a failed idea stop here."))
    return out


def _challenge(x):
    """The prop rule's shown-only extras as the end of its sentence: the challenge replay, the best day, the markets
    the firm can't trade. Empty for trials tested before they existed."""
    out, ch = "", x.get("challenge")
    if ch:
        took = f", taking about {ch['median_days'] / 21:.0f} months" if ch.get("median_days") else ""
        out += (f". Started on each of {ch['starts']} months of its history as a {x.get('firm') or 'prop'} challenge "
                f"(+{ch['targets'][0]:.0%}, then +{ch['targets'][1]:.0%}), it passed {ch['passed']:.0%}{took}, broke a "
                f"limit {ch['failed']:.0%} and ran out of history {ch['unfinished']:.0%}")
    if x.get("best_day") is not None:
        out += f". Its best day was {x['best_day']:.0%} of its validation profit (firms with a best-day rule allow 50%)"
    if x.get("unmapped"):
        out += f". The firm has no market for {', '.join(x['unmapped'])}, so it can't run there as coded"
    return out


def _factors(t):
    """The factor check in one sentence (None for a trial that never got one)."""
    from ..research.factors import words

    f = (t.get("checks") or {}).get("factors")
    try:
        return words(f) if f else None
    except Exception:
        return None


def research_detail(store, trial_id):
    """One strategy: what it does, every score, how it ranks, where it came from and what came of it."""
    from ..research import factory, intraday
    from ..trials import full, index

    t = full(store, [trial_id]).get(trial_id)  # read by its id, so any trial opens however many came after it
    if t is None:
        return None
    trials = index(store)
    ranks, paper = _ranks(trials), _on_paper(store)
    children = [x.get("id") for x in trials if x.get("parent_id") == trial_id]
    by_id = full(store, children + [t.get("parent_id")])
    try:
        rules = intraday.describe(t["recipe"]) if _kind(t) == "day" else factory.describe(t["recipe"])
    except Exception:
        rules = None
    years = ({"train": "2016-2021", "validation": "2022-2023", "holdout": "2024 on"} if _kind(t) == "day"
             else {"train": "1995-2012", "validation": "2013-2019", "holdout": "2020 on"})
    return {**_research_row(t, ranks.get(t.get("id")), paper.get(t.get("id"))), "hypothesis": t.get("hypothesis"),
            "rules": rules, "plain": _plain(t.get("recipe")), "recipe": t.get("recipe"), "years": years,
            "scores": {k: t.get(k) for k in ("train", "validation", "holdout") if t.get(k)},
            "checks": _checks(t), "capacity": t.get("capacity"), "factors": _factors(t),
            "parent": _research_row(by_id[t["parent_id"]]) if t.get("parent_id") in by_id else None,
            "children": [_research_row(by_id[i], ranks.get(i), paper.get(i)) for i in children if i in by_id]}


def rule_checks(store):
    """The Research page's checks on the rules: the pass-rate funnel, the known strategies, and the shadows."""
    from ..paper import strategies
    from ..research.checks import CALIBRATION, funnel, shadow_report
    from ..trials import index

    trials = index(store)
    shadows = [{"id": x["id"], "trial_id": x.get("trial_id"), "name": x["name"], "kind": x["kind"], "status": x["status"],
                "failed_at": x.get("failed_at"), "months": x.get("months", 0), "growth": (x.get("stats") or {}).get("growth"),
                "spy_growth": (x.get("stats") or {}).get("spy_growth"), "verdict": x.get("verdict")}
               for x in strategies(store) if str(x.get("status", "")).startswith("shadow")]
    return {"funnel": funnel(trials), "calibration": store.get_state(CALIBRATION) or None,
            "shadows": {**shadow_report(store), "items": shadows[-20:]}}


def paper_cards(store, s):
    """The Strategies page: every strategy on the paper desk (or approved, or retired in the last 30 days), each
    explained rule by rule, with its research scores and how it's doing on paper."""
    from ..paper import strategies
    from ..research.explain import explain
    from ..trials import full

    by_id = {x["id"]: x for x in strategies(store)}
    items = _paper_desk(store, s)["strategies"]
    trials = full(store, [item.get("trial_id") for item in items])  # only the trials these strategies came from
    out = []
    for item in items:
        raw = by_id.get(item["id"]) or {}
        t = trials.get(item.get("trial_id")) or {}
        v, h = t.get("validation") or {}, t.get("holdout") or {}
        try:
            plain = explain(raw.get("recipe") or {})
        except Exception as e:  # an old recipe the explainer can't read shouldn't break the page
            plain = {"markets": [], "buy": f"(couldn't explain this recipe: {type(e).__name__})", "sell": "", "size": "",
                     "cash": "", "when": "", "direction": "", "warning": None}
        out.append({**{k: item[k] for k in ("id", "name", "kind", "status", "started", "months", "months_needed",
                                             "trades", "trades_needed", "growth", "spy_growth", "worst_drop", "reason",
                                             "trial_id", "in_range", "band", "allocation", "allocation_reason",
                                             "fills")},
                    "title": item["name"].replace("_", " "), "idea": raw.get("hypothesis"), "plain": plain,
                    "research": {"sharpe": v.get("sharpe"), "spy_sharpe": v.get("spy_sharpe"), "growth": v.get("growth"),
                                 "spy_growth": v.get("spy_growth"), "cash_growth": v.get("cash_growth"),
                                 "holdout_sharpe": h.get("sharpe"), "holdout_spy_sharpe": h.get("spy_sharpe"),
                                 "holdout_growth": h.get("growth"), "holdout_spy_growth": h.get("spy_growth"),
                                 "prop_size": ((t.get("checks") or {}).get("prop") or {}).get("size"),
                                 "factors": _factors(t), "locked_note": _locked_note(t)}})
    return out


def _plain(recipe):
    from ..research.explain import explain

    try:
        return explain(recipe) if recipe else None
    except Exception:
        return None
