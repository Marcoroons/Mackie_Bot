"""One research round: Claude proposes recipes, the engine scores them, the best are checked once on the holdout.

    python -m mackie research --per-round 8

Promotion rules (all in code, none up to Claude):
1. Validation Sharpe beats SPY's over the same years.
2. Deflated Sharpe on validation is at least MIN_DSR after counting every trial so far.
3. Robust: nudging every setting 20% up or down keeps at least 70% of the validation Sharpe.
4. Monte Carlo (mackie/research/montecarlo.py): resampling the validation years, it beats SPY's Sharpe in at least
   80% of runs; a day trade must also still make money without its best 5% of trades.
5. Downturns (mackie/research/downturns.py): in every past sell-off inside its tested years, it lost no more than
   SPY over the same dates.
6. Then, once only, the holdout: promoted if its Sharpe beats SPY's and it grows more than SPY at SPY's risk.

Day-trade strategies (mackie/research/intraday.py) go through the same rules with their own engine and years, and
also need enough trades. Each kind is deflated by its own number of trials.
"""
import numpy as np

from ..store import now
from . import downturns, engine, intraday, montecarlo
from .researcher import to_dict

MIN_DSR = 0.95
ROBUST_KEEP = 0.7


def _dsr(validation, n_trials, spread):
    if not validation:
        return 0.0
    return engine.deflated_sharpe(validation["sharpe"], validation["days"], validation["skew"], validation["kurtosis"],
                                  n_trials, spread)


def _passes_validation(t):
    v = t.get("validation")
    return (bool(v) and v["sharpe"] > v["spy_sharpe"] and v.get("enough_trades", True)
            and (t.get("dsr") or 0) >= MIN_DSR)


def why_failed(t):
    """Which rule a trial failed: no_result, validation, dsr, robust, monte_carlo, downturn or holdout (None if it was promoted)."""
    if t.get("failed_at") or t.get("status") == "promoted":
        return t.get("failed_at")
    v = t.get("validation")
    if not v:
        return "no_result"
    if t.get("status") == "failed_holdout":
        return "holdout"
    if v["sharpe"] <= v["spy_sharpe"] or not v.get("enough_trades", True):
        return "validation"
    return "dsr" if (t.get("dsr") or 0) < MIN_DSR else "robust"


def _robust(recipe, data, base_sharpe, lab=engine):
    for factor in (0.8, 1.2):
        v = lab.evaluate(lab.nudge(recipe, factor), data)["validation"]
        if not v or v["sharpe"] < ROBUST_KEEP * base_sharpe:
            return False
    return True


def run_round(store, researcher, close, count=8):
    """One round, right now (python -m mackie research). The worker uses the batch factory instead."""
    trials = store.rows("research_trials")
    rounds = store.rows("research_rounds", order="id", desc=True, limit=5)
    notes = [r["notes"] for r in rounds if r.get("notes")]
    proposal = researcher.propose(trials, len(trials), notes, count)
    if proposal is None:
        return None
    return score(store, close, [(r.name, r.hypothesis, to_dict(r)) for r in proposal.recipes],
                 {"model": researcher.model, "notes": proposal.notes})


def kind_of(t):
    return "day" if intraday.is_day(t) else "swing"


def score(store, close, recipes, round_info, kind="swing"):
    """Backtests new recipes [(name, hypothesis, recipe dict[, parent trial id, origin])], saves them as one round
    and promotes the ones that pass every rule. Every trial is kept, with the rule it failed. Returns the new trials.
    `close` is the daily closes for swing recipes, or the 5-minute days by market for day recipes (kind "day")."""
    lab = intraday if kind == "day" else engine
    trials = [t for t in store.rows("research_trials") if kind_of(t) == kind]
    round_row = store.insert("research_rounds", {"ts": now(), **round_info})
    round_id = round_row["id"] if round_row else None

    seen = {_key(t["recipe"]) for t in trials}
    new = []
    for name, hypothesis, recipe, *extra in recipes:
        empty = not recipe.get("markets") if kind == "day" else not recipe["universe"] or not recipe["signals"]
        if empty or _key(recipe) in seen:
            continue
        seen.add(_key(recipe))
        scores = lab.evaluate(recipe, close)
        new.append({"round_id": round_id, "ts": now(), "name": name, "hypothesis": hypothesis, "recipe": recipe,
                    "train": scores["train"], "validation": scores["validation"], "status": "tested",
                    "parent_id": extra[0] if extra else None, "origin": extra[1] if len(extra) > 1 else "claude"})

    # Deflate every validation Sharpe by the total number of trials and how spread out their Sharpes are
    by_id = {t.get("id"): t for t in trials}
    everything = trials + new
    sharpes = [t["validation"]["sharpe"] for t in everything if t.get("validation")]
    spread = float(np.std(sharpes)) if len(sharpes) > 1 else 0.0
    for t in new:
        t["dsr"] = _dsr(t["validation"], len(everything), spread)
        passed = _passes_validation(t) and _robust(t["recipe"], close, t["validation"]["sharpe"], lab)
        if passed:
            t["monte_carlo"] = montecarlo.check(t, close, lab)
            if not t["monte_carlo"]["passed"]:
                passed, t["failed_at"] = False, "monte_carlo"
        if passed:
            t["downturns"] = downturns.check(t, close, lab)
            if not t["downturns"]["passed"]:
                passed, t["failed_at"] = False, "downturn"
        if passed:
            t["holdout"] = lab.evaluate(t["recipe"], close, include_holdout=True)["holdout"]
            h = t["holdout"]
            beat = (h and h["sharpe"] > h["spy_sharpe"] and h["growth_at_spy_risk"] > h["spy_growth"]
                    and h.get("enough_trades", True))
            t["status"] = "promoted" if beat else "failed_holdout"
            t["downturns"]["locked"] = downturns.locked(t, close, lab)  # shown only, after the one locked test
            from .optimise import is_upgrade  # optimise imports this module, so not at the top

            parent = by_id.get(t.get("parent_id"))
            if beat and parent and parent.get("status") == "promoted" and not is_upgrade(t, parent):
                t["status"], t["failed_at"] = "not_better", "upgrade"  # passed, but not 10% better than its winner
        t["failed_at"] = t.get("failed_at") or why_failed(t)
        row = store.insert("research_trials", t)
        if row and row.get("id"):
            t["id"] = row["id"]
    print(f"round {round_id} ({kind}): {len(new)} new recipes, {sum(t['status'] == 'promoted' for t in new)} promoted")
    return new


def _key(recipe):
    import json

    return json.dumps(recipe, sort_keys=True)
