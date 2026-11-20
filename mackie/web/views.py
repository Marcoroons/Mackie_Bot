"""What each page of the website shows, built from the Supabase tables."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from ..store import now

ET = ZoneInfo("America/New_York")
PERIODS = {"1W": 7, "1M": 30, "1Y": 365, "All": None}
BOT_NAMES = {"intraday": "Minute trader", "weekly": "Weekly rotation", "news": "News reader", "claude": "Claude"}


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


def bots_overview(store, s):
    runs = store.recent("bot_runs", "started_at", limit=1)
    last = runs[0] if runs else None
    beat = store.get_state("worker").get("heartbeat")
    alive = bool(beat) and now() - _t(beat) < timedelta(minutes=5)
    latest = store.recent("position_snapshots", "ts", limit=200)
    stamp = latest[0]["ts"] if latest else None
    positions = [p for p in latest if p["ts"] == stamp]

    if not s.trading_enabled:
        status = ["Paused", "a", "Trading is turned off in Settings, so no new buys."]
    elif s.claude_share >= 1:
        status = ["Standing by", "m", "Claude trades the whole account (Settings > Who trades). This bot can still be "
                  "backtested."]
    elif last and last.get("status") == "error":
        status = ["Error", "r", (last.get("message") or "")[:300]]
    elif alive or (last and now() - _t(last["started_at"]) < timedelta(days=1)):
        status = ["Running", "g", "Checks the market every minute while it's open." if alive
                  else "Runs on GitHub's schedule every 10 minutes."]
    else:
        status = ["Idle", "m", "No bot run in the last day. Is the Railway service running?"]

    bots = [
        {"key": "intraday", "name": BOT_NAMES["intraday"], "allocation": s.alloc_intraday,
         "desc": f"Buys {', '.join(s.intraday_symbols)} when the price breaks above the first 15 minutes' high",
         "what": "Watches the first 15 minutes after the 9:30 open. If the price then closes above that range's high, it "
                 "buys with a stop at the range's low and a target of twice the risk, and sells everything by 15:50.",
         "settings": [["Markets", ", ".join(s.intraday_symbols), "Which funds this bot trades."],
                      ["Opening range", "15 min", "How long it watches before deciding."],
                      ["Target", "2x the risk", "Where it takes profit."],
                      ["Share of the account", f"{s.alloc_intraday:.0%}", "Most of the account this bot may use."]]},
        {"key": "weekly", "name": BOT_NAMES["weekly"], "allocation": s.alloc_weekly,
         "desc": f"Each week holds whichever of {', '.join(s.weekly_risky)} or {s.weekly_safe} is strongest",
         "what": f"Once a week it compares the last year's return of {', '.join(s.weekly_risky)} and holds the winner. If "
                 f"neither beat cash ({s.weekly_cash}), it holds bonds ({s.weekly_safe}) instead.",
         "settings": [["Funds", ", ".join(s.weekly_symbols), "The choices it rotates between."],
                      ["Look-back", "12 months", "How much history it compares."],
                      ["Share of the account", f"{s.alloc_weekly:.0%}", "Most of the account this bot may use."]]},
        {"key": "news", "name": BOT_NAMES["news"], "allocation": s.alloc_news,
         "desc": "Claude reads headlines and buys on strong good news",
         "what": "Claude scores each new headline from -1 (very bad) to +1 (very good). If the score and Claude's "
                 "confidence are high enough, the bot buys and holds for a few days, with a stop and a target.",
         "settings": [["Stocks", ", ".join(s.news_symbols), "Which companies it reads news about."],
                      ["Buy when score is above", f"{s.news_min_sentiment:g}", "Higher means fewer, surer trades."],
                      ["And confidence above", f"{s.news_min_confidence:g}", "How sure Claude must be."],
                      ["Hold for", f"{s.news_hold_days} days", "Days to keep the position."],
                      ["Stop / target", f"-{s.news_stop_pct:.0%} / +{s.news_target_pct:.0%}", "When it sells early."],
                      ["Share of the account", f"{s.alloc_news:.0%}", "Most of the account this bot may use."]]},
    ]
    for b in bots:
        mine = [p for p in positions if p.get("bot") == b["key"]]
        b["status"] = status
        b["positions"] = len(mine)
        b["open_pl"] = sum(_num(p.get("unrealized_pl")) or 0 for p in mine)
        b["invested"] = sum(_num(p.get("market_value")) or 0 for p in mine)
    return bots


def _order_row(o, s):
    side = (o.get("side") or "").lower()
    qty, notional = _num(o.get("qty")), _num(o.get("notional"))
    what = f"{abs(qty):g} {o['symbol']}" if qty else f"${notional:,.0f} of {o['symbol']}" if notional else o["symbol"]
    label = {"sell_short": "SHORT", "close": "CLOSE"}.get(side, "BUY" if "buy" in side else "SELL")
    return {"side": label, "what": what, "bot": BOT_NAMES.get(o.get("bot"), o.get("bot")),
            "ts": str(o.get("submitted_at")), "status": o.get("status"), "reason": o.get("reason"),
            "amount": notional}


def home(store, s, book, period="1M"):
    days = PERIODS.get(period, 30)
    since = now() - timedelta(days=days) if days else None
    eq = list(reversed(store.recent("equity_snapshots", "ts", since=since, limit=20000)))
    out = {"period": period, "bots": bots_overview(store, s)}
    orders = [o for o in store.recent("orders", "submitted_at", limit=50) if o.get("status") != "rejected_by_risk"]
    today = [o for o in orders if _t(o["submitted_at"]) >= _today_start()]
    out["trades"] = [_order_row(o, s) for o in (today or orders)[:8]]
    out["trades_are_today"] = bool(today)
    rounds = store.recent("research_rounds", "ts", limit=1)
    lessons = book.lessons(1)
    out["claude"] = (rounds[0]["notes"][:600] if rounds and rounds[0].get("notes")
                     else lessons[0]["lesson"] if lessons else None)
    if not eq:
        out["empty"] = True
        return out
    first, last = eq[0], eq[-1]
    value, start = _num(last["equity"]), _num(first["equity"])
    spy0, spy1 = _num(first.get("spy_price")), _num(last.get("spy_price"))
    spy_value = start * spy1 / spy0 if spy0 and spy1 else None
    step = max(1, len(eq) // 200)
    curve = []
    for r in eq[::step] + ([eq[-1]] if (len(eq) - 1) % step else []):
        spy = _num(r.get("spy_price"))
        curve.append([str(r["ts"]), _num(r["equity"]), start * spy / spy0 if spy and spy0 else None])
    last_equity = _num(last.get("last_equity"))
    today_pl = value - last_equity if last_equity else None
    loss_used = max(0.0, -(today_pl or 0) / last_equity) / s.daily_loss_limit if last_equity else 0.0
    stamp = (store.recent("position_snapshots", "ts", limit=1) or [{}])[0].get("ts")
    out.update({"value": value, "start": start, "change": value / start - 1 if start else None,
                "spy_value": spy_value, "spy_change": spy_value / start - 1 if spy_value and start else None,
                "curve": curve, "today_pl": today_pl, "trades_today": len(today), "risk_used": loss_used,
                "open_positions": len([p for p in store.recent("position_snapshots", "ts", limit=200)
                                       if stamp and p["ts"] == stamp]),
                "since": str(first["ts"])})
    return out


def activity(store, book, s, days=1):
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
    for r in store.recent("bot_runs", "started_at", since=since, limit=500):
        if r.get("status") == "error":
            items.append({"ts": str(r["started_at"]), "kind": "alert", "icon": "!", "tone": "r",
                          "title": "A bot run failed", "detail": (r.get("message") or "")[:300]})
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
    names = {r["id"]: r["name"] for r in book.strategies(include_declined=True)}
    prizes = [p for p in book.prizes() if _t(p["ts"]) >= since]
    for p in prizes:
        items.append({"ts": str(p["ts"]), "kind": "research", "icon": "🥕", "tone": "a",
                      "title": f"{int(p['points']):+d} carrot points: {names.get(p.get('strategy_id'), 'a strategy')}",
                      "detail": p.get("reason")})
    for r in book.strategies(include_declined=True):
        for i, v in enumerate(r.get("versions") or [], start=1):
            if v.get("ts") and _t(v["ts"]) >= since:
                who = {"claude": "Claude", "starter": "Starter"}.get(v.get("by"), "You")
                items.append({"ts": v["ts"], "kind": "change", "icon": "⚙", "tone": "ac",
                              "title": f"{who} {'added' if i == 1 else 'changed'} {r['name']}",
                              "detail": v.get("note") or ""})
    for h in (store.get_state("settings") or {}).get("history", []):
        if _t(h["ts"]) >= since:
            items.append({"ts": h["ts"], "kind": "change", "icon": "⚙", "tone": "ac", "title": "You changed settings",
                          "detail": "; ".join(h.get("changes", []))})
    items.sort(key=lambda i: _t(i["ts"]), reverse=True)
    trades = [i for i in items if i["kind"] == "trade"]
    return {"items": items[:300], "summary": {"trades": len(trades), "blocked": sum(i["title"].startswith("Blocked") for i in items),
                                              "carrots": sum(int(p["points"]) for p in prizes),
                                              "failed_runs": sum(i["title"] == "A bot run failed" for i in items)}}


def claude_page(store, s, broker=None, crypto=None):
    """Everything the Claude page shows: its plan, decisions with reasons, lessons, positions and what it costs."""
    from ..agent.trader import et_day_start, proposals, spent_today

    day = et_day_start()
    journal = store.recent("agent_journal", limit=300)
    plans = [j for j in journal if j.get("kind") == "plan" and (j.get("desk") or "stocks") == "stocks"]
    runs = [r for r in store.recent("agent_runs", limit=120) if r.get("kind") != "chat"][:60]
    month = day.replace(day=1)
    trades = [dict(_order_row(o, s), details=o.get("details")) for o in store.recent("orders", "submitted_at", limit=300)
              if o.get("bot") in ("claude", "claude-crypto")][:40]
    state = store.get_state("claude")
    mine = state.get("positions", {})
    positions = []
    if broker is not None:
        try:
            for sym, p in broker.positions().items():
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
        "crypto": _crypto_desk(store, s, crypto),
        "research": _factory(store, s),
        "paper": _paper_desk(store, s),
        "limit_proposals": _limit_proposals(store),
        "market": _market_card(store, s),
        "report": next(({"ts": j.get("ts"), "text": j.get("text")} for j in journal if j.get("kind") == "report"), None),
        "last_run": last and {"ts": last.get("ts"), "kind": last.get("kind"), "status": last.get("status"), "desk": last.get("desk") or "stocks"},
        "trades": trades, "positions": positions,
        "spend": {"today": spent_today(store), "cap": s.agent_daily_spend + (s.crypto_daily_spend if s.crypto_on else 0),
                  "stocks": spent_today(store, "stocks"), "crypto": spent_today(store, "crypto"),
                  "month": round(sum(float(r.get("cost") or 0) for r in store.recent("agent_runs", since=month, limit=5000)), 2)},
    }


def _crypto_desk(store, s, crypto):
    from ..agent.crypto_desk import CryptoTrader, utc_day_start
    from ..agent.trader import spent_today

    state = store.get_state(CryptoTrader.STATE)
    out = {"on": s.crypto_on, "configured": crypto is not None, "simulated": s.crypto_simulated, "every_minutes": s.crypto_every_minutes,
           "spend": {"today": spent_today(store, "crypto"), "cap": s.crypto_daily_spend},
           "plan": next((j for j in store.recent("agent_journal", since=utc_day_start(), limit=100)
                         if j.get("desk") == "crypto" and j.get("kind") == "plan"), None),
           "account": None, "positions": []}
    if crypto is not None:
        try:
            a = crypto.account()
            out["account"] = {"equity": a["equity"], "today_pct": 100 * (a["equity"] / a["last_equity"] - 1)
                              if a.get("last_equity") else None}
            mine = state.get("positions", {})
            out["positions"] = [{"symbol": sym, "qty": p["qty"], "price": p["current_price"], "pl": p["unrealized_pl"],
                                 "value": p["market_value"], "stop": mine.get(sym, {}).get("stop"),
                                 "target": mine.get(sym, {}).get("target"), "reason": mine.get(sym, {}).get("reason")}
                                for sym, p in crypto.positions().items()]
        except Exception as e:
            out["error"] = str(e)[:200]
    return out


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
    return {**g, "max_exposure": s.max_exposure, "exposure_now": exposure_cap(s, store)} if g else None


def _limit_proposals(store):
    from ..limits import proposals, show

    items = sorted(proposals(store), key=lambda p: p["ts"], reverse=True)
    recent = [p for p in items if p["status"] == "pending"] + [p for p in items if p["status"] != "pending"][:5]
    return [{**p, "current_text": show(p["key"], p["current"]), "value_text": show(p["key"], p["value"])} for p in recent]


def _paper_desk(store, s):
    from ..paper import needs, pipeline, strategies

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
                      "fan_high": st.get("fan_high") or []})
    order = {"awaiting": 0, "paper": 1, "graduated": 2, "retired": 3, "declined": 3}
    return {"strategies": sorted(items, key=lambda i: (order.get(i["status"], 9), i["started"])),
            "pipeline": pipeline(store)}


def _factory(store, s):
    from ..research.factory import STATE
    from ..research.intraday import is_day
    from ..research.optimise import near_misses

    state = store.get_state(STATE) or {}
    trials = store.rows("research_trials", order="id", desc=True, limit=2000)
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


def chat_items(messages, names):
    """The lab chat as the website shows it: your words, Claude's replies, and a card for each thing Claude did."""
    items, calls = [], {}
    for m in messages:
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        for b in blocks:
            kind = b.get("type")
            if kind == "text" and b.get("text"):
                if m["role"] == "user" and b["text"].startswith("<context>"):
                    continue
                items.append({"role": "me" if m["role"] == "user" else "claude", "text": b["text"]})
            elif kind == "tool_use":
                calls[b["id"]] = b
            elif kind == "tool_result":
                use = calls.get(b.get("tool_use_id"))
                if not use:
                    continue
                try:
                    out = json.loads(b.get("content") or "{}")
                except (TypeError, ValueError):
                    out = {}
                card = _card(use["name"], use.get("input") or {}, out, names, b.get("is_error"))
                if card:
                    items.append({"role": "event", **card})
    return items


