"""Checks on the research rules themselves: are they throwing away strategies that would have made money?

Three ways to find out, all in code (no Claude spend):

1. Pass-rate funnel (`funnel`). How many strategies reached and passed each rule, over the last 7 days and in
   total, split by swing and day. If almost nothing passes, the rule that rejects the most is the one to look at.
2. Shadow paper desk (`shadows`). A strategy that passed the earlier rules and failed the luck check, Monte Carlo
   or downturns (SHADOW_RULES) still runs on the paper desk, marked "shadow", up to SHADOW_MAX at a time and one
   per idea family (loop.family), so the desk isn't filled with versions of one idea. A luck-check failure also
   needs a deflated Sharpe of at least SHADOW_MIN_DSR. On 2026-12-01 (marco's choice) the best version of each
   family that had failed only the luck check went on as shadows once (`shadow_near_winners`). A shadow can
   never graduate. After the same months as a real one it gets a verdict: did it make money and beat SPY? Over a few
   months that tells you how often those rules rejected something good. Its holdout years stay untouched.
3. Known-strategy check (`calibrate`). Well-known strategies people have traded for decades go through the same
   rules every night (not the holdout). If even these can't pass, the bar may be set too high; if all of them
   sail through, it may be too low.
"""
from datetime import timedelta

import numpy as np

from ..store import now

RULES = ["validation", "money", "walk_forward", "consistency", "params", "prop", "dsr", "robust", "costs", "monte_carlo",
         "downturn", "holdout"]  # the order loop.gates checks them in
LABELS = {"validation": "Steady profit in the test years", "money": "Earn 4% a year above cash",
          "walk_forward": "Hold up in the test years", "consistency": "Make money most years", "params": "Few settings",
          "prop": "Fit prop-firm limits",
          "dsr": "Not luck (deflated Sharpe)", "robust": "Survive 20% nudges", "costs": "Survive double costs",
          "monte_carlo": "Monte Carlo reshuffles", "downturn": "Past sell-offs", "holdout": "Locked test"}
SHADOW_RULES = ("dsr", "monte_carlo", "downturn")
SHADOW_MAX = 30
SHADOW_MIN_DSR = 0.5  # a luck-check failure this close to the bar (0.85) runs as a shadow
SHADOW_ONE_OFF = 10  # near-winners put on as shadows once, on 2026-12-01
NEAR_WINNERS = "near_winner_shadows"  # bot_state: when that was done
CALIBRATION = "rule_calibration"

KNOWN = [
    ("200-day trend on SPY", "Hold SPY while it's above its 200-day average, otherwise cash (a classic since the 1990s).",
     {"universe": ["SPY"], "signals": [{"type": "trend", "params": {"days": 200}, "weight": 1.0}],
      "regime_filter": False, "regime_days": None, "sizing": "equal", "target_vol": None, "max_leverage": 1.0,
      "rebalance": "M", "allow_short": False}),
    ("Dual momentum", "Each month, hold whichever of US stocks, world stocks and bonds did best over the past year, "
     "and stay out of stocks while SPY is under its 200-day average.",
     {"universe": ["SPY", "EFA", "AGG"], "signals": [{"type": "momentum", "params": {"lookback": 252, "skip": 0, "top_n": 1}, "weight": 1.0}],
      "regime_filter": True, "regime_days": 200, "sizing": "equal", "target_vol": None, "max_leverage": 1.0,
      "rebalance": "M", "allow_short": False}),
    ("Trend across asset classes", "US and world stocks, bonds, gold, commodities and property, each held only while "
     "above its 200-day average, sized so each carries similar risk.",
     {"universe": ["SPY", "EFA", "IEF", "GLD", "DBC", "VNQ"], "signals": [{"type": "trend", "params": {"days": 200}, "weight": 1.0}],
      "regime_filter": False, "regime_days": None, "sizing": "inverse_vol", "target_vol": None, "max_leverage": 1.0,
      "rebalance": "M", "allow_short": False}),
]


def _outcome(t):
    from .loop import why_failed

    if t.get("status") in ("promoted", "not_better"):
        return "passed"
    f = t.get("failed_at") or why_failed(t)
    return "validation" if f in (None, "no_result") else f


def funnel(trials, days=7, today=None):
    """{window: {kind: {"total", "passed", "rules": [{rule, label, reached, failed, pass_rate}]}}} for the last
    `days` days and all time."""
    from .loop import kind_of

    cutoff = ((today or now()) - timedelta(days=days)).isoformat()
    out = {}
    for window, keep in (("recent", lambda t: str(t.get("ts") or "") >= cutoff), ("all", lambda t: True)):
        out[window] = {}
        for kind in ("swing", "day"):
            mine = [_outcome(t) for t in trials if keep(t) and kind_of(t) == kind]
            rows, left = [], len(mine)
            for rule in RULES:
                failed = sum(o == rule for o in mine)
                rows.append({"rule": rule, "label": LABELS[rule], "reached": left, "failed": failed,
                             "pass_rate": round(1 - failed / left, 3) if left else None})
                left -= failed
            out[window][kind] = {"total": len(mine), "passed": sum(o == "passed" for o in mine), "rules": rows}
    out["days"] = days
    return out


