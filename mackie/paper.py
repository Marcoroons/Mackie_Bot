"""The paper desk: strategies that passed research run here exactly as coded, each in its own paper book.

A strategy that passes every research test (mackie/research/factory.py) joins the paper desk instead of being
handed to Claude. Every night, after the US close, the code runs each strategy's recipe through the same engine
that backtested it (mackie/research/engine.py) on the new day's prices, with a higher trading cost than the
backtest (paper fills are kinder than real ones). So paper results test exactly the strategy that was tested.
Each strategy gets its own $100,000 book, so its results are its own.

Day-trade strategies (kind "day", from mackie/research/intraday.py) run the same way through the day-trading
engine on the new day's 5-minute bars, at twice the research cost per side. They hold nothing overnight.

Gates, all in code:
- Graduation: at least GRADUATE_MONTHS_SWING months (6) for swing strategies, GRADUATE_MONTHS_DAY (3) for day
  strategies, and at least the minimum number of trades. Then marco decides: an Approve / Decline message on
  Telegram and on the Claude page. Nothing graduates on its own.
- In range: the backtest says what a stretch this long usually looks like (the 5th to 95th percentile of every
  stretch of the same length before paper trading started). Paper results outside that are flagged at approval.
- Range of outcomes (Monte Carlo, mackie/research/montecarlo.py): the backtest resampled over the same number of
  days gives the band paper should sit in and a fan for the chart, plus the drop it should see less than 1% of
  the time.
- Shadows (mackie/research/checks.py): strategies that failed only a late research rule also run here, marked
  "shadow", to measure whether those rules throw away good strategies. They never graduate: after the same months
  they get a verdict (made money? beat SPY?) and stop.
- Decay: a strategy is retired, with a message, if its paper drop is more than 1.5 times its worst backtest drop,
  or (after 20 days) worse than that 1-in-100 Monte Carlo drop.
"""
import numpy as np

from .store import now

STATE = "paper_desk"
BOOK = 100_000.0
PAPER_COST = 0.001  # per unit traded: twice the backtest's, for slippage
DECAY = 1.5
RARE_DROP_DAYS = 20  # the Monte Carlo retire line only applies after this many paper days
# Statuses scored every night. Approved ("graduated") strategies keep being scored: the allocator reads their stats,
# and one that decays is retired (the executor then sells its holdings).
LIVE = ("paper", "awaiting", "shadow", "graduated")
KINDS = {"swing": ("graduate_months_swing", "graduate_trades_swing"), "day": ("graduate_months_day", "graduate_trades_day")}


def strategies(store):
    return (store.get_state(STATE) or {}).get("strategies", [])


def _save(store, items):
    state = store.get_state(STATE) or {}
    store.set_state(STATE, {**state, "strategies": items})


def add(store, trial, kind="swing", status="paper"):
    """Puts a strategy that passed research on the paper desk (once per trial). Returns it.
    status "shadow" = it failed a late rule and runs only to check that rule (never graduates)."""
    items = strategies(store)
    found = next((s for s in items if trial.get("id") and s.get("trial_id") == trial.get("id")), None)
    if found:
        return found
    v, h = trial.get("validation") or {}, trial.get("holdout") or {}
    item = {"id": max([s["id"] for s in items] or [0]) + 1, "trial_id": trial.get("id"), "name": trial["name"][:80],
            "kind": kind, "recipe": trial["recipe"], "hypothesis": trial.get("hypothesis"), "status": status,
            "failed_at": trial.get("failed_at") if status == "shadow" else None,
            "started": now().date().isoformat(), "added": now().isoformat(),
            "research": {"validation_sharpe": v.get("sharpe"), "holdout_sharpe": h.get("sharpe"),
                         "spy_sharpe": h.get("spy_sharpe")}}
    _save(store, items + [item])
    return item


def needs(settings, kind):
    months, trades = KINDS.get(kind, KINDS["swing"])
    return int(getattr(settings, months)), int(getattr(settings, trades))


def _band(net, start, days):
    """5th and 95th percentile of the backtest's growth over every stretch of `days` trading days before `start`."""
    past = net[net.index < start]
    if days < 5 or len(past) < days + 250:
        return None
    growth = np.exp(np.log1p(past).rolling(days).sum()) - 1
    growth = growth.dropna()
    return {"low": float(growth.quantile(0.05)), "high": float(growth.quantile(0.95))}


def _worst_drop(r):
    equity = (1 + r).cumprod()
    return float((equity / equity.cummax() - 1).min()) if len(r) else 0.0


