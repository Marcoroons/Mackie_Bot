"""The Terminal page's API (mackie/web/terminal.py), with a fake data source in place of Yahoo and FRED."""
import io
from datetime import datetime, timedelta, timezone

import pytest
from fakes import FakeBroker
from fastapi.testclient import TestClient

from mackie.config import Settings
from mackie.store import MemoryStore
from mackie.web import cache, terminal
from mackie.web.api import create_app


class FakeSource:
    def __init__(self):
        self.calls = []
        self.down = set()

    def _hit(self, what):
        self.calls.append(what)
        if what in self.down:
            raise ConnectionError("Yahoo is down")

    def closes(self, symbols):
        self._hit("closes")
        return {s: [("2026-12-15", 100.0), ("2026-12-16", 102.0)] for s in symbols if s != "^STI"}

    def history(self, symbol, period, interval):
        self._hit("history")
        if symbol == "NOPE":
            return []
        t0 = datetime(2026, 1, 2, tzinfo=timezone.utc)
        return [(t0 + timedelta(days=i), 100 + i, 101 + i, 99 + i, 100.5 + i, 1000 * i) for i in range(260)] + \
               [(t0 + timedelta(days=300), float("nan"), 1, 1, 1, 1)]

    def info(self, symbol):
        self._hit("info")
        return {"longName": "DBS Group", "currency": "SGD", "fullExchangeName": "SES", "quoteType": "EQUITY",
                "regularMarketPrice": 40.0, "regularMarketPreviousClose": 39.0, "marketCap": 1.15e11,
                "trailingPE": 11.2, "profitMargins": 0.41, "beta": float("nan"), "targetMeanPrice": 42.5,
                "recommendationKey": "buy", "numberOfAnalystOpinions": 12}

    def income(self, symbol):
        self._hit("income")
        return {"Total Revenue": {"2025": 2.2e10, "2024": 2.0e10}, "Net Income": {"2025": 1.1e10, "2024": float("nan")},
                "Diluted EPS": {"2025": 3.9, "2024": 3.6}}

    def news(self, symbol):
        self._hit("news")
        return [{"content": {"title": "DBS raises dividend", "pubDate": "2026-12-16T01:00:00Z",
                             "provider": {"displayName": "Reuters"}, "canonicalUrl": {"url": "https://example.com/a"}}},
                {"title": "Old shape headline", "providerPublishTime": 1765000000, "publisher": "AP", "link": "https://example.com/b"}]

    def search(self, query):
        self._hit("search")
        return [{"symbol": "D05.SI", "longname": "DBS Group Holdings", "exchDisp": "Singapore", "typeDisp": "Equity"},
                {"longname": "no symbol, dropped"}]

    def fred(self, series):
        self._hit("fred:" + series)
        if series == "UNRATE":
            raise ConnectionError("FRED is down")
        if series == "CPIAUCSL":
            return [(f"{2025 + (i // 12)}-{i % 12 + 1:02d}-01", 300 + i) for i in range(24)]
        return [("2025-12-16", 4.0), ("2026-12-15", 3.5), ("2026-12-16", 3.6)]


@pytest.fixture
def term(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "secret")
    monkeypatch.setenv("RUN_WORKER", "false")
    cache.clear()
    store, src, broker = MemoryStore(verbose=False), FakeSource(), FakeBroker()
    settings = Settings(alpaca_key="k", alpaca_secret="s", anthropic_key=None, supabase_url=None, supabase_key=None)
    client = TestClient(create_app(settings, store, broker, terminal_source=src))
    client.headers["Authorization"] = "Bearer " + client.post("/api/login", json={"password": "secret"}).json()["token"]
    return client, store, src, broker


def test_terminal_needs_login(term):
    client = term[0]
    del client.headers["Authorization"]
    assert client.get("/api/terminal/markets").status_code == 401


