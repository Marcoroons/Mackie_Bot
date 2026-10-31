from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from daytrade_fakes import FakeClaude, fake_alpaca_bars, fake_bars, text, tool

from mackie.daytrade import coach as coach_mod
from mackie.daytrade import engine
from mackie.daytrade.book import StrategyBook
from mackie.daytrade.spec import ENTRIES, DayStrategy
from mackie.store import MemoryStore

DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"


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
        r = engine.evaluate({"name": entry, "entry": entry, "markets": ["QQQ", "SPY"], "earliest_entry": "09:35"},
                            days, include_exam=True)
        assert "error" not in r and r["exam_starts"] > r["period"][0]
        assert set(r["by_market"]) == {"QQQ", "SPY"}
    assert "exam" not in engine.evaluate({"name": "x", "entry": "vwap_trend", "markets": ["QQQ"]}, days)


def test_filters_and_validation():
    with pytest.raises(ValueError):
        DayStrategy(name="x", entry="gap_fade", markets=["BTCUSD"])
    s = DayStrategy(name="x", entry="rsi_reversion", params={"level": 99}, start="2010-01-01")
    assert s.settings()["level"] == 40 and str(s.start) == "2016-01-01"
    day = one_day("2024-03-01", [100] * 78, prev_close=100.0)
    assert engine._day_allowed(day, DayStrategy(name="x", entry="gap_fade", min_gap_pct=0.5)) == (False, False)


def test_book_versions_and_carrots():
    book = StrategyBook(MemoryStore(verbose=False))
    assert len(book.strategies()) == 3  # starters
    row = book.get(1)
    spec = DayStrategy.model_validate(row["spec"]).model_copy(update={"name": "Renamed"})
    book.update(1, spec, note="rename")
    assert book.get(1)["name"] == "Renamed" and len(book.get(1)["versions"]) == 2
    assert book.practice_carrot(1, 30) == 30 and book.practice_carrot(1, 20) == 0 and book.practice_carrot(1, 45) == 15
    assert book.prize_total() == 45
    book.decline("buy every full moon", "no edge")
    assert len(book.strategies()) == 3 and len(book.strategies(include_declined=True)) == 4


def test_coach_accepts_tests_and_takes_exam_once():
    book = StrategyBook(MemoryStore(verbose=False))
    book.strategies()
    days = {s: engine.prepare(fake_bars(s, days=150)) for s in ("QQQ", "SPY")}
    spec = {"name": "VWAP cross", "entry": "vwap_trend", "markets": ["QQQ", "SPY"], "start": "2023-01-01"}
    fake = FakeClaude([
        [text("Testing."), tool("run_backtest", {"strategy": spec})],
        [tool("save_strategy", {"strategy": spec, "strategy_id": None, "reasoning": "buyers in control", "note": "new"})],
        [tool("take_exam", {"strategy_id": 4}), tool("take_exam", {"strategy_id": 4}, 2)],
        [tool("run_backtest", {"strategy": {**spec, "markets": ["BTC"]}}, 3)],
        [text("Done.")]])
    c = coach_mod.Coach("key", "claude-opus-5-5", book, lambda m, s, e: days)
    c.client = fake
    assert c.talk("coach", "try a VWAP idea") == "Done."
    assert book.get(4)["author"] == "claude" and book.get(4)["reasoning"] == "buyers in control"
    exam_prizes = [p for p in book.prizes() if p["reason"].startswith("exam")]
    assert len(exam_prizes) == 1  # the second exam on the same version is not graded again
    sent = fake.requests[-1]["messages"]
    assert sent[-2]["content"][0]["is_error"] is True  # (the list also holds the final reply) a bad market goes back to Claude as an error
    # The conversation is saved exactly as sent, and the next message continues it
    assert book.chat("coach")[0]["content"][1]["text"] == "try a VWAP idea"
    first = fake.requests[0]
    assert first["model"] == "claude-opus-5-5" and first["output_config"] == {"effort": "high"}
    assert ("user", "try a VWAP idea") in coach_mod.transcript(book.chat("coach"))


@pytest.fixture
def app_env(monkeypatch):
    from mackie import history

    monkeypatch.setenv("MACKIE_TEST_STORE", "memory")
    monkeypatch.setenv("ALPACA_API_KEY", "x")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "y")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "z")
    monkeypatch.setattr(history, "alpaca_bars", fake_alpaca_bars)
    monkeypatch.syspath_prepend(str(DASHBOARD))
    yield
    import streamlit as st

    st.cache_resource.clear()


def test_dashboard_day_trading_pages(app_env):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(DASHBOARD / "Overview.py"), default_timeout=120).run()
    for page in ("views/daytrade_overview.py", "views/daytrade_coach.py"):
        at.switch_page(page).run()
        assert not at.exception, at.exception
    at.switch_page("views/daytrade_overview.py").run()
    assert "Average sharpe ratio" in [m.label for m in at.metric]
    assert len(at.dataframe) >= 1


def test_strategy_page_edit_and_chat(app_env, monkeypatch):
    from streamlit.testing.v1 import AppTest

    fake = FakeClaude([[text("It loses on chop days; I'd add a trend filter.")]])
    monkeypatch.setattr(coach_mod.anthropic, "Anthropic", lambda **kw: fake)

    def app():
        import studio
        from views.daytrade_strategy import render

        studio.book().strategies()
        render(1)

    at = AppTest.from_function(app, default_timeout=120).run()
    assert not at.exception, at.exception
    assert at.title[0].value == "Opening range breakout"
    at.text_input(key="s1v1-name").set_value("ORB v2")
    at.button(key="s1v1-save").click().run()
    assert at.title[0].value == "ORB v2"
    at.button(key="strategy:1-Explain these results").click().run()
    assert not at.exception, at.exception
    assert any("chop days" in m.markdown[0].value for m in at.chat_message if m.markdown)
    assert "ORB v2" in fake.requests[0]["messages"][0]["content"][0]["text"]  # Claude sees the current version
