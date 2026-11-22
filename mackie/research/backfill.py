"""One-off: strategies that passed research but never reached the paper desk (2026-11-22).

The paper desk only started taking research winners on 2026-11-18, and each night it only takes that night's new
winners. So strategies promoted before then were counted as "passed every test" but never put on paper. Most of them
were also scored before several of today's rules existed (money, walk-forward, consistency, params, prop, costs,
Monte Carlo, downturns).

This re-runs every such strategy through today's rules once. The ones that still pass every rule, the locked test
included, go on the paper desk as coded. The rest are marked with the rule they now fail. The locked test was already
seen once for these strategies, so re-scoring it leaks nothing new. marco gets one message.

Swing and day strategies are done separately: day ones need the 5-minute history, which is only loaded when asked.
"""
from ..store import now

DONE = "paper_backfill"
NOTE = "Re-tested on today's rules because it passed before the paper desk took research winners (2026-11-22)."


def missing(store):
    """Promoted trials that have never been on the paper desk."""
    from ..paper import strategies

    on_desk = {s.get("trial_id") for s in strategies(store)}
    return [t for t in store.rows("research_trials") if t.get("status") == "promoted" and t.get("id")
            and t["id"] not in on_desk]


def retest(t, data, lab):
    """Today's rules on one old winner. Returns the values to save on the trial (status, failed_at, scores)."""
    from .loop import gates

    s = lab.evaluate(t["recipe"], data, include_holdout=True)
    fresh = {"recipe": t["recipe"], "train": s["train"], "validation": s["validation"], "dsr": t.get("dsr")}
    failed = gates(fresh, data, lab, s.get("years"))
    values = {k: fresh[k] for k in ("train", "validation", "checks", "monte_carlo", "downturns") if fresh.get(k)}
    values["rechecked"] = NOTE
    if failed:
        return {**values, "status": "tested", "failed_at": failed}
    h = s.get("holdout")
    beat = bool(h and h["sharpe"] > h["spy_sharpe"] and h["growth_at_spy_risk"] > h["spy_growth"]
                and h.get("enough_trades", True))
    return {**values, "holdout": h, "status": "promoted" if beat else "failed_holdout",
            "failed_at": None if beat else "holdout"}


def run(store, close, load_days=None):
    """Re-tests the old winners not on paper. `load_days(markets)` gives 5-minute days for the day strategies
    (left out: they wait for a run that has it). Returns {"added": [names], "failed": {rule: n}} or None if done."""
    from .. import paper
    from ..notify import notify
    from . import engine, intraday
    from .loop import kind_of

    state, ran, added, failed = store.get_state(DONE) or {}, [], [], {}
    for kind in ("swing", "day"):
        if state.get(kind) or (kind == "swing" and close is None) or (kind == "day" and load_days is None):
            continue
        trials = [t for t in missing(store) if kind_of(t) == kind]
        lab = engine if kind == "swing" else intraday
        data = close if kind == "swing" else (load_days(intraday.markets([t["recipe"] for t in trials])) if trials else None)
        for t in trials:
            try:
                values = retest(t, data, lab)
            except Exception as e:
                print(f"backfill of trial {t['id']} failed: {e}")
                continue
            store.update("research_trials", {"id": t["id"]}, values)
            if values["status"] == "promoted":
                paper.add(store, {**t, **values}, kind=kind)
                added.append(t["name"])
            else:
                failed[values["failed_at"]] = failed.get(values["failed_at"], 0) + 1
        state[kind] = now().isoformat()
        ran.append(kind)
    if not ran:
        return None
    store.set_state(DONE, {**state, "added": (state.get("added") or []) + added,
                           "failed": {r: (state.get("failed") or {}).get(r, 0) + n for r, n in failed.items()}})
    if added or failed:
        from .checks import LABELS

        why = "; ".join(f"{LABELS.get(r, r)}: {n}" for r, n in sorted(failed.items(), key=lambda x: -x[1]))
        notify(f"{len(added)} older winners added to the paper desk",
               "Strategies that passed research before the paper desk existed were re-tested on today's rules.",
               detail=f"{len(added) + sum(failed.values())} strategies had passed research before the paper desk took "
                      f"winners, so they were never on paper. Re-tested on today's rules, {len(added)} still pass and "
                      f"are now on paper as coded" + (f": {'; '.join(added[:15])}" if added else "")
                      + (f" and {len(added) - 15} more" if len(added) > 15 else "") + "."
                      + (f" The rest now fail a rule (rule: how many): {why}." if failed else ""),
               store=store)
    return {"added": added, "failed": failed}
