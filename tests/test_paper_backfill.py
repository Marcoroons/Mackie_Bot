"""Old winners that never reached the paper desk are re-tested on today's rules once, and the survivors go on paper."""
from test_research import market
from test_sharpe_above_cash import NEAR_CASH

from mackie import paper
from mackie.research import backfill, engine
from mackie.store import MemoryStore

HOLDOUT = {"sharpe": 1.2, "alpha": 0.05, "growth": 0.09, "cash_growth": 0.02, "spy_sharpe": 0.5}


def test_old_winners_are_retested_and_survivors_go_on_paper(monkeypatch):
    close, store, sent = market(3), MemoryStore(verbose=False), []
    monkeypatch.setattr("mackie.notify.notify", lambda title, *a, **kw: sent.append((title, kw.get("detail"))))
    for name in ("Old good", "Old bad", "On paper"):
        store.insert("research_trials", {"name": name, "recipe": {**NEAR_CASH, "max_leverage": len(name)},
                                         "status": "promoted", "validation": {"sharpe": 2}, "dsr": 0.99})
    *_, already = store.rows("research_trials")
    paper.add(store, already)
    assert paper.pipeline(store)["passed_not_on_paper"] == 2

    monkeypatch.setattr("mackie.research.loop.gates", lambda t, *a: "money" if t["recipe"]["max_leverage"] == 7 else None)
    real = engine.evaluate
    monkeypatch.setattr(engine, "evaluate", lambda r, c, include_holdout=False:
                        {**real(r, c), "holdout": HOLDOUT} if include_holdout else real(r, c))
    out = backfill.run(store, close)

    assert out == {"added": ["Old good"], "failed": {"money": 1}}
    rows = {t["name"]: t for t in store.rows("research_trials")}
    assert rows["Old good"]["status"] == "promoted" and rows["Old good"]["holdout"] == HOLDOUT
    assert rows["Old bad"]["status"] == "tested" and rows["Old bad"]["failed_at"] == "money"
    assert sorted(s["name"] for s in paper.strategies(store)) == ["Old good", "On paper"]
    assert paper.pipeline(store)["passed_not_on_paper"] == 0
    assert len(sent) == 1 and "1 older winners" in sent[0][0] and "Earn 4% a year above cash: 1" in sent[0][1]
    assert backfill.run(store, close) is None  # swing done once; day waits for the 5-minute history
    assert store.get_state(backfill.DONE).get("day") is None
