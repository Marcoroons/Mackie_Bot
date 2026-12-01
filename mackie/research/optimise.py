"""Optimising near-misses instead of only inventing new strategies.

Every strategy the factory tests is kept. The ones that came close (validation Sharpe at least NEAR of SPY's, but
they failed a rule) get worked on in two ways:

1. The code tunes them, free: it nudges one setting at a time (lookbacks, entry levels, the market filter, sizing,
   rebalancing, volatility target) and keeps a change only if it helps on the TRAINING years (1995-2012). The best
   tuned version is then tested like any new strategy (loop.score, the same rules), so the validation years stay
   an honest check. A change that would give it more than MAX_PARAMS settings isn't tried.
2. Part of each night's Claude batch is "improve these": Claude sees each near-miss's recipe, scores and why it
   failed, and proposes one improved version of each.

Improved versions keep a link to the strategy they came from (parent_id). They count as trials for the deflated
Sharpe like everything else. A strategy and all its improved versions are one idea, and an idea gets the locked
holdout once (loop.score): the first version to pass every other rule takes it. After that the idea is no longer a
near-miss, whichever way the test went: fitting it again would be fitting to the locked years. If it passed, its
winner is improved through opportunities() below, judged on validation against the winner, never on a second look.

Winners are improved too, not only failures (opportunities()). A winner gets another look when:
- it's on the paper desk and running in the bottom half of the range its backtest expected, or behind SPY;
- otherwise, at least every RETUNE_DAYS days (a routine look).
The code tunes up to TUNE_WINNERS swing winners a night and Claude gets the most urgent ones in an "improve these
winners" request. The benchmark for keeping a change: the new version must pass every rule again AND beat the
original's validation Sharpe by UPGRADE (10%). Then it joins the paper desk beside the original, which keeps running,
so marco compares both. A version that passes but isn't 10% better is kept as "not better" and goes nowhere.
"""
import copy
from collections import Counter

from . import engine
from .loop import MAX_PARAMS, _key, score, why_failed

NEAR = 0.85           # validation Sharpe at least this share of the floor (loop._bar) counts as a near-miss
MAX_CHILDREN = 3      # stop working on a strategy once it has this many improved versions
TUNE_PER_NIGHT = 20   # near-misses the code tunes each night
MAX_EVALS = 60        # backtests per near-miss while tuning
FACTORS = (0.5, 0.75, 1.25, 1.5)
MIN_GAIN = 1.05       # a tuned version must beat its parent's training Sharpe by 5%
STATE = "research_optimiser"
UPGRADE = 1.10        # an improved winner must beat the original's validation Sharpe by 10%
RETUNE_DAYS = 30      # every winner gets a routine look at least this often
URGENT_DAYS = 7       # a winner that's lagging on paper is looked at again at most this often
TUNE_WINNERS = 5      # winners the code tunes each night
WINNER_CHILDREN = 6   # stop improving a winner once it has this many improved versions

REASONS = {"no_result": "it never took a position",
           "validation": "its validation-years Sharpe was under the floor (0.5 swing, 1.0 day), SPY's move explained "
                         "all of its return (alpha not above 0), or a day trade traded too rarely",
           "money": "it didn't earn at least 4% a year more than cash in the validation years "
                    "(a day trade: it didn't grow 4% a year)",
           "walk_forward": "its validation Sharpe fell to under half its training Sharpe, so it looks fitted to the "
                           "training years",
           "consistency": "it beat cash (a day trade: made money) in only half of its training and validation years "
                          "or fewer",
           "params": "it has more than 8 settings that could be tuned, so it's easy to fit to the past",
           "prop": "kept small enough to stay inside a prop firm's 5% daily and 10% total loss limits, it no longer "
                   "earned 4% a year",
           "costs": "at double the trading costs its validation Sharpe fell under the floor (0.5 swing, "
                    "1.0 day)",
           "dsr": "its edge wasn't strong enough to rule out luck after counting every strategy tried",
           "robust": "nudging its settings 20% broke it, so the result looked fragile",
           "monte_carlo": "reshuffling its test years showed the edge over SPY was too often luck "
                          "(or, for a day trade, it needed its few best trades to make money)",
           "downturn": "it lost more than SPY in a past sell-off",
           "holdout": "it failed the locked holdout test",
           "upgrade": "it passed every test but wasn't 10% better than the winner it tried to improve"}
# Rules a near-miss may have failed and still be worked on (every rule before the locked test)
FIXABLE = ("validation", "money", "walk_forward", "consistency", "params", "prop", "dsr", "robust", "costs", "monte_carlo",
           "downturn")


def near_misses(trials, limit, skip=(), kind=None):
    """Strategies worth improving, closest to passing first. `kind` "swing" or "day" keeps only that kind."""
    from . import engine, intraday
    from .loop import _bar, kind_of, looks, roots

    def bar(t):
        return _bar(t.get("validation"), intraday if kind_of(t) == "day" else engine)

    children = Counter(t.get("parent_id") for t in trials if t.get("parent_id"))
    root, used = roots(trials), looks(trials)  # an idea that has had its one locked test isn't worked on again
    out = []
    for t in trials:
        v = t.get("validation") or {}
        if (t.get("id") and t["id"] not in skip and (kind is None or kind_of(t) == kind) and why_failed(t) in FIXABLE
                and v.get("sharpe", 0) > 0 and v["sharpe"] >= NEAR * bar(t)
                and children[t["id"]] < MAX_CHILDREN and root[t["id"]] not in used):
            out.append(t)
    out.sort(key=lambda t: t["validation"]["sharpe"] - bar(t), reverse=True)
    return out[:limit]


