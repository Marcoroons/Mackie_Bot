import numpy as np
import pandas as pd

from mackie import backtest as bt
from mackie.config import Settings
from mackie.risk import RiskManager


def account(equity=100_000, last=100_000):
    return {"equity": equity, "last_equity": last, "cash": equity, "buying_power": equity}


def test_halts():
    s = Settings()
    assert not RiskManager(s, account()).halted
    assert "daily loss" in RiskManager(s, account(97_000, 100_000)).halt_reason
    assert "drawdown" in RiskManager(s, account(80_000, 80_500), peak_equity=100_000).halt_reason
    s.trading_enabled = False
    assert RiskManager(s, account()).halted


def test_sizing_and_caps():
    s = Settings()
    r = RiskManager(s, account())
    # budget 30k, risk 1% = $300 over $2 risk/share = 150 shares; size cap 20k/100 = 200; budget 300
    assert r.size_by_risk(0.30, 100.0, 98.0) == 150
    assert r.size_by_risk(0.30, 100.0, 101.0) == 0
    assert r.approve_buy("X", 15_000, 100)[0]
    assert not r.approve_buy("X", 25_000, 100)[0]
    assert r.approve_buy("SPY", 39_000, 100, max_pct=0.40)[0]
    assert not RiskManager(s, account(97_000, 100_000)).approve_buy("X", 1_000, 100)[0]


def test_backtest_buy_and_hold_matches_price():
    idx = pd.bdate_range("2020-01-01", periods=300)
    close = pd.DataFrame({"SPY": 100 * np.exp(np.arange(300) * 0.001), "QQQ": 100.0}, index=idx)
    net, held = bt.backtest(bt.buy_and_hold(close), close, cost=0.0)
    expected = close.SPY.iloc[-1] / close.SPY.iloc[0] - 1  # decided at the first close, held from the next day
    assert abs((1 + net).prod() - 1 - expected) < 1e-9
    w = bt.trend_filter(close, days=50)
    assert w.SPY.iloc[:49].sum() == 0 and w.SPY.iloc[-1] == 1.0
