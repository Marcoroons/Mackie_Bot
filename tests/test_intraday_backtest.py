import numpy as np
import pandas as pd

from mackie import backtest as bt
from mackie import intraday_backtest as ib


def day_bars(date, closes, volume=1000):
    """5-minute bars from 9:30 ET; each bar opens at the previous close and spans +/-0.05 around its range."""
    idx = pd.date_range(f"{date} 09:30", periods=len(closes), freq="5min", tz="America/New_York")
    closes = np.asarray(closes, dtype=float)
    opens = np.r_[closes[0], closes[:-1]]
    return pd.DataFrame({"open": opens, "high": np.maximum(opens, closes) + 0.05,
                         "low": np.minimum(opens, closes) - 0.05, "close": closes, "volume": volume}, index=idx)


def test_orb_hits_target_without_lookahead():
    # Range 99.95-100.55 in the first 3 bars, breakout close 101 at bar 3, then a steady climb
    prices = [100, 100.5, 100.2, 101] + list(np.linspace(101.2, 104, 74))
    day = day_bars("2024-03-01", prices)
    sig = ib.opening_range_breakout(day)
    assert sig.entry_i == 4 and abs(sig.stop - 99.95) < 1e-9
    trade = ib.simulate(day, sig, cost=0.0)
    assert trade["entry"] == day["open"].iloc[4]  # bought at the next bar's open, not the signal bar's close
    assert trade["exit_reason"] == "target" and abs(trade["exit"] - sig.target) < 1e-9


def test_stop_checked_before_target_and_flat_by_close():
    prices = [100, 100.5, 100.2, 101] + [99.0] * 74
    day = day_bars("2024-03-01", prices)
    trade = ib.simulate(day, ib.opening_range_breakout(day), cost=0.0)
    assert trade["exit_reason"] == "stop" and trade["return"] < 0

    flat = day_bars("2024-03-04", [100, 100.5, 100.2, 101] + [101.1] * 74)
    trade = ib.simulate(flat, ib.opening_range_breakout(flat), cost=0.0)
    assert trade["exit_reason"] == "close" and trade["exit_time"].strftime("%H:%M") == "15:50"


def test_run_gap_fade_and_costs():
    up = day_bars("2024-03-01", np.full(78, 100.0))
    gap = day_bars("2024-03-04", np.r_[98.0, np.linspace(98.2, 100.5, 77)])
    bars = pd.concat([up, gap])
    daily, trades = ib.run(bars, ib.gap_fade, cost=0.001, gap_pct=1.0, stop_pct=1.0)
    assert len(trades) == 1 and trades.iloc[0]["exit_reason"] == "target"
    assert daily.iloc[0] == 0.0 and abs(daily.iloc[1] - trades.iloc[0]["return"]) < 1e-12
    gross = trades.iloc[0]["exit"] / trades.iloc[0]["entry"] - 1
    assert abs(trades.iloc[0]["return"] - (gross - 0.002)) < 1e-12


def test_strategy_params_and_volatility_matching():
    idx = pd.bdate_range("2015-01-01", periods=800)
    rng = np.random.default_rng(1)
    close = pd.DataFrame({t: 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, 800))) for t in bt.TICKERS}, index=idx)
    trend = bt.STRATEGIES["Trend filter"]
    assert trend.label("Trend filter", days=100) == "Trend filter (100)"
    assert trend.run(close, days=100).SPY.iloc[:99].sum() == 0
    net, _ = bt.backtest(trend.run(close), close)
    scaled, k = bt.match_volatility(net, 0.20)
    assert abs(scaled.std() * np.sqrt(252) - 0.20) < 1e-9 and k > 1
