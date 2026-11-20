"""Sharpe is measured above cash, so a strategy that mostly sits in cash can't look skilful."""
import numpy as np
from test_research import market

from mackie import paper
from mackie.research import engine, recheck
from mackie.store import MemoryStore

NEAR_CASH = {"universe": ["XLP", "XLU", "IEF"], "signals": [{"type": "breakout", "params": {"entry_days": 150, "exit_days": 80}, "weight": 1.0}],
             "regime_filter": False, "regime_days": None, "sizing": "inverse_vol", "target_vol": 0.01, "max_leverage": 1.0,
             "rebalance": "M", "allow_short": False}


def closes():
    close = market(3)
    rng = np.random.default_rng(9)
    close["SHY"] = 100 * np.cumprod(1 + rng.normal(0.00012, 0.0004, len(close)))  # ~3% a year, barely moves
    return close


def test_a_near_cash_strategy_no_longer_looks_skilful():
    close = closes()
    net, _ = engine.returns(NEAR_CASH, close)
    v = engine.window(net, engine.VALIDATION)
    raw = v.mean() / v.std() * np.sqrt(252)
    s = engine.evaluate(NEAR_CASH, close)["validation"]
    assert raw > 1 and s["sharpe"] < 0 and s["sharpe"] < raw - 1  # most of the "skill" was the cash rate
    assert 0.02 < s["cash_growth"] < 0.04


def test_recheck_retires_paper_strategies_that_only_earned_cash(monkeypatch):
    close, store, sent = closes(), MemoryStore(verbose=False), []
    monkeypatch.setattr("mackie.notify.notify", lambda title, *a, **kw: sent.append(title))
    inflated = {"sharpe": 3.0, "spy_sharpe": 0.5, "days": 1700, "skew": 0, "kurtosis": 3}
    store.insert("research_trials", {"name": "Near cash", "recipe": NEAR_CASH, "status": "promoted", "validation": inflated})
    [row] = store.rows("research_trials")
    paper.add(store, row)
    out = recheck.run(store, close)
    [t] = store.rows("research_trials")
    assert t["validation"]["sharpe"] <= t["validation"]["spy_sharpe"]
    assert t["status"] == "tested" and t["failed_at"] == "validation"
    assert out["retired"] == ["Near cash"] and paper.strategies(store)[0]["status"] == "retired"
    assert sent and "Sharpe fix" in sent[0]
    assert t["validation"]["sharpe"] < 1 and out["rescored"] == 1
    assert recheck.run(store, close) is None  # once only
