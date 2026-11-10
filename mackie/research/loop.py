"""One research round: Claude proposes recipes, the engine scores them, the best are checked once on the holdout.

    python -m mackie research --per-round 8

Promotion rules (all in code, none up to Claude):
1. Validation Sharpe beats SPY's over the same years.
2. Deflated Sharpe on validation is at least MIN_DSR after counting every trial so far.
3. Robust: nudging every setting 20% up or down keeps at least 70% of the validation Sharpe.
4. Then, once only, the holdout: promoted if its Sharpe beats SPY's and it grows more than SPY at SPY's risk.
"""
import numpy as np

from ..store import now
from . import engine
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
    return bool(v) and v["sharpe"] > v["spy_sharpe"] and (t.get("dsr") or 0) >= MIN_DSR


def _robust(recipe, close, base_sharpe):
    for factor in (0.8, 1.2):
        v = engine.evaluate(engine.nudge(recipe, factor), close)["validation"]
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


def score(store, close, recipes, round_info):
    """Backtests new recipes [(name, hypothesis, recipe dict)], saves them as one round and promotes the ones that
    pass every rule. Returns the new trials."""
    trials = store.rows("research_trials")
    round_row = store.insert("research_rounds", {"ts": now(), **round_info})
    round_id = round_row["id"] if round_row else None

    seen = {_key(t["recipe"]) for t in trials}
    new = []
    for name, hypothesis, recipe in recipes:
        if not recipe["universe"] or not recipe["signals"] or _key(recipe) in seen:
            continue
        seen.add(_key(recipe))
        scores = engine.evaluate(recipe, close)
        new.append({"round_id": round_id, "ts": now(), "name": name, "hypothesis": hypothesis, "recipe": recipe,
                    "train": scores["train"], "validation": scores["validation"], "status": "tested"})

    # Deflate every validation Sharpe by the total number of trials and how spread out their Sharpes are
    everything = trials + new
    sharpes = [t["validation"]["sharpe"] for t in everything if t.get("validation")]
    spread = float(np.std(sharpes)) if len(sharpes) > 1 else 0.0
    for t in new:
        t["dsr"] = _dsr(t["validation"], len(everything), spread)
        if _passes_validation(t) and _robust(t["recipe"], close, t["validation"]["sharpe"]):
            t["holdout"] = engine.evaluate(t["recipe"], close, include_holdout=True)["holdout"]
            h = t["holdout"]
            beat = h and h["sharpe"] > h["spy_sharpe"] and h["growth_at_spy_risk"] > h["spy_growth"]
            t["status"] = "promoted" if beat else "failed_holdout"
        row = store.insert("research_trials", t)
        if row and row.get("id"):
            t["id"] = row["id"]
    print(f"round {round_id}: {len(new)} new recipes, {sum(t['status'] == 'promoted' for t in new)} promoted")
    return new


def _key(recipe):
    import json

    return json.dumps(recipe, sort_keys=True)
