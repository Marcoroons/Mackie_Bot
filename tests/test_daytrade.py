import numpy as np
import pandas as pd
import pytest
from daytrade_fakes import fake_bars

from mackie.daytrade import engine
from mackie.daytrade.spec import PAIR_ENTRIES, ENTRIES, DayStrategy


def one_day(date, closes, prev_close=100.0):
    """A flat day at prev_close, then `date` with bars that open at the previous bar's close."""
    def frame(day, opens, closes):
        idx = pd.date_range(f"{day} 09:30", periods=len(closes), freq="5min", tz="America/New_York")
        return pd.DataFrame({"open": opens, "high": np.maximum(opens, closes) + 0.05,
                             "low": np.minimum(opens, closes) - 0.05, "close": closes, "volume": 1000.0}, index=idx)

    closes = np.asarray(closes, float)
    prev = frame(pd.Timestamp(date) - pd.Timedelta(days=1), np.full(10, prev_close), np.full(10, prev_close))
    return engine.prepare(pd.concat([prev, frame(pd.Timestamp(date).date(), np.r_[closes[0], closes[:-1]], closes)]))[-1]


def test_short_breakout_enters_next_bar_and_stops_first():
    # Opening range 99.45-100.05 over 3 bars, close below it at bar 3, then a rally through the stop
    day = one_day("2024-03-01", [100, 99.8, 99.5, 99.0] + [101.0] * 74)
    s = DayStrategy(name="t", entry="opening_range_breakout", direction="short", earliest_entry="09:35")
    trades = engine.trade_day(day, s, s.settings())
    assert len(trades) == 1
    t = trades[0]
    assert t["side"] == "short" and t["entry"] == day.open[4] and t["entry_time"] == "09:50"
    assert t["exit_reason"] == "stop" and t["return"] < 0


def test_gap_fade_targets_previous_close_and_time_exit():
    day = one_day("2024-03-01", [98.0] * 10 + list(np.linspace(98.2, 101, 68)), prev_close=100.0)
    s = DayStrategy(name="t", entry="gap_fade", direction="long", target="natural", stop_pct=1.0,
                    earliest_entry="09:35", cost_pct=0)
    t = engine.trade_day(day, s, s.settings())[0]
    assert t["exit_reason"] == "target" and t["exit"] == pytest.approx(100.0, abs=0.05)
    late = DayStrategy(name="t", entry="gap_fade", direction="long", target="pct", target_value=9, stop_pct=5,
                       earliest_entry="09:35", exit_time="12:00")
    t = engine.trade_day(day, late, late.settings())[0]
    assert t["exit_reason"] == "time"


def test_entries_all_run_and_exam_is_split_off():
    days = {s: engine.prepare(fake_bars(s, days=150)) for s in ("QQQ", "SPY")}
    for entry in ENTRIES:
        pair = entry in PAIR_ENTRIES  # two legs: QQQ traded against SPY
        markets = {"markets": ["QQQ"], "hedge": "SPY"} if pair else {"markets": ["QQQ", "SPY"]}
        r = engine.evaluate({"name": entry, "entry": entry, **markets, "earliest_entry": "09:35"},
                            days, include_exam=True)
        assert "error" not in r and r["exam_starts"] > r["period"][0]
        assert set(r["by_market"]) == ({"QQQ"} if pair else {"QQQ", "SPY"})
    assert "exam" not in engine.evaluate({"name": "x", "entry": "vwap_trend", "markets": ["QQQ"]}, days)


def test_filters_and_validation():
    with pytest.raises(ValueError):
        DayStrategy(name="x", entry="gap_fade", markets=["BTCUSD"])
    s = DayStrategy(name="x", entry="rsi_reversion", params={"level": 99}, start="2010-01-01")
    assert s.settings()["level"] == 40 and str(s.start) == "2016-01-01"
    day = one_day("2024-03-01", [100] * 78, prev_close=100.0)
    assert engine._day_allowed(day, DayStrategy(name="x", entry="gap_fade", min_gap_pct=0.5)) == (False, False)