def _card(name, args, out, names, failed):
    strategy = args.get("strategy") or {}
    if failed or "error" in out:
        return {"kind": "error", "title": f"{name.replace('_', ' ')} didn't work", "detail": out.get("error", "")}
    if name == "run_backtest":
        p = out.get("practice") or {}
        return {"kind": "backtest", "title": f"Tested {strategy.get('name', 'a strategy')}",
                "detail": f"{', '.join(strategy.get('markets', []))} from {out.get('period', ['?'])[0]}",
                "stats": {"sharpe": p.get("sharpe"), "growth": p.get("growth"), "win_rate": p.get("win_rate"),
                          "trades": p.get("trades"), "buy_hold_sharpe": (out.get("practice_buy_hold") or {}).get("sharpe"),
                          "score": out.get("score")}}
    if name == "save_strategy":
        new = args.get("strategy_id") is None
        return {"kind": "saved", "title": f"{'Accepted' if new else 'Saved a new version of'} {strategy.get('name')}",
                "detail": args.get("reasoning") if new else args.get("note"), "strategy_id": out.get("strategy_id"),
                "score": out.get("practice_score"), "carrots": out.get("carrot_points")}
    if name == "decline_suggestion":
        return {"kind": "declined", "title": "Declined your idea", "detail": args.get("reason"),
                "suggestion": args.get("suggestion")}
    if name == "take_exam":
        if out.get("already_examined"):
            return None
        return {"kind": "exam", "title": f"Exam {'passed' if out.get('passed') else 'failed'}: "
                                         f"{names.get(args.get('strategy_id'), 'strategy')}",
                "detail": out.get("verdict"), "passed": out.get("passed"), "carrots": out.get("points"),
                "strategy_id": args.get("strategy_id"),
                "stats": {"sharpe": out.get("exam_sharpe"), "buy_hold_sharpe": out.get("exam_buy_hold_sharpe"),
                          "trades": out.get("exam_trades")}}
    if name == "record_lesson":
        return {"kind": "lesson", "title": "Lesson noted", "detail": args.get("lesson")}
    return None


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
            "why": "passed every test" if t.get("status") == "promoted" else REASONS.get(failed, ""),
            "ts": t.get("ts"), "train_sharpe": tr.get("sharpe"), "sharpe": v.get("sharpe"),
            "spy_sharpe": v.get("spy_sharpe"), "dsr": t.get("dsr"), "trades": v.get("trades"),
            "monte_carlo": t.get("monte_carlo"), "downturns": t.get("downturns"),
            "rank": rank, "paper": paper}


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

    trials = store.rows("research_trials", order="id", desc=True, limit=10_000)
    ranks, paper = _ranks(trials), _on_paper(store)
    near = {t["id"] for t in near_misses(trials, 10_000)}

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
    return {"total": len(picked), "counts": counts,
            "items": [{**_research_row(t, ranks.get(t.get("id")), paper.get(t.get("id"))), "near": t.get("id") in near}
                      for t in picked[offset:offset + limit]]}


