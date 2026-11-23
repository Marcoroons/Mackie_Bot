"""Pages stay cheap however much has been saved: research trials are read by id or from a small index kept in
memory, and Home's chart and money table cover their whole period although Supabase returns 1,000 rows a request.
Each result is compared with the plain "read everything" way it replaced."""
from datetime import timedelta

import pytest
from fakes import FakeSupabase

from mackie import executor, paper, trials
from mackie.agent import desk
from mackie.config import Settings
from mackie.store import MemoryStore, now
from mackie.web import views

RULES = ["validation", "money", "dsr", "robust", "costs", "holdout", None]


def settings():
    return Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None)


def trial(i, t):
    """Trial number i of a made-up history: both kinds, every outcome, some improved versions of earlier ones."""
    failed = RULES[i % len(RULES)]
    sharpe = ((i * 37) % 200) / 100 - 0.4
    status = {None: "promoted", "holdout": "failed_holdout"}.get(failed, "tested")
    took_locked_test = status != "tested" or i % 50 == 7  # (a few were re-tested back to "tested" after taking it)
    locked = {"sharpe": sharpe - 0.1, "spy_sharpe": 0.6, "growth_at_spy_risk": 0.07, "spy_growth": 0.06}
    borrowed = {"locked": {"name": f"idea {i - 40}", "passed": i % 2 == 0}} if i % 18 == 0 and i > 40 else {}
    return {"id": i, "ts": (t - timedelta(minutes=5 * (20_000 - i))).isoformat(), "name": f"idea {i}",
            "hypothesis": "h" * 300, "status": status, "failed_at": failed,
            "parent_id": i - 40 if i % 9 == 0 and i > 40 else None, "origin": "improved" if i % 9 == 0 else "claude",
            "dsr": (i % 10) / 10, "recipe": {"engine": "day", "rules": ["r"] * 30} if i % 4 == 0 else {"rules": ["r"] * 30},
            "train": {"sharpe": sharpe + 0.2}, "validation": {"sharpe": sharpe, "spy_sharpe": 0.5, "trades": i % 90},
            "holdout": locked if took_locked_test and not borrowed else None, "monte_carlo": {"low": -0.1, "high": 0.2},
            "downturns": {"worst": -0.2}, "checks": {"money": {"passed": True, "edge": 0.05, "need": 0.04}, **borrowed},
            "capacity": {"dollars": 1e6}}


def two_stores(n):
    """The same n trials in a Supabase store (1,000 rows a request, requests counted) and a memory store."""
    t = now()
    rows = [trial(i, t) for i in range(1, n + 1)]
    memory = MemoryStore(verbose=False)
    memory.tables["research_trials"] = [dict(r) for r in rows]
    return FakeSupabase.store(research_trials=rows), memory


def read_everything(store):
    return store.rows("research_trials", order="id", desc=True)


def trial_requests(store):
    return [n for table, n in store.db.requests if table == "research_trials"]


def test_research_pages_give_the_same_answers_without_reading_the_whole_table(monkeypatch):
    supabase, memory = two_stores(2300)
    pages = {"list": lambda st: views.research_list(st, kind="swing", status="near", sort="edge", offset=10, limit=20),
             "search": lambda st: views.research_list(st, q="idea 22", sort="newest"),
             "checks": views.rule_checks, "claude page": lambda st: views._factory(st, settings()),
             "pipeline": paper.pipeline, "chat": desk.research_status}
    got = {name: page(supabase) for name, page in pages.items()}
    monkeypatch.setattr(trials, "index", read_everything)  # the old way: every column of every trial, every time
    assert got == {name: page(memory) for name, page in pages.items()}
    assert got["list"]["counts"]["all"] == 2300 and len(got["list"]["items"]) == 20 and got["chat"]["latest"]
    monkeypatch.undo()

    # The first page view read the small columns once (three requests for 2,300 trials). After that a page costs one
    # request that asks "anything newer?" plus the rows it shows.
    supabase.db.requests.clear()
    views.research_list(supabase, limit=50)
    views._factory(supabase, settings())
    desk.research_status(supabase)
    assert trial_requests(supabase) == [0, 50, 0, 0, 0]  # (the chat asks twice: its own rows and the pipeline's)

    # A new trial shows up on the next page view; an edit to an old one within FULL_EVERY seconds
    t = now()
    supabase.db.tables["research_trials"].append(trial(2301, t))
    supabase.db.tables["research_trials"][0]["status"] = "promoted"
    supabase.db.requests.clear()
    assert views.research_list(supabase)["counts"]["all"] == 2301 and trial_requests(supabase)[0] == 1
    before = views.research_list(supabase, status="promoted")["counts"]["promoted"]
    monkeypatch.setattr(trials, "FULL_EVERY", -1)
    assert views.research_list(supabase, status="promoted")["counts"]["promoted"] == before + 1