def is_upgrade(child, parent):
    """True if a version that passed every rule is worth running beside the winner it came from."""
    c, p = (child.get("validation") or {}).get("sharpe"), (parent.get("validation") or {}).get("sharpe")
    if c is None or p is None:
        return False
    return c >= UPGRADE * p if p > 0 else c > p


def opportunities(store, trials, limit, kind=None, today=None):
    """Winners worth improving now, most urgent first: [(trial, why)]. See the module docstring for the triggers."""
    from datetime import date

    from ..paper import strategies
    from .loop import kind_of

    today = today or date.today()
    looked = (store.get_state(STATE) or {}).get("winners_looked") or {}
    children = Counter(t.get("parent_id") for t in trials if t.get("parent_id"))
    paper = {s.get("trial_id"): s for s in strategies(store) if s["status"] in ("paper", "awaiting", "graduated")}
    urgent, routine = [], []
    for t in trials:
        if t.get("status") != "promoted" or not t.get("id") or children[t["id"]] >= WINNER_CHILDREN:
            continue
        if kind is not None and kind_of(t) != kind:
            continue
        last = looked.get(str(t["id"]))
        since = (today - date.fromisoformat(last)).days if last else 10_000
        st = (paper.get(t["id"]) or {}).get("stats") or {}
        band, growth, spy = st.get("band"), st.get("growth"), st.get("spy_growth")
        enough = st.get("days", 0) >= 20 and growth is not None
        if enough and band and growth < (band["low"] + band["high"]) / 2:
            why = (f"on paper it's at {growth:+.1%}, in the bottom half of what its backtest expected "
                   f"({band['low']:+.1%} to {band['high']:+.1%})")
        elif enough and spy is not None and growth < spy:
            why = f"on paper it's behind SPY ({growth:+.1%} vs {spy:+.1%})"
        else:
            why = None
        if why and since >= URGENT_DAYS:
            urgent.append((t, why))
        elif not why and since >= RETUNE_DAYS:
            routine.append((t, "a routine monthly look: it's doing fine, but a better version may exist"))
    sharpe = lambda x: (x[0].get("validation") or {}).get("sharpe") or 0  # noqa: E731
    return (urgent + sorted(routine, key=sharpe, reverse=True))[:limit]


def mark_looked(store, trials, today=None):
    from datetime import date

    state = store.get_state(STATE) or {}
    looked = state.get("winners_looked") or {}
    looked.update({str(t["id"]): (today or date.today()).isoformat() for t in trials})
    store.set_state(STATE, {**state, "winners_looked": looked})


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
            if _key(r) in seen or engine.count_params(r) > MAX_PARAMS:  # it would only fail the "few settings" rule
                continue
            seen.add(_key(r))
            s = train_sharpe(r)
            evals += 1
            if s is not None and s > best_s:
                best, best_s, improved = r, s, True
    return (best, best_s) if best_s >= start * MIN_GAIN else None


def tune(store, close, limit=TUNE_PER_NIGHT, winners=TUNE_WINNERS):
    """Tonight's code tuning: tunes the top near-misses and the swing winners due a look, and tests the tuned
    versions. Returns the new trials."""
    state = store.get_state(STATE) or {}
    done = set(state.get("tuned") or [])
    trials = store.rows("research_trials")
    picks = near_misses(trials, limit, skip=done, kind="swing")  # day trades are improved by Claude only
    due = [t for t, _ in opportunities(store, trials, winners, kind="swing")]
    recipes = []
    for t in picks + due:
        done.add(t["id"])
        found = tune_one(t["recipe"], close)
        if found:
            name = t["name"].removesuffix(" (tuned)")[:70] + " (tuned)"
            recipes.append((name, t.get("hypothesis"), found[0], t["id"], "tuned"))
    store.set_state(STATE, {**(store.get_state(STATE) or {}), "tuned": sorted(done)[-2000:]})
    mark_looked(store, due)
    if not recipes:
        return []
    return score(store, close, recipes, {"model": "code tuner", "cost": 0.0,
                                         "notes": f"Tuned {len(recipes)} of {len(picks)} near-misses and "
                                                  f"{len(due)} winners on the training years."})


def for_claude(t, why=None):
    """A near-miss (or, with `why`, a winner) as Claude sees it in an "improve these" request (never the holdout)."""
    tr, v = t.get("train") or {}, t.get("validation") or {}
    return {"name": t["name"], "hypothesis": t.get("hypothesis"), "recipe": t["recipe"],
            "train": {k: round(tr[k], 3) for k in ("growth", "vol", "sharpe", "alpha", "worst_drop", "spy_sharpe") if k in tr},
            "validation_sharpe": round(v.get("sharpe", 0), 2), "validation_spy_sharpe": round(v.get("spy_sharpe", 0), 2),
            "deflated_sharpe": round(t.get("dsr") or 0, 2),
            **({"passed_every_test": True, "why_look_again": why} if why else {"why_it_failed": REASONS[why_failed(t)]})}