def research_detail(store, trial_id):
    """One strategy: what it does, every score, how it ranks, where it came from and what came of it."""
    from ..research import factory, intraday

    trials = store.rows("research_trials", order="id", desc=True, limit=10_000)
    t = next((x for x in trials if x.get("id") == trial_id), None)
    if t is None:
        return None
    ranks, paper = _ranks(trials), _on_paper(store)
    by_id = {x.get("id"): x for x in trials}
    try:
        rules = intraday.describe(t["recipe"]) if _kind(t) == "day" else factory.describe(t["recipe"])
    except Exception:
        rules = None
    years = ({"train": "2016-2021", "validation": "2022-2023", "holdout": "2024 on"} if _kind(t) == "day"
             else {"train": "1995-2012", "validation": "2013-2019", "holdout": "2020 on"})
    return {**_research_row(t, ranks.get(t.get("id")), paper.get(t.get("id"))), "hypothesis": t.get("hypothesis"),
            "rules": rules, "plain": _plain(t.get("recipe")), "recipe": t.get("recipe"), "years": years,
            "scores": {k: t.get(k) for k in ("train", "validation", "holdout") if t.get(k)},
            "parent": _research_row(by_id[t["parent_id"]]) if t.get("parent_id") in by_id else None,
            "children": [_research_row(x, ranks.get(x.get("id")), paper.get(x.get("id")))
                         for x in trials if x.get("parent_id") == trial_id]}


def rule_checks(store):
    """The Research page's checks on the rules: the pass-rate funnel, the known strategies, and the shadows."""
    from ..paper import strategies
    from ..research.checks import CALIBRATION, funnel, shadow_report

    trials = store.rows("research_trials", order="id", desc=True, limit=10_000)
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

    trials = {t.get("id"): t for t in store.rows("research_trials")}
    by_id = {x["id"]: x for x in strategies(store)}
    out = []
    for item in _paper_desk(store, s)["strategies"]:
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
                                             "trial_id", "in_range", "band")},
                    "title": item["name"].replace("_", " "), "idea": raw.get("hypothesis"), "plain": plain,
                    "research": {"sharpe": v.get("sharpe"), "spy_sharpe": v.get("spy_sharpe"), "growth": v.get("growth"),
                                 "spy_growth": v.get("spy_growth"), "cash_growth": v.get("cash_growth"),
                                 "holdout_sharpe": h.get("sharpe"), "holdout_spy_sharpe": h.get("spy_sharpe"),
                                 "holdout_growth": h.get("growth"), "holdout_spy_growth": h.get("spy_growth")}})
    return out


def _plain(recipe):
    from ..research.explain import explain

    try:
        return explain(recipe) if recipe else None
    except Exception:
        return None