def test_any_trial_opens_by_its_id_however_many_came_after_it(monkeypatch):
    supabase, memory = two_stores(10_600)  # more than the 10,000 newest the page used to look through
    for trial_id in (1, 50, 90, 10_600):  # 90 is an improved version of 50; 10,600 is the newest
        got = views.research_detail(supabase, trial_id)
        assert got["id"] == trial_id and got["hypothesis"] and got["scores"]["validation"]
        with monkeypatch.context() as m:
            m.setattr(trials, "index", read_everything)
            assert got == views.research_detail(memory, trial_id)
    assert [c["id"] for c in views.research_detail(supabase, 50)["children"]] == [90]
    assert views.research_detail(supabase, 90)["parent"]["id"] == 50
    assert views.research_detail(supabase, 999_999) is None
    supabase.db.requests.clear()
    views.research_detail(supabase, 6)
    assert trial_requests(supabase) == [1, 0]  # the trial itself, and "anything newer?" for the ranks
    views.research_detail(supabase, 50)
    assert trial_requests(supabase)[2:] == [1, 0, 1]  # one more request, for its improved version (and a parent)


def test_strategies_page_reads_only_the_trials_its_strategies_came_from():
    supabase, _ = two_stores(1500)
    one = supabase.db.tables["research_trials"][6]  # trial 7: promoted
    supabase.db.tables["bot_state"] = [{"bot": "paper_desk", "state": {"strategies": [
        {"id": 1, "trial_id": one["id"], "name": one["name"], "kind": "swing", "status": "paper", "started": "2026-10-01",
         "recipe": {}, "stats": {}}]}}]
    trials.index(supabase)
    supabase.db.requests.clear()
    [card] = views.paper_cards(supabase, settings())
    assert card["trial_id"] == 7 and card["research"]["sharpe"] == one["validation"]["sharpe"]
    assert sum(trial_requests(supabase)) == 1


def snapshots(days, every_minutes, t):
    n = days * 24 * 60 // every_minutes
    return [{"id": i + 1, "ts": (t - timedelta(minutes=every_minutes * (n - 1 - i))).isoformat(),
             "equity": 100_000.0 + 3 * i, "last_equity": 100_000.0 + 3 * i - 50, "spy_price": 500 + i / 100, "cash": 5.0}
            for i in range(n)]


def test_home_chart_covers_the_whole_period_not_the_newest_thousand_values():
    t = now()
    rows = snapshots(40, 10, t)  # 5,760 saved values over 40 days
    store = FakeSupabase.store(equity_snapshots=rows)
    month = views.home(store, settings(), "1M")
    first = [r for r in rows if r["ts"] > (t - timedelta(days=30)).isoformat()][0]  # home asks a moment after t
    assert month["since"] == first["ts"] and month["start"] == first["equity"] and month["value"] == rows[-1]["equity"]
    assert month["curve"][0][0] == first["ts"] and month["curve"][-1][0] == rows[-1]["ts"]
    assert 200 <= len(month["curve"]) <= views.CHART_POINTS
    gaps = [(views._t(b[0]) - views._t(a[0])).total_seconds() for a, b in zip(month["curve"], month["curve"][1:])]
    assert max(gaps) < 2 * 30 * 86400 / len(gaps)  # evenly spread over the month
    assert month["change"] == pytest.approx(rows[-1]["equity"] / first["equity"] - 1)
    assert month["spy_change"] == pytest.approx(rows[-1]["spy_price"] / first["spy_price"] - 1)
    assert views.home(store, settings(), "All")["since"] == rows[0]["ts"]
    assert views.home(store, settings(), "1W")["start"] > month["start"]
    store.db.requests.clear()
    views.home(store, settings(), "1Y")
    assert max(n for table, n in store.db.requests if table == "equity_snapshots") <= views.CHART_POINTS
    # A short history is shown value for value, and an empty one says so
    few = FakeSupabase.store(equity_snapshots=rows[:30])
    assert [p[1] for p in views.home(few, settings(), "All")["curve"]] == [r["equity"] for r in rows[:30]]
    assert views.home(FakeSupabase.store(), settings(), "1M")["empty"] is True