def _shadow_worthy(t, min_dsr=SHADOW_MIN_DSR):
    if not t.get("id") or t.get("failed_at") not in SHADOW_RULES:
        return False
    return t["failed_at"] != "dsr" or (t.get("dsr") or 0) >= min_dsr


def _add_shadows(store, picks):
    """Adds `picks` (best first) as shadows, one per idea family and never one whose family is already on the
    desk, up to SHADOW_MAX running. Returns those added."""
    from ..paper import add, strategies
    from .loop import family, kind_of

    on_desk = [s for s in strategies(store) if s.get("status") in ("shadow", "paper", "awaiting", "graduated")]
    running = sum(1 for s in on_desk if s.get("status") == "shadow")
    taken = {family(s.get("recipe") or {}) for s in on_desk}
    added = []
    for t in picks:
        if running >= SHADOW_MAX:
            break
        f = family(t.get("recipe") or {})
        if f in taken:
            continue
        add(store, t, kind=kind_of(t), status="shadow")
        taken.add(f)
        added.append(t)
        running += 1
    return added


def shadows(store, new):
    """Puts tonight's strategies that failed only the luck check, Monte Carlo or downturns on the paper desk as
    shadows, the best of each idea family first. Returns them."""
    picks = [t for t in new if _shadow_worthy(t)]
    return _add_shadows(store, sorted(picks, key=lambda t: -((t.get("validation") or {}).get("sharpe") or 0)))


def shadow_near_winners(store, limit=SHADOW_ONE_OFF):
    """Once: the best version of each idea family that failed only the luck check before it was loosened
    (2026-12-01) goes on the paper desk as a shadow, up to `limit`. Returns the names, or None if already done."""
    from ..trials import full, index

    if (store.get_state(NEAR_WINNERS) or {}).get("done"):
        return None
    light = [t for t in index(store) if t.get("failed_at") == "dsr"]
    rows = sorted(full(store, [t["id"] for t in light]).values(),
                  key=lambda t: -((t.get("validation") or {}).get("sharpe") or 0))
    added = _add_shadows(store, [t for t in rows if t.get("recipe")][: limit * 20])[:limit]
    store.set_state(NEAR_WINNERS, {"done": now().isoformat(), "added": [t["name"] for t in added]})
    if added:
        from ..notify import notify

        notify(f"{len(added)} near-winners now run on paper as shadows",
               "They failed only the luck check. Shadows never graduate; after 2 months each gets a verdict.",
               detail="The best version of each idea that failed only the luck check: "
                      + "; ".join(t["name"] for t in added) + ".", store=store)
    return [t["name"] for t in added]


def shadow_report(store):
    """How the shadows have done: running, finished, and how many of the finished ones beat SPY."""
    from ..paper import strategies

    items = [s for s in strategies(store) if str(s.get("status", "")).startswith("shadow")]
    done = [s for s in items if s["status"] == "shadow_done"]
    return {"running": sum(s["status"] == "shadow" for s in items), "retired": sum(s["status"] == "shadow_retired" for s in items),
            "finished": len(done), "beat_spy": sum(1 for s in done if (s.get("verdict") or {}).get("beat_spy")),
            "by_rule": {r: sum(1 for s in items if s.get("failed_at") == r) for r in SHADOW_RULES}}


def calibrate(store, close):
    """Runs the known strategies through every rule except the holdout (loop.gates, the same code research uses).
    Saves and returns the results."""
    from . import engine
    from .loop import _dsr, family, gates, kind_of

    trials = [t for t in store.rows("research_trials") if kind_of(t) == "swing"]
    sharpes = [t["validation"]["sharpe"] for t in trials if t.get("validation")]
    spread = float(np.std(sharpes)) if len(sharpes) > 1 else 0.0
    n = max(len({family(t['recipe']) for t in trials if t.get('recipe')}), 1)  # idea families, as research counts
    results = []
    for name, what, recipe in KNOWN:
        recipe = {"name": name, "hypothesis": what, **recipe}
        scores = engine.evaluate(recipe, close)
        v = scores["validation"]
        t = {"recipe": recipe, "train": scores["train"], "validation": v, "dsr": _dsr(v, n, spread)}
        failed = gates(t, close, engine, scores.get("years"))
        row = {"name": name, "what": what, "sharpe": v and round(v["sharpe"], 2),
               "spy_sharpe": v and round(v["spy_sharpe"], 2),
               "failed_at": "validation" if failed == "no_result" else failed}
        row["result"] = f"failed: {LABELS[row['failed_at']].lower()}" if row["failed_at"] else "passed every rule before the locked test"
        results.append(row)
    state = {"ts": now().isoformat(), "trials_counted": n, "results": results,
             "passed": sum(r["failed_at"] is None for r in results)}
    store.set_state(CALIBRATION, state)
    return state
