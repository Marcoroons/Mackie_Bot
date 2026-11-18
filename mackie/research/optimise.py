"""Optimising near-misses instead of only inventing new strategies.

Every strategy the factory tests is kept. The ones that came close (validation Sharpe at least NEAR of SPY's, but
they failed a rule) get worked on in two ways:

1. The code tunes them, free: it nudges one setting at a time (lookbacks, entry levels, the market filter, sizing,
   rebalancing, volatility target) and keeps a change only if it helps on the TRAINING years (1995-2012). The best
   tuned version is then tested like any new strategy, so the validation years stay an honest check.
2. Part of each night's Claude batch is "improve these": Claude sees each near-miss's recipe, scores and why it
   failed, and proposes one improved version of each.

Improved versions keep a link to the strategy they came from (parent_id). They count as trials for the deflated
Sharpe like everything else, and the locked holdout is only ever touched by a version that passes every other rule.
Strategies that already failed the holdout aren't re-tuned: fitting them again would be fitting to the locked years.
"""
import copy
from collections import Counter

from . import engine
from .loop import _key, score, why_failed

NEAR = 0.85           # validation Sharpe at least this share of SPY's counts as a near-miss
MAX_CHILDREN = 3      # stop working on a strategy once it has this many improved versions
TUNE_PER_NIGHT = 20   # near-misses the code tunes each night
MAX_EVALS = 60        # backtests per near-miss while tuning
FACTORS = (0.5, 0.75, 1.25, 1.5)
MIN_GAIN = 1.05       # a tuned version must beat its parent's training Sharpe by 5%
STATE = "research_optimiser"

REASONS = {"no_result": "it never took a position",
           "validation": "its validation-years Sharpe didn't beat SPY's (or, for a day trade, it traded too rarely)",
           "dsr": "its edge wasn't strong enough to rule out luck after counting every strategy tried",
           "robust": "nudging its settings 20% broke it, so the result looked fragile",
           "holdout": "it failed the locked holdout test"}


def near_misses(trials, limit, skip=(), kind=None):
    """Strategies worth improving, closest to passing first. `kind` "swing" or "day" keeps only that kind."""
    from .loop import kind_of

    children = Counter(t.get("parent_id") for t in trials if t.get("parent_id"))
    out = []
    for t in trials:
        v = t.get("validation") or {}
        if (t.get("id") and t["id"] not in skip and (kind is None or kind_of(t) == kind) and why_failed(t) in ("validation", "dsr", "robust")
                and v.get("sharpe", 0) > 0 and v["sharpe"] >= NEAR * v.get("spy_sharpe", 0)
                and children[t["id"]] < MAX_CHILDREN):
            out.append(t)
    out.sort(key=lambda t: t["validation"]["sharpe"] - t["validation"].get("spy_sharpe", 0), reverse=True)
    return out[:limit]


def _variants(recipe):
    """Every one-change version of a recipe."""
    def edit(fn):
        r = copy.deepcopy(recipe)
        fn(r)
        return r

    for i, s in enumerate(recipe["signals"]):
        for k, v in engine.clean_params(s["type"], s.get("params")).items():
            for f in FACTORS:
                yield edit(lambda r, i=i, k=k, f=f, v=v: r["signals"][i]["params"].update({k: float(max(round(v * f), 1))}))
    if recipe.get("regime_filter"):
        yield edit(lambda r: r.update(regime_filter=False))
        for f in (0.75, 1.25):
            yield edit(lambda r, f=f: r.update(regime_days=int((r.get("regime_days") or 200) * f)))
    else:
        yield edit(lambda r: r.update(regime_filter=True, regime_days=200))
    yield edit(lambda r: r.update(sizing="equal" if r.get("sizing") == "inverse_vol" else "inverse_vol"))
    for reb in ("D", "W", "M"):
        if reb != recipe.get("rebalance"):
            yield edit(lambda r, reb=reb: r.update(rebalance=reb))
    if recipe.get("target_vol"):
        for f in (0.75, 1.25):
            yield edit(lambda r, f=f: r.update(target_vol=round(r["target_vol"] * f, 3)))
    else:
        yield edit(lambda r: r.update(target_vol=0.12, max_leverage=max(r.get("max_leverage") or 1.0, 1.5)))


def tune_one(recipe, close, max_evals=MAX_EVALS):
    """Hill-climbs on the training years only. Returns (better recipe, its training Sharpe) or None."""
    def train_sharpe(r):
        tr = engine.evaluate(r, close)["train"]
        return tr["sharpe"] if tr else None

    start = train_sharpe(recipe)
    if start is None or start <= 0:
        return None
    best, best_s, evals, seen = recipe, start, 1, {_key(recipe)}
    improved = True
    while improved and evals < max_evals:
        improved = False
        for r in _variants(best):
            if evals >= max_evals:
                break
            if _key(r) in seen:
                continue
            seen.add(_key(r))
            s = train_sharpe(r)
            evals += 1
            if s is not None and s > best_s:
                best, best_s, improved = r, s, True
    return (best, best_s) if best_s >= start * MIN_GAIN else None


def tune(store, close, limit=TUNE_PER_NIGHT):
    """Tonight's code tuning: tunes the top near-misses and tests the tuned versions. Returns the new trials."""
    state = store.get_state(STATE) or {}
    done = set(state.get("tuned") or [])
    trials = store.rows("research_trials")
    picks = near_misses(trials, limit, skip=done, kind="swing")  # day trades are improved by Claude only
    recipes = []
    for t in picks:
        done.add(t["id"])
        found = tune_one(t["recipe"], close)
        if found:
            name = t["name"].removesuffix(" (tuned)")[:70] + " (tuned)"
            recipes.append((name, t.get("hypothesis"), found[0], t["id"], "tuned"))
    store.set_state(STATE, {**state, "tuned": sorted(done)[-2000:]})
    if not recipes:
        return []
    return score(store, close, recipes, {"model": "code tuner", "cost": 0.0,
                                         "notes": f"Tuned {len(recipes)} of {len(picks)} near-misses on the training years."})


def for_claude(t):
    """A near-miss as Claude sees it in an "improve these" request (never the holdout)."""
    tr, v = t.get("train") or {}, t.get("validation") or {}
    return {"name": t["name"], "hypothesis": t.get("hypothesis"), "recipe": t["recipe"],
            "train": {k: round(tr[k], 3) for k in ("growth", "vol", "sharpe", "worst_drop", "spy_sharpe") if k in tr},
            "validation_sharpe": round(v.get("sharpe", 0), 2), "validation_spy_sharpe": round(v.get("spy_sharpe", 0), 2),
            "deflated_sharpe": round(t.get("dsr") or 0, 2), "why_it_failed": REASONS[why_failed(t)]}
