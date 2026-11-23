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


def test_backtest_buy_and_hold_matches_price():
    idx = pd.bdate_range("2020-01-01", periods=300)
    close = pd.DataFrame({"SPY": 100 * np.exp(np.arange(300) * 0.001), "QQQ": 100.0}, index=idx)
    all_spy = pd.DataFrame({"SPY": 1.0, "QQQ": 0.0}, index=idx)
    net, held = bt.backtest(all_spy, close, cost=0.0)
    expected = close.SPY.iloc[-1] / close.SPY.iloc[0] - 1  # decided at the first close, held from the next day
    assert abs((1 + net).prod() - 1 - expected) < 1e-9 and held.SPY.iloc[0] == 0.0
    costly, _ = bt.backtest(all_spy, close, cost=0.001)  # one buy, charged once
    assert abs(net.sum() - costly.sum() - 0.001) < 1e-12