def evaluate(item, close, days_by_market=None):
    """Runs the recipe on every price so far and scores the days since it started paper trading.
    Day strategies use the 5-minute days by market instead of the daily closes."""
    import pandas as pd

    from .research import engine, intraday, montecarlo

    start = pd.Timestamp(item["started"])
    if item.get("kind") == "day":
        net, trade_list = intraday.returns(item["recipe"], days_by_market, cost_pct=intraday.PAPER_COST_PCT)
        held, spy = None, intraday.bench(days_by_market)
        fwd = net[net.index > start]
        trades = int((trade_list["date"] > start).sum()) if len(trade_list) else 0
    else:
        net, held = engine.returns(item["recipe"], close, cost=PAPER_COST)
        spy = close["SPY"].pct_change() if "SPY" in close else pd.Series(dtype=float)
        fwd, held_fwd = net[net.index > start], held[held.index > start]
        trades = int((held_fwd.diff().abs() > 0.01).sum().sum()) if len(fwd) > 1 else 0
    days = len(fwd)
    equity = BOOK * (1 + fwd).cumprod()
    spy_equity = BOOK * (1 + spy.reindex(fwd.index).fillna(0.0)).cumprod()  # SPY bought on the same day, for the chart
    growth = float(equity.iloc[-1] / BOOK - 1) if days else 0.0
    band = _band(net, start, days)
    past = net[net.index < start]
    last = held.iloc[-1] if held is not None and len(held) else None
    mc = montecarlo.outcomes(past, days)
    fan = {}
    if mc:  # the 5th and 95th percentile paths as book values on the paper dates, for the chart
        dates = [fwd.index[n - 1].date().isoformat() for n, *_ in mc["fan"]]
        fan = {k: [[d, round(BOOK * (1 + row[i]), 2)] for d, row in zip(dates, mc["fan"])] for k, i in (("fan_low", 1), ("fan_high", 3))}
    return {"days": days, "trades": trades, "growth": growth,
            "sharpe": float(fwd.mean() / fwd.std() * np.sqrt(252)) if days >= 20 and fwd.std() > 0 else None,
            "worst_drop": _worst_drop(fwd), "backtest_worst_drop": _worst_drop(past), "band": band,
            "in_range": None if band is None else band["low"] <= growth <= band["high"],
            "monte_carlo": {k: v for k, v in mc.items() if k != "fan"} if mc else None, **fan,
            "equity": [[d.date().isoformat(), round(float(e), 2)] for d, e in equity.tail(260).items()],
            "spy_equity": [[d.date().isoformat(), round(float(e), 2)] for d, e in spy_equity.tail(260).items()],
            "spy_growth": float(spy_equity.iloc[-1] / BOOK - 1) if days else 0.0,
            "holdings": {} if last is None else {k: round(float(v), 3) for k, v in last.items() if abs(v) > 0.001},
            "as_of": fwd.index[-1].date().isoformat() if days else None}


def months_since(started, today):
    from datetime import date

    a, b = date.fromisoformat(started), today
    return (b.year - a.year) * 12 + (b.month - a.month) - (1 if b.day < a.day else 0)


def day_markets(store):
    """The markets the day strategies on paper trade (for loading tonight's 5-minute bars)."""
    from .research.intraday import markets

    return markets([s["recipe"] for s in strategies(store) if s.get("kind") == "day" and s["status"] in LIVE])


def update(store, settings, close, today=None, days=None):
    """Tonight's run: scores every strategy on paper, retires decayed ones and asks marco about graduates.
    `close` is the daily closes (swing strategies), `days` the 5-minute days by market (day strategies); a strategy
    whose data didn't load keeps yesterday's scores. Returns [(strategy, what happened)] for anything that changed."""
    from .notify import notify

    today = today or now().date()
    items, changed = strategies(store), []
    for s in items:
        if s["status"] not in LIVE or (days if s.get("kind") == "day" else close) is None:
            continue
        try:
            stats = evaluate(s, close, days)
        except Exception as e:  # a recipe the engine can't run any more shouldn't stop the others
            s["error"] = str(e)[:200]
            continue
        s.pop("error", None)
        s["stats"] = stats
        months, min_trades = needs(settings, s["kind"])
        s["months"] = months_since(s["started"], today)
        bt_drop, mc = stats["backtest_worst_drop"], stats.get("monte_carlo") or {}
        rare = mc.get("rare_drop") if stats["days"] >= RARE_DROP_DAYS else None
        if bt_drop < 0 and stats["worst_drop"] < DECAY * bt_drop:
            reason = (f"Fell {-stats['worst_drop']:.1%} on paper, more than 1.5x its worst backtest drop "
                      f"({-bt_drop:.1%}).")
        elif rare is not None and rare < 0 and stats["worst_drop"] < rare:
            reason = (f"Fell {-stats['worst_drop']:.1%} in {stats['days']} paper days. Reshuffling its backtest, a drop "
                      f"that deep happens less than 1% of the time ({-rare:.1%}).")
        else:
            reason = None
        shadow = s["status"] == "shadow"
        if reason and shadow:  # a shadow that decays is evidence the rule was right; no message
            s.update(status="shadow_retired", decided=now().isoformat(), reason=reason,
                     verdict={"made_money": stats["growth"] > 0, "beat_spy": stats["growth"] > stats["spy_growth"]})
            changed.append((s, "shadow_retired"))
        elif shadow:
            if s["months"] >= months and stats["trades"] >= min_trades:
                v = {"made_money": stats["growth"] > 0, "beat_spy": stats["growth"] > stats["spy_growth"]}
                s.update(status="shadow_done", decided=now().isoformat(), verdict=v,
                         reason=f"Shadow finished: {stats['growth']:+.1%} on paper vs SPY {stats['spy_growth']:+.1%}.")
                changed.append((s, "shadow_done"))
                if v["beat_spy"]:
                    notify(f"A rejected strategy beat SPY: {s['name']}",
                           "A strategy the research rules turned down did well on paper. Tap to see it.",
                           detail=f"{s['name']} failed the {s.get('failed_at')} rule, ran {s['months']} months on paper "
                                  f"as a shadow and made {stats['growth']:+.1%} vs SPY {stats['spy_growth']:+.1%}. "
                                  "One result proves little; if this keeps happening, that rule is too strict.",
                           store=store)
        elif reason:
            s.update(status="retired", decided=now().isoformat(), reason=reason)
            changed.append((s, "retired"))
            notify(f"Paper strategy retired: {s['name']}", "A paper strategy was retired. Tap to see why.",
                   detail=s["reason"], store=store)
        elif s["status"] == "paper" and s["months"] >= months and stats["trades"] >= min_trades:
            s["status"] = "awaiting"
            changed.append((s, "awaiting"))
            notify(f"Ready to graduate: {s['name']}", "A paper strategy is ready for your decision.",
                   detail=describe(s), buttons=[[("Approve", f"grad-yes:{s['id']}"), ("Decline", f"grad-no:{s['id']}")]],
                   store=store)
    _save(store, _merge(strategies(store), items))
    state = store.get_state(STATE) or {}
    store.set_state(STATE, {**state, "last_run": today.isoformat()})
    return changed