def test_where_the_money_came_from_is_measured_from_the_real_start_of_the_month():
    t = now()
    rows = snapshots(70, 10, t)  # 10,080 saved values: Supabase hands back only the newest 1,000 of them at once
    supabase, memory = FakeSupabase.store(equity_snapshots=rows), MemoryStore(verbose=False)
    memory.tables["equity_snapshots"] = [dict(r) for r in rows]
    right = executor.money_split(memory, t)  # the memory store has no cap, so this is the true answer
    assert executor.money_split(views._KeySnapshots(supabase, t), t) == right
    assert right["since"] == rows[0]["ts"] and right["periods"]["start"]["account_dollars"] == 3 * (len(rows) - 1)
    assert executor.money_split(supabase, t)["since"] != right["since"]  # read directly, it starts a week ago
    supabase.db.requests.clear()
    home = views.home(supabase, settings(), "1M")
    assert home["money"]["periods"]["month"] == right["periods"]["month"] and home["money"]["since"] == rows[0]["ts"]
    assert sum(n for table, n in supabase.db.requests if table == "equity_snapshots") <= views.CHART_POINTS + 6
    # Its other reads go to the real store untouched
    keyed = views._KeySnapshots(memory, t)
    assert keyed.recent("equity_snapshots", since=t - timedelta(hours=1)) == memory.recent("equity_snapshots", since=t - timedelta(hours=1))
    assert keyed.get_state("anything") == {} and len(keyed.recent("equity_snapshots", limit=20000)) <= 4


def test_the_index_still_works_if_supabase_refuses_the_columns_it_asks_for():
    """A column the database doesn't have yet (sql/schema.sql not rerun) must slow the pages down, not break them."""
    supabase, memory = two_stores(30)
    plain = type(supabase).rows

    def fussy(self, table, columns="*", **more):
        if columns != "*":
            raise RuntimeError("column research_trials.checks does not exist")
        return plain(self, table, columns=columns, **more)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(type(supabase), "rows", fussy)
        got = trials.index(supabase)
    assert got == trials.index(memory) and [t["id"] for t in got[:2]] == [30, 29]
    assert got[2]["recipe"] == {"engine": "day"} and got[0]["recipe"] == {} and "hypothesis" not in got[0]
    assert got[-18]["checks"] == {} and got[-18]["holdout"] is None


def test_the_index_carries_what_the_locked_test_rules_read():
    supabase, _ = two_stores(100)
    by_id = {t["id"]: t for t in trials.index(supabase)}
    whole = trials.full(supabase, by_id)
    assert set(whole) == set(by_id) and trials.full(supabase, [None, "x", 5, "7", 10_000]).keys() == {5, 7}
    for i, t in by_id.items():
        assert t["holdout"] == whole[i]["holdout"] and t["validation"] == whole[i]["validation"]
        assert t["checks"].get("locked") == whole[i]["checks"].get("locked") and set(t["checks"]) <= {"locked"}
        assert t["recipe"].get("engine") == whole[i]["recipe"].get("engine") and "rules" not in t["recipe"]
    assert by_id[54]["checks"]["locked"]["name"] == "idea 14" and by_id[7]["holdout"] and by_id[7]["status"] == "tested"
