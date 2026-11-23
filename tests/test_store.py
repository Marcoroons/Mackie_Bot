"""Reading from the store: only some columns or rows, every row of a long table, and a long history thinned."""
from datetime import datetime, timedelta, timezone

from fakes import FakeSupabase

from mackie.store import MemoryStore, _spread

T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)


def snapshots(n):
    return [{"id": i + 1, "ts": (T0 + timedelta(minutes=i)).isoformat(), "equity": 100_000 + i, "cash": 1.0}
            for i in range(n)]


def both(n):
    """The same rows in a Supabase store (1,000 rows a request) and a memory store."""
    memory = MemoryStore(verbose=False)
    for r in snapshots(n):
        memory.insert("equity_snapshots", {k: v for k, v in r.items() if k != "id"})
    return FakeSupabase.store(equity_snapshots=snapshots(n)), memory


def test_spread_keeps_both_ends_and_never_asks_for_more_than_there_is():
    assert _spread(5, 9, 200) == [5, 6, 7, 8, 9]
    ids = _spread(1, 100_000, 200)
    assert ids[0] == 1 and ids[-1] == 100_000 and len(ids) == 200 and ids == sorted(ids)
    assert len(_spread(1, 10**6, 10**5)) == 500  # capped: the ids travel in the request's address


def test_rows_reads_past_supabases_cap_and_only_what_was_asked_for():
    supabase, memory = both(2500)
    since = T0 + timedelta(minutes=2000)
    for store in (supabase, memory):
        assert len(store.rows("equity_snapshots")) == 2500
        some = store.rows("equity_snapshots", columns="ts,equity", since=since)
        assert len(some) == 500 and set(some[0]) == {"ts", "equity"} and some[0]["equity"] == 102_000
        assert [r["equity"] for r in store.rows("equity_snapshots", where={"id": [7, 9]})] == [100_006, 100_008]
        assert store.rows("equity_snapshots", where={"id": 3}, columns="id") == [{"id": 3}]
    assert [n for _, n in supabase.db.requests[:3]] == [1000, 1000, 500]  # three pages for the whole table
    assert len(supabase.recent("equity_snapshots", limit=20_000)) == 1000  # one request: Supabase's cap applies
    assert set(supabase.recent("equity_snapshots", limit=1, columns="ts,equity")[0]) == {"ts", "equity"}


def test_sample_thins_a_long_history_in_three_small_requests():
    supabase, memory = both(2500)
    for store in (supabase, memory):
        rows = store.sample("equity_snapshots", n=50, columns="ts,equity")
        assert len(rows) == 50 and rows[0]["equity"] == 100_000 and rows[-1]["equity"] == 102_499  # both ends
        assert rows == sorted(rows, key=lambda r: r["ts"]) and set(rows[0]) == {"ts", "equity"}
        late = store.sample("equity_snapshots", since=T0 + timedelta(minutes=2400), n=50)
        assert len(late) == 50 and late[0]["equity"] == 102_400 and late[-1]["equity"] == 102_499
        assert len(store.sample("equity_snapshots", since=T0 + timedelta(minutes=2490), n=50)) == 10  # all there is
        assert store.sample("equity_snapshots", since=T0 + timedelta(days=30)) == []
        assert store.sample("nothing_here") == []
    supabase.db.requests.clear()
    supabase.sample("equity_snapshots", n=200)
    assert [n for _, n in supabase.db.requests] == [1, 1, 200]


def test_small_reads_ask_for_small_answers():
    supabase, memory = both(2500)
    for store in (supabase, memory):
        assert [r["id"] for r in store.rows("equity_snapshots", after=2497, columns="id")] == [2498, 2499, 2500]
        assert store.rows("equity_snapshots", after=2500) == []
        [oldest] = store.rows("equity_snapshots", order="ts", limit=1)
        assert oldest["equity"] == 100_000
        [before] = store.recent("equity_snapshots", before=T0 + timedelta(minutes=100), limit=1)
        assert before["equity"] == 100_099  # the newest one saved before that minute, not the one saved at it
        assert store.recent("equity_snapshots", before=T0, limit=1) == []
        assert len(store.rows("equity_snapshots", limit=1200)) == 1200
    supabase.db.requests.clear()
    supabase.rows("equity_snapshots", order="ts", limit=1)
    supabase.rows("equity_snapshots", limit=1200)
    assert [n for _, n in supabase.db.requests] == [1, 1000, 200]  # never a full page for a single row


def test_one_value_can_be_picked_out_of_a_json_column():
    rows = [{"id": 1, "recipe": {"engine": "day", "rules": [1, 2]}, "validation": {"sharpe": 1.5}},
            {"id": 2, "recipe": {"rules": []}, "validation": None}]
    memory = MemoryStore(verbose=False)
    memory.tables["trials"] = rows
    for store in (FakeSupabase.store(trials=rows), memory):
        assert store.rows("trials", columns="id,recipe->>engine,validation->sharpe") == [
            {"id": 1, "engine": "day", "sharpe": 1.5}, {"id": 2, "engine": None, "sharpe": None}]
