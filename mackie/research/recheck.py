"""One-off re-test after the Sharpe fix (2026-11-21).

Until then the research Sharpe was measured on raw returns. Money a strategy left idle earns the short-term Treasury
rate, so a strategy that mostly sat in cash had a tiny swing and a high Sharpe without any skill. Sharpe is now
measured on the return above cash (mackie/research/engine.py, stats).

This re-scores every swing trial once with the corrected Sharpe: training, validation and, for strategies that
already took it, the locked test (those years were already seen, so re-scoring them leaks nothing new). A promoted
strategy that no longer beats SPY in validation or the locked test is marked failed, and its paper desk strategy is
retired with the reason, and marco gets one message listing them. Day trades aren't touched: they hold nothing
overnight, so they never earned the cash rate.
"""
from ..store import now

DONE = "sharpe_above_cash"


def run(store, close, force=False):
    """Returns {"rescored", "retired": [names]} or None if it already ran."""
    from .. import paper
    from ..notify import notify
    from . import engine
    from .loop import kind_of

    if not force and (store.get_state(DONE) or {}).get("done"):
        return None
    rescored, failed = 0, {}
    for t in store.rows("research_trials"):
        if kind_of(t) != "swing" or not t.get("validation") or not t.get("id"):
            continue
        try:
            s = engine.evaluate(t["recipe"], close, include_holdout=bool(t.get("holdout")))
        except Exception as e:
            print(f"recheck of trial {t.get('id')} failed: {e}")
            continue
        v = s["validation"]
        if not v:
            continue
        values = {"train": s["train"], "validation": {**t["validation"], **v}}
        if t.get("holdout") and s.get("holdout"):
            values["holdout"] = {**t["holdout"], **s["holdout"]}
        if t.get("status") == "promoted":
            h = values.get("holdout") or {}
            if v["sharpe"] <= v["spy_sharpe"]:
                values.update(status="tested", failed_at="validation")
            elif h and not (h["sharpe"] > h["spy_sharpe"] and h["growth_at_spy_risk"] > h["spy_growth"]):
                values.update(status="failed_holdout", failed_at="holdout")
            if "status" in values:
                values["rechecked"] = "Failed once Sharpe was measured above cash (2026-11-21)."
                failed[t["id"]] = values
        store.update("research_trials", {"id": t["id"]}, values)
        rescored += 1

    items, retired = paper.strategies(store), []
    for p in items:
        if p.get("trial_id") in failed and p["status"] in ("paper", "awaiting"):
            v = failed[p["trial_id"]]["validation"]
            p.update(status="retired", decided=now().isoformat(),
                     reason=f"Retired after the Sharpe fix: measured above cash, its validation Sharpe is "
                            f"{v['sharpe']:.2f} vs SPY {v['spy_sharpe']:.2f}. Most of its return was interest on idle cash.")
            retired.append(p["name"])
    paper._save(store, items)
    store.set_state(DONE, {"done": now().isoformat(), "rescored": rescored, "failed": len(failed), "retired": retired})
    if retired:
        notify(f"{len(retired)} paper strategies retired after the Sharpe fix",
               "Strategies that only looked good because idle cash earns interest were retired.",
               detail="Sharpe is now measured on the return above cash. These no longer beat SPY and were retired: "
                      + "; ".join(retired[:20]) + ("" if len(retired) <= 20 else f" and {len(retired) - 20} more") + ".",
               store=store)
    return {"rescored": rescored, "retired": retired}