def test_world_markets_strip(term):
    client, _, src, _ = term
    tiles = client.get("/api/terminal/markets").json()["tiles"]
    assert len(tiles) == len(terminal.MARKETS)
    spx = next(t for t in tiles if t["symbol"] == "^GSPC")
    assert spx["last"] == 102.0 and spx["change"] == pytest.approx(0.02)
    sti = next(t for t in tiles if t["symbol"] == "^STI")
    assert sti["last"] is None and sti["change"] is None  # a market with no data shows blank, not an error
    client.get("/api/terminal/markets")
    assert src.calls.count("closes") == 1  # kept for a couple of minutes


def test_chart_candles_and_ranges(term):
    client = term[0]
    d = client.get("/api/terminal/chart/d05.si?range=1Y").json()
    assert d["symbol"] == "D05.SI" and not d["intraday"] and len(d["bars"]) == 260  # the NaN bar is dropped
    assert d["bars"][0] == {"t": int(datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp()), "o": 100, "h": 101, "l": 99, "c": 100.5, "v": 0}
    assert client.get("/api/terminal/chart/SPY?range=1D").json()["intraday"]
    assert client.get("/api/terminal/chart/SPY?range=2W").status_code == 422
    assert client.get("/api/terminal/chart/DROP;TABLE").status_code == 422
    r = client.get("/api/terminal/chart/NOPE")
    assert r.status_code == 404 and "suffix" in r.json()["detail"]


def test_profile_numbers_skip_blanks(term):
    p = term[0].get("/api/terminal/profile/D05.SI").json()
    assert p["name"] == "DBS Group" and p["currency"] == "SGD" and p["change"] == pytest.approx(40 / 39 - 1)
    stats = {s["label"]: s["value"] for s in p["stats"]}
    assert stats["Market value"] == "115.00B" and stats["P/E (last 12 months)"] == "11.20" and stats["Profit margin"] == "41.0%"
    assert "Beta vs market" not in stats  # NaN is left out
    assert p["analysts"]["target"] == 42.5


def test_yearly_results(term):
    f = term[0].get("/api/terminal/financials/D05.SI").json()
    assert f["years"] == ["2025", "2024"]
    rows = {r["label"]: r["values"] for r in f["rows"]}
    assert rows["Revenue"] == ["22.00B", "20.00B"] and rows["Net income"] == ["11.00B", None] and rows["Earnings per share"] == ["3.90", "3.60"]
    assert "Gross profit" not in rows


def test_news_us_from_alpaca_else_yahoo(term):
    client, _, src, broker = term
    broker._news = [{"id": "1", "headline": "Apple beats", "summary": "", "source": "benzinga", "symbols": ["AAPL"],
                     "created_at": datetime.now(timezone.utc) - timedelta(hours=1), "url": "https://example.com/c"}]
    us = client.get("/api/terminal/news/AAPL").json()["items"]
    assert [n["headline"] for n in us] == ["Apple beats"] and "news" not in src.calls
    sg = client.get("/api/terminal/news/D05.SI").json()["items"]
    assert [n["headline"] for n in sg] == ["DBS raises dividend", "Old shape headline"]
    assert sg[0]["source"] == "Reuters" and sg[0]["url"] == "https://example.com/a" and sg[1]["source"] == "AP"


def test_macro_one_series_down_keeps_the_rest(term):
    items = {m["series"]: m for m in term[0].get("/api/terminal/macro").json()["items"]}
    assert items["UNRATE"]["error"] and items["DGS10"]["value"] == 3.6 and items["DGS10"]["year_ago"] == 4.0
    cpi = items["CPIAUCSL"]
    assert cpi["value"] == pytest.approx((323 / 311 - 1) * 100, abs=0.01)  # a year's change, not the index level
    assert items["PAYEMS"]["value"] == pytest.approx(0.1)  # month-on-month change


