from datetime import date, datetime
from zoneinfo import ZoneInfo

from fakes import minute_bars, trending_closes

from mackie.config import Settings
from mackie.strategies import intraday_orb, news_sentiment, weekly_momentum

ET = ZoneInfo("America/New_York")
DAY = date(2026, 10, 14)


def at(h, m):
    return datetime(2026, 10, 14, h, m, tzinfo=ET)


def test_orb_waits_for_range_then_buys_breakout():
    bars = minute_bars(DAY, [100.5, 101.5])
    assert intraday_orb.decide(bars, at(9, 40), False, False)["action"] == "hold"
    d = intraday_orb.decide(bars, at(10, 0), False, False)
    assert d["action"] == "buy"
    assert d["stop"] == 99.0
    assert d["target"] == 101.5 + 2 * (101.5 - 99.0)


def test_orb_no_breakout_no_trade_and_rules():
    bars = minute_bars(DAY, [100.2, 100.8])
    assert intraday_orb.decide(bars, at(10, 0), False, False)["action"] == "hold"
    breakout = minute_bars(DAY, [102.0])
    assert intraday_orb.decide(breakout, at(10, 0), False, True)["action"] == "hold"  # already traded
    assert intraday_orb.decide(breakout, at(15, 5), False, False)["action"] == "hold"  # too late
    assert intraday_orb.decide(breakout, at(15, 50), True, True)["action"] == "close"  # flatten
    assert intraday_orb.decide(None, at(10, 0), False, False)["action"] == "hold"


def test_weekly_picks_winner_or_bonds():
    pick, mom = weekly_momentum.decide(trending_closes(winner="EFA"), ("SPY", "EFA"), "AGG", "SHY")
    assert pick == "EFA"
    closes = trending_closes(winner="SHY")
    pick, _ = weekly_momentum.decide(closes, ("SPY", "EFA"), "AGG", "SHY")
    assert pick == "AGG"
    assert weekly_momentum.decide(closes.iloc[:100], ("SPY", "EFA"), "AGG", "SHY")[0] is None


def score(symbol, sentiment, confidence=0.9, materiality="high"):
    return {"symbol": symbol, "sentiment": sentiment, "confidence": confidence, "materiality": materiality, "headline": "x"}


def test_news_entries_filter_and_cap():
    s = Settings()
    scored = [score("AAPL", 0.8), score("MSFT", 0.5), score("NVDA", 0.9, materiality="low"), score("ZZZZ", 0.9),
              score("AMZN", 0.7, confidence=0.5), score("META", 0.75)]
    picks = [p["symbol"] for p in news_sentiment.entries(scored, {}, 0, s)]
    assert picks == ["AAPL", "META"]
    assert news_sentiment.entries(scored, {}, s.news_max_positions, s) == []


def test_news_exits_on_time_and_bad_news():
    s = Settings()
    holdings = {"AAPL": {"entry_date": "2026-10-09"}, "MSFT": {"entry_date": "2026-10-14"}}
    out = news_sentiment.exits(holdings, [score("MSFT", -0.8)], date(2026, 10, 14), s)
    assert set(out) == {"AAPL", "MSFT"}
