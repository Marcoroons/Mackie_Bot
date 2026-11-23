"""The allocator: how much of the strategy sleeve each approved ("graduated") swing strategy gets.

Recomputed every night by the worker (and by the executor if a strategy was approved since), saved in bot_state
"allocation" with the reason for every weight. Rules, in order:

1. Inverse volatility: each strategy starts at 1 / (the swing of its daily returns over the last 252 days), from the
   same engine run as its backtest and paper book (backtest days and paper days alike), so a calm strategy gets more
   money than a wild one and each adds about the same risk.
2. Overlap: a strategy's weight is divided by 1 + its average correlation with the others (negative correlations
   count as 0), so two strategies that are really the same bet don't get double money. For each pair the
   correlation used is the higher of two: how their returns moved together over the last 252 days, and what their
   leans on the market, size, value and momentum factors alone would give them (mackie/research/factors.py, leans
   from three years of returns, factor behaviour from ten). Two strategies that both lean on small companies are one
   bet even in a year when their returns happened not to move together. Without factor data it's the first only.
3. Off when out of line: weight 0 for a strategy whose paper growth is outside the band its Monte Carlo reshuffle
   expected for that many days (mackie/paper.py), or whose current drop from its paper high is deeper than its
   1-in-100 Monte Carlo drop. It comes back by itself when it's in line again.
4. Cap: no strategy gets more than 40%; the excess goes to the others in proportion.
5. Normalise to 1. With fewer than three live strategies the cap can't be met with everything invested, so what's
   left stays in the sleeve as cash ("cash" in the saved allocation); weights plus cash always add up to 1.
"""
import numpy as np
import pandas as pd

from .store import now

STATE = "allocation"
CAP = 0.40
DAYS = 252
FACTOR_DAYS = 756  # three years of returns to measure each strategy's factor leans
MIN_DAYS = 20


def _out_of_line(stats):
    """The reason a strategy gets no money right now, or None."""
    stats = stats or {}
    mc = stats.get("monte_carlo") or {}
    growth = stats.get("growth")
    if mc.get("low") is not None and mc.get("high") is not None and growth is not None:
        if not mc["low"] <= growth <= mc["high"]:
            return (f"paper growth {growth:+.1%} is outside its Monte Carlo band "
                    f"({mc['low']:+.1%} to {mc['high']:+.1%} over {mc.get('days')} days)")
    elif stats.get("in_range") is False:
        band = stats.get("band") or {}
        return f"paper growth is outside its expected band ({band.get('low', 0):+.1%} to {band.get('high', 0):+.1%})"
    equity = [e for _, e in (stats.get("equity") or [])]
    rare = mc.get("rare_drop")
    if equity and rare is not None and rare < 0:
        drop = equity[-1] / max(equity) - 1
        if drop < rare:
            return f"down {-drop:.1%} from its paper high, deeper than its 1-in-100 drop ({-rare:.1%})"
    return None


def _cap(raw, cap=CAP):
    """Normalises positive weights to 1 with no weight above `cap`; the excess is spread over the rest in proportion.
    If the cap makes that impossible (fewer than 1/cap strategies), every one sits at the cap and the rest is cash."""
    w = {k: v for k, v in raw.items() if v > 0}
    if not w:
        return {}
    if len(w) * cap <= 1 + 1e-12:
        return {k: cap for k in w}
    total = sum(w.values())
    w = {k: v / total for k, v in w.items()}
    fixed = {}
    for _ in range(len(w) + 1):
        over = [k for k, v in w.items() if k not in fixed and v > cap + 1e-12]
        if not over:
            break
        for k in over:
            fixed[k] = cap
        free = {k: v for k, v in w.items() if k not in fixed}
        left = 1 - cap * len(fixed)
        scale = left / sum(free.values()) if free else 0
        w = {**{k: v * scale for k, v in free.items()}, **fixed}
    return w


def weights(items, cap=CAP, implied=None):
    """items: [{"id", "name", "returns" (daily Series), "stats" (the paper desk's)}]. `implied` is
    {(id, id): correlation from shared factor leans} (factors.implied_overlap), when the factors are loaded. Returns
    {"weights": {id: w}, "cash": share left in cash, "reasons": {id: why}} with weights + cash = 1."""
    implied = implied or {}
    reasons, vol, rets = {}, {}, {}
    for it in items:
        sid = str(it["id"])
        why = _out_of_line(it.get("stats"))
        r = pd.Series(it.get("returns"), dtype=float).dropna().tail(DAYS)
        sd = float(r.std()) if len(r) >= MIN_DAYS else 0.0
        if why:
            reasons[sid] = f"0%: {why}"
        elif sd <= 0:
            reasons[sid] = f"0%: fewer than {MIN_DAYS} days of returns to measure it"
        else:
            vol[sid], rets[sid] = sd * np.sqrt(252), r
    raw, overlap, leaning = {}, {}, {}
    if rets:
        frame = pd.DataFrame(rets).fillna(0.0)
        corr = frame.corr().fillna(0.0)
        for sid in rets:
            seen = [max(0.0, corr.loc[sid, o]) for o in rets if o != sid]
            both = [max(c, implied.get((sid, o), 0.0)) for c, o in zip(seen, (o for o in rets if o != sid))]
            overlap[sid] = float(np.mean(both)) if both else 0.0
            if both and overlap[sid] > float(np.mean(seen)) + 0.005:
                leaning[sid] = " (raised because they lean on the same factors)"
            raw[sid] = (1 / vol[sid]) / (1 + overlap[sid])
    final = _cap(raw, cap)
    for sid in rets:
        w = final.get(sid, 0.0)
        capped = " (capped at 40%)" if abs(w - cap) < 1e-9 else ""
        reasons[sid] = (f"{w:.0%}{capped}: swings {vol[sid]:.0%} a year, average overlap with the others "
                        f"{overlap[sid]:.2f}{leaning.get(sid, '')}")
    out = {str(it["id"]): round(final.get(str(it["id"]), 0.0), 8) for it in items}
    cash = max(0.0, 1 - sum(final.values()))
    return {"weights": out, "cash": round(cash, 6) if cash > 1e-6 else 0.0, "reasons": reasons}


def live_swing(store):
    """The approved swing strategies, the ones the executor trades."""
    from .paper import strategies

    return [s for s in strategies(store) if s.get("status") == "graduated" and s.get("kind", "swing") == "swing"]


def update(store, close):
    """Tonight's allocation from the latest closes, saved in bot_state "allocation". Returns it."""
    from .paper import PAPER_COST
    from .research import engine, factors

    items, long_run = [], {}
    for s in live_swing(store):
        try:
            net, _ = engine.returns(s["recipe"], close, cost=PAPER_COST)
        except Exception:  # a recipe the engine can't run gets no money (no returns to measure)
            net = pd.Series(dtype=float)
        items.append({"id": s["id"], "name": s["name"], "returns": net.tail(DAYS), "stats": s.get("stats")})
        long_run[str(s["id"])] = net.tail(FACTOR_DAYS)
    try:  # shared factor leans, when the factor data has loaded (never worth losing the allocation over)
        implied = factors.implied_overlap(long_run) if len(long_run) > 1 else {}
    except Exception as e:
        print(f"factor overlap failed: {e}")
        implied = {}
    result = weights(items, implied=implied)
    names = {str(it["id"]): it["name"] for it in items}
    saved = {**result, "names": names, "as_of": close.index[-1].date().isoformat() if len(close) else None,
             "updated": now().isoformat()}
    store.set_state(STATE, saved)
    return saved


def current(store):
    return store.get_state(STATE) or {}