def test_search_and_watchlist(term):
    client, store, _, _ = term
    assert client.get("/api/terminal/search?q=dbs").json()["items"] == [
        {"symbol": "D05.SI", "name": "DBS Group Holdings", "exchange": "Singapore", "kind": "Equity"}]
    assert client.get("/api/terminal/search?q=").json()["items"] == []
    w = client.get("/api/terminal/watchlist").json()
    assert w["symbols"] == terminal.DEFAULT_WATCHLIST and w["quotes"][0]["change"] == pytest.approx(0.02)
    w = client.put("/api/terminal/watchlist", json=["d05.si", "AAPL", "D05.SI"]).json()
    assert w["symbols"] == ["D05.SI", "AAPL"] and store.get_state("terminal_watchlist") == ["D05.SI", "AAPL"]
    assert client.put("/api/terminal/watchlist", json=["bad ticker!"]).status_code == 422


def test_a_source_being_down_is_a_message_not_a_crash(term):
    client, _, src, _ = term
    src.down.add("info")
    r = client.get("/api/terminal/profile/AAPL")
    assert r.status_code == 502 and "Try again" in r.json()["detail"]
    src.down.discard("info")
    assert client.get("/api/terminal/profile/AAPL").status_code == 200  # errors are never kept


def test_fred_csv_parsing(monkeypatch):
    body = b"observation_date,DGS10\n2026-12-14,4.10\n2026-12-15,.\n2026-12-16,4.20\n"
    monkeypatch.setattr(terminal.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(body))
    assert terminal.YahooSource().fred("DGS10") == [("2026-12-14", 4.1), ("2026-12-16", 4.2)]


class LongHistory(FakeSource):
    def history(self, symbol, period, interval):
        import random

        rnd, p, t0, out = random.Random(7), 100.0, datetime(2010, 1, 4, tzinfo=timezone.utc), []
        for i in range(4000):
            p *= 1 + rnd.gauss(0.0004, 0.012)
            out.append((t0 + timedelta(days=i), p, p, p, p, 1))
        return out if symbol != "SHORTY" else out[:200]


def test_quick_backtest_against_buy_and_hold():
    store, src = MemoryStore(verbose=False), LongHistory()
    cache.clear()
    d = terminal.quick_backtest(store, src, "spy", "trend", {"days": 50}, years=5)
    assert d["symbol"] == "SPY" and d["params"] == {"days": 50} and d["to"] == "2020-12-16" and d["from"] >= "2015-12-16"
    assert d["rule_stats"]["sharpe"] is not None and d["hold_stats"]["growth"] > -1 and 0 < d["in_market"] < 1
    assert d["curve"][0]["rule"] == pytest.approx(1, abs=0.05) and len(d["curve"]) <= 700 and len(d["yearly"]) == 6
    assert "50-day average" in d["explain"] and "research" in d["warning"] and "SPY" in d["idea"]
    # costs only ever lower the result, and the signal is held from the next day
    free = terminal.quick_backtest(store, src, "SPY", "trend", {"days": 50}, years=5, cost=0)
    assert free["rule_stats"]["growth"] > d["rule_stats"]["growth"]
    # parameters are clipped to their range, and silly combinations are refused
    assert terminal.quick_backtest(store, src, "SPY", "trend", {"days": 9999})["params"]["days"] == 300
    with pytest.raises(ValueError):
        terminal.quick_backtest(store, src, "SPY", "cross", {"fast": 100, "slow": 50})
    with pytest.raises(ValueError):
        terminal.quick_backtest(store, src, "SPY", "astrology")
    with pytest.raises(LookupError):
        terminal.quick_backtest(store, src, "SHORTY", "trend")
    for rule in terminal.BT_RULES:
        assert terminal.quick_backtest(store, src, "SPY", rule, short=True)["trades"] > 0


def test_quick_backtest_route(term, monkeypatch):
    client, _, src, _ = term
    monkeypatch.setattr(src, "history", LongHistory().history)
    rules = client.get("/api/terminal/backtest").json()
    assert {r["rule"] for r in rules["rules"]} == set(terminal.BT_RULES) and rules["cost"] == 0.001
    d = client.post("/api/terminal/backtest/SPY", json={"rule": "breakout", "years": 3}).json()
    assert d["name"] == "Breakout" and d["years"] == 3
    assert client.post("/api/terminal/backtest/SPY", json={"rule": "nope"}).status_code == 422