DECIDED = ("graduated", "declined")


def _merge(saved, ours):
    """Tonight's scores laid over what is saved now. Scoring every strategy takes minutes, and it used to write
    back the list it read at the start: an Approve or Decline tapped meanwhile, or a strategy added by a research
    batch, was silently undone. marco's decision and anything new always win."""
    by_id = {s["id"]: s for s in saved}
    out = []
    for s in ours:
        now_saved = by_id.get(s["id"])
        if now_saved and now_saved["status"] in DECIDED and s["status"] != now_saved["status"] and s["status"] == "awaiting":
            s = {**s, **{k: now_saved[k] for k in ("status", "decided", "note") if k in now_saved}}
        out.append(s)
    mine = {s["id"] for s in ours}
    return out + [s for s in saved if s["id"] not in mine]


def describe(s):
    """The approval message: how it did on paper against what the backtest said to expect."""
    st = s.get("stats") or {}
    band = st.get("band")
    lines = [f"{s['name']} ({s['kind']}) has been on paper for {s.get('months', 0)} months: "
             f"{st.get('growth', 0):+.1%}, {st.get('trades', 0)} trades, worst drop {-st.get('worst_drop', 0):.1%}."]
    if band:
        verdict = "inside" if st.get("in_range") else "OUTSIDE"
        lines.append(f"The backtest expected {band['low']:+.1%} to {band['high']:+.1%} over a stretch this long, so "
                     f"paper is {verdict} that range.")
    if st.get("sharpe") is not None:
        lines.append(f"Paper Sharpe {st['sharpe']:.2f}.")
    mc = st.get("monte_carlo")
    if mc:
        lines.append(f"Reshuffling the backtest over {mc['days']} days: {mc['low']:+.1%} to {mc['high']:+.1%}, "
                     f"losing money {mc['loss_chance']:.0%} of the time.")
    lines.append("Approve to mark it ready for real money (small size first), or decline to retire it.")
    return " ".join(lines)


def decide(store, sid, approve, note=""):
    items = strategies(store)
    s = next((x for x in items if x["id"] == int(sid)), None)
    if s is None:
        return {"ok": False, "why": "no such strategy"}
    if s["status"] != "awaiting":
        return {"ok": False, "why": f"it's {s['status']}, not waiting for a decision"}
    s.update(status="graduated" if approve else "declined", decided=now().isoformat(), note=note[:300])
    _save(store, items)
    return {"ok": True, "strategy": s}


def pipeline(store):
    """How many strategies sit at each stage, for /pipeline and the page."""
    from .research.optimise import near_misses
    from .trials import index

    trials = index(store)  # the small columns of every trial, kept in memory (mackie/trials.py)
    items = strategies(store)
    count = lambda st: sum(1 for s in items if s["status"] == st)  # noqa: E731
    ever = {s.get("trial_id") for s in items}
    return {"tested": len(trials), "near_misses": len(near_misses(trials, 10_000)),
            "passed_research": sum(1 for t in trials if t.get("status") == "promoted"),
            "passed_not_on_paper": sum(1 for t in trials if t.get("status") == "promoted" and t.get("id") not in ever),
            "on_paper": count("paper"), "awaiting": count("awaiting"), "graduated": count("graduated"),
            "retired": count("retired") + count("declined"), "shadows": count("shadow")}
