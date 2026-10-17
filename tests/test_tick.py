from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fakes import FakeBroker, FakeScorer, minute_bars, trending_closes

from mackie import bots
from mackie.config import Settings
from mackie.store import MemoryStore

ET = ZoneInfo("America/New_York")


@pytest.fixture
def at_time(monkeypatch):
    def set_time(h, m, day=(2026, 10, 14)):
        fixed = datetime(*day, h, m, tzinfo=ET)

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz) if tz else fixed

        monkeypatch.setattr(bots, "datetime", FrozenDatetime)
        return fixed

    return set_time


def test_tick_runs_all_bots_and_saves_snapshot(at_time):
    now = at_time(10, 30)
    news = [{"id": "n1", "headline": "Apple beats earnings, raises guidance", "summary": "", "source": "benzinga",
             "symbols": ["AAPL"], "created_at": datetime.now(timezone.utc) - timedelta(minutes=5), "url": "u"}]
    broker = FakeBroker(bars={"QQQ": minute_bars(now.date(), [100.5, 101.6])}, news=news, closes=trending_closes(winner="SPY"))
    store = MemoryStore(verbose=False)
    scorer = FakeScorer({"AAPL": {"sentiment": 0.85, "confidence": 0.9, "materiality": "high", "reasoning": "beat"}})

    assert bots.tick(Settings(), broker, store, scorer) == "ok"

    kinds = [(o[0], o[1]) for o in broker.orders]
    assert ("bracket", "QQQ") in kinds          # intraday breakout
    assert ("market", "SPY") in kinds           # weekly rotation into the winner
    assert ("bracket", "AAPL") in kinds         # news buy
    assert store.state["intraday"]["traded"] == ["QQQ"]
    assert store.state["weekly"]["pick"] == "SPY"
    assert "AAPL" in store.state["news"]["holdings"]
    assert store.tables["news_scores"][0]["acted"] is True
    assert len(store.tables["equity_snapshots"]) == 1
    assert {p["bot"] for p in store.tables["position_snapshots"]} == {"intraday", "weekly", "news"}
    assert store.tables["bot_runs"][0]["status"] == "ok"

    # Second tick the same week: no repeat trades
    broker.orders.clear()
    assert bots.tick(Settings(), broker, store, scorer) == "ok"
    assert broker.orders == []


def test_market_closed_only_snapshots(at_time):
    at_time(18, 0)
    broker = FakeBroker(is_open=False)
    store = MemoryStore(verbose=False)
    assert bots.tick(Settings(), broker, store) == "ok"
    assert broker.orders == []
    assert "market closed" in store.tables["bot_runs"][0]["message"]


def test_halted_account_does_not_buy(at_time):
    now = at_time(10, 30)
    broker = FakeBroker(equity=97_000, last_equity=100_000, bars={"QQQ": minute_bars(now.date(), [101.6])},
                        closes=trending_closes())
    store = MemoryStore(verbose=False)
    bots.tick(Settings(), broker, store)
    assert broker.orders == []
    assert all(o["status"] == "rejected_by_risk" for o in store.tables["orders"])


def test_end_of_day_flattens_intraday(at_time):
    at_time(15, 50)
    broker = FakeBroker(closes=trending_closes())
    broker._fill("QQQ", 10)
    store = MemoryStore(verbose=False)
    store.set_state("weekly", {"week": "2026-W42"})
    bots.tick(Settings(), broker, store, only=["intraday"])
    assert ("close", "QQQ") in broker.orders
