import numpy as np
import pandas as pd

from mackie import bot_backtest as rb
from mackie.config import Settings
from test_intraday_backtest import day_bars


def daily(prices, start="2024-03-04"):
    """Daily OHLC where each day opens at the previous close and moves +/-1% around it."""
    idx = pd.bdate_range(start, periods=len(prices))
    close = pd.Series(prices, index=idx, dtype=float)
    open_ = close.shift(1).fillna(close.iloc[0])
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * 1.01,
                         "low": np.minimum(open_, close) * 0.99, "close": close})


def score(symbol, when, sentiment=0.8, confidence=0.9, materiality="high", headline="news"):
    return {"symbol": symbol, "published_at": pd.Timestamp(when, tz="America/New_York").tz_convert("UTC"),
            "sentiment": sentiment, "confidence": confidence, "materiality": materiality, "headline": headline}


def test_intraday_sizes_by_risk_and_budget():
    s = Settings()
    climb = [100, 100.5, 100.2, 101] + list(np.linspace(101.2, 104, 74))
    bars = {sym: day_bars("2024-03-01", climb) for sym in s.intraday_symbols}
    daily_ret, trades = rb.replay_intraday(bars, s, cost=0.0)
    # risk per share ~1% of price -> 1% risk / 1% = 100% of budget, capped at 20%/30% of the account = 2/3;
    # the second trade gets the 1/3 left and the third is skipped
    assert len(trades) == 2
    assert np.allclose(trades["share"], [2 / 3, 1 / 3])
    assert abs(daily_ret.iloc[0] - (trades["share"] * trades["return"]).sum()) < 1e-12


def test_news_entry_timing_target_and_threshold():
    s = Settings()
    ohlc = {"AAPL": daily([100, 100, 103, 108, 108, 108]), "MSFT": daily([50] * 6)}
    scores = pd.DataFrame([
        score("AAPL", "2024-03-04 20:00"),            # after the close -> buy Tuesday's open (100)
        score("MSFT", "2024-03-05 08:00", 0.5),       # below the sentiment threshold -> ignored
        score("MSFT", "2024-03-05 11:00", materiality="low"),  # low materiality -> ignored
    ])
    daily_ret, trades = rb.replay_news(scores, ohlc, s, cost=0.0)
    assert len(trades) == 1
    t = trades.iloc[0]
    assert t["entry_date"] == pd.Timestamp("2024-03-05") and t["entry"] == 100
    # Wednesday: open 100, high 103*1.01 < 106; Thursday: open 103, high 108*1.01 >= 106 -> target
    assert t["exit_reason"] == "target" and t["exit_date"] == pd.Timestamp("2024-03-07") and abs(t["exit"] - 106) < 1e-9
    assert abs(t["return"] - 0.06) < 1e-9
    # a quarter of the budget, marked to each close: +3% on Wednesday, then 103 -> 106 on Thursday
    assert np.allclose(daily_ret.loc["2024-03-06":"2024-03-07"], [0.25 * 0.03, 0.25 * (106 / 103 - 1)])
    assert (daily_ret.drop(pd.to_datetime(["2024-03-06", "2024-03-07"])) == 0).all()


def test_news_time_exit_and_stale_news():
    s = Settings()
    ohlc = {"AAPL": daily([100, 100, 101, 100.5, 101, 100.8, 101])}
    scores = pd.DataFrame([score("AAPL", "2024-03-04 08:00"), score("AAPL", "2024-03-01 09:00")])  # 2nd is stale
    _, trades = rb.replay_news(scores, ohlc, s, cost=0.0)
    assert len(trades) == 1 and trades.iloc[0]["exit_reason"].startswith("held 3")
    assert trades.iloc[0]["exit_date"] == pd.Timestamp("2024-03-07")


def test_combine_weights_by_allocation():
    s = Settings()
    idx = pd.bdate_range("2024-01-01", periods=3)
    out = rb.combine({"intraday": pd.Series(0.01, idx), "weekly": pd.Series(0.02, idx), "news": pd.Series(0.0, idx)}, s)
    assert np.allclose(out, 0.3 * 0.01 + 0.4 * 0.02)


def test_backfill_scores_new_headlines_once():
    from datetime import datetime, timedelta, timezone

    from fakes import FakeBroker, FakeScorer

    from mackie.news_backfill import backfill
    from mackie.store import MemoryStore

    s = Settings()
    t = datetime.now(timezone.utc) - timedelta(days=2)
    news = [{"id": str(i), "headline": f"h{i}", "summary": "", "source": "x", "symbols": ["AAPL", "SPY"],
             "created_at": t + timedelta(minutes=i), "url": ""} for i in range(5)]
    store = MemoryStore(verbose=False)
    scorer = FakeScorer({"AAPL": {"sentiment": 0.5, "confidence": 0.8, "materiality": "low", "reasoning": "r"}})
    assert backfill(s, FakeBroker(news=news), store, scorer, days=10, max_articles=3) == 3
    assert backfill(s, FakeBroker(news=news), store, scorer, days=10, max_articles=10) == 2  # skips the 3 done
    rows = store.tables["news_history"]
    assert len(rows) == 5 and {r["symbol"] for r in rows} == {"AAPL"}
