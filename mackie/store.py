"""Supabase storage: every run, order, journal entry and equity snapshot is saved here for the web app.

Without SUPABASE_URL / SUPABASE_SERVICE_KEY it falls back to printing, so the worker can be tried locally.
"""
import json
import math
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc)


def _safe(v):
    """A value Supabase can store: dates as text, and NaN or infinity as blank. One "not a number" anywhere in a
    row (a correlation over days with no trades, say) makes Supabase refuse the whole save."""
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, float):
        return float(v) if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: _safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_safe(x) for x in v]
    return v


def _clean(row):
    return {k: _safe(v) for k, v in row.items()}


def _as_time(v):
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


PAGE = 1000  # Supabase returns at most this many rows per request, whatever limit is asked for
SAMPLE_MAX = 500  # most rows one sample() asks for (their ids travel in the request's address)


def _spread(lo, hi, n):
    """About `n` whole numbers spread evenly from lo to hi, both ends included."""
    n = max(2, min(int(n), SAMPLE_MAX))
    if hi - lo < n:
        return list(range(lo, hi + 1))
    return sorted({lo + round(i * (hi - lo) / (n - 1)) for i in range(n)})


def _pick(row, columns):
    """The asked columns of a row ("*" or a comma-separated list), as Supabase would return them. A column can be
    one value inside a JSON column: "recipe->>engine" comes back as "engine"."""
    if columns == "*":
        return row
    out = {}
    for column in columns.split(","):
        name, *path = column.strip().replace("->>", "->").split("->")
        value = row.get(name)
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        out[path[-1] if path else name] = value
    return out


class SupabaseStore:
    def __init__(self, url, key):
        from supabase import create_client

        self.db = create_client(url, key)
        self.missing = set()  # "table.column" that Supabase doesn't have yet (sql/schema.sql not rerun)

    def _tolerant(self, table, row, write):
        """Runs write(row), dropping any column Supabase says it doesn't have, so a schema that's behind the code
        loses those values instead of the whole save. The missing columns are kept in bot_state "schema"."""
        import re

        row = _clean(row)
        for _ in range(len(row) + 1):
            try:
                return write(row)
            except Exception as e:
                found = re.search(r"Could not find the '([^']+)' column", str(e))
                if not found or found.group(1) not in row:
                    raise
                column = found.group(1)
                row = {k: v for k, v in row.items() if k != column}
                print(f"supabase: {table} has no column {column}; rerun sql/schema.sql. Saving without it.")
                if f"{table}.{column}" not in self.missing:
                    self.missing.add(f"{table}.{column}")
                    try:
                        self.set_state("schema", {"missing": sorted(self.missing), "ts": now().isoformat()})
                    except Exception:
                        pass
        raise RuntimeError(f"could not save to {table}")

    def recheck_missing(self):
        """Asks Supabase for each column the record says is missing, and forgets the ones it now has, so the
        watchdog's reminder stops once sql/schema.sql has been rerun (it used to stay until the worker applied the
        schema itself). Returns what is still missing."""
        state = self.get_state("schema") or {}
        missing = set(state.get("missing") or []) | self.missing
        still = set()
        for name in missing:
            table, _, column = name.partition(".")
            try:
                self.db.table(table).select(column).limit(1).execute()
            except Exception:
                still.add(name)
        self.missing = still
        if sorted(still) != sorted(state.get("missing") or []):
            self.set_state("schema", {"missing": sorted(still), "ts": now().isoformat()})
        return sorted(still)

    def insert(self, table, row):
        result = self._tolerant(table, row, lambda r: self.db.table(table).insert(r).execute())
        return result.data[0] if result.data else None

    def upsert(self, table, row, on_conflict):
        self.db.table(table).upsert(_clean(row), on_conflict=on_conflict).execute()

    def update(self, table, match, values):
        def write(r):
            query = self.db.table(table).update(r)
            for k, v in match.items():
                query = query.eq(k, v)
            return query.execute()

        self._tolerant(table, values, write)

    def get_state(self, bot):
        rows = self.db.table("bot_state").select("state").eq("bot", bot).execute().data
        return rows[0]["state"] if rows else {}

    def set_state(self, bot, state):
        self.upsert("bot_state", {"bot": bot, "state": state, "updated_at": now()}, on_conflict="bot")

    def rows(self, table, order="id", desc=False, limit=100_000, columns="*", where=None, since=None, ts_col="ts",
             after=None):
        """Every row, read 1,000 at a time (Supabase's cap per request). `columns` asks for only some columns;
        `where` ({column: value, or a list of values}), `since` (rows at or after that time) and `after` (rows with
        an id above this one: what was saved since an earlier read) for only some rows."""
        out = []
        while len(out) < limit:
            lo, size = len(out), min(PAGE, limit - len(out))
            q = self.db.table(table).select(columns)
            for k, v in (where or {}).items():
                q = q.in_(k, list(v)) if isinstance(v, (list, tuple, set)) else q.eq(k, v)
            if since is not None:
                q = q.gte(ts_col, since.isoformat())
            if after is not None:
                q = q.gt("id", after)
            batch = q.order(order, desc=desc).range(lo, lo + size - 1).execute().data
            out += batch
            if len(batch) < size:
                break
        return out[:limit]

    def recent(self, table, ts_col="ts", since=None, limit=500, columns="*", before=None):
        """Newest rows first, optionally only those at or after `since` or earlier than `before`. One request, so
        never more than 1,000 rows come back however high `limit` is: use rows() or sample() for a long history."""
        q = self.db.table(table).select(columns)
        if since is not None:
            q = q.gte(ts_col, since.isoformat())
        if before is not None:
            q = q.lt(ts_col, before.isoformat())
        return q.order(ts_col, desc=True).limit(limit).execute().data

    def sample(self, table, ts_col="ts", since=None, n=200, columns="*"):
        """About `n` rows spread evenly from the first row at or after `since` to the newest, oldest first: a long
        history thinned as it is read, in three small requests however big the table is. Rows are picked by id,
        which counts up as rows are saved, so this suits tables that are only ever added to."""
        first = self.db.table(table).select("id")
        if since is not None:
            first = first.gte(ts_col, since.isoformat())
        first = first.order(ts_col).limit(1).execute().data
        last = self.db.table(table).select("id").order(ts_col, desc=True).limit(1).execute().data
        if not first or not last or last[0]["id"] < first[0]["id"]:
            return []
        ids = _spread(first[0]["id"], last[0]["id"], n)
        return self.db.table(table).select(columns).in_("id", ids).order("id").execute().data

    def peak_equity(self):
        rows = self.db.table("equity_snapshots").select("equity").order("equity", desc=True).limit(1).execute().data
        return float(rows[0]["equity"]) if rows else None


class MemoryStore:
    """Stand-in used when Supabase isn't configured (and in tests)."""

    def __init__(self, verbose=True):
        self.tables, self.state, self.verbose = {}, {}, verbose

    def insert(self, table, row):
        row = dict(row, id=len(self.tables.get(table, [])) + 1)
        self.tables.setdefault(table, []).append(row)
        if self.verbose:
            print(f"[{table}] {json.dumps(_clean(row), default=str)}")
        return row

    def upsert(self, table, row, on_conflict):
        keys = [k.strip() for k in on_conflict.split(",")]
        for existing in self.tables.get(table, []):
            if all(existing.get(k) == row.get(k) for k in keys):
                existing.update(row)
                return
        self.insert(table, row)

    def update(self, table, match, values):
        for row in self.tables.get(table, []):
            if all(row.get(k) == v for k, v in match.items()):
                row.update(values)

    def get_state(self, bot):
        return json.loads(json.dumps(self.state.get(bot, {})))

    def set_state(self, bot, state):
        self.state[bot] = json.loads(json.dumps(_safe(state), default=str))

    def rows(self, table, order="id", desc=False, limit=100_000, columns="*", where=None, since=None, ts_col="ts",
             after=None):
        def keep(r):
            for k, v in (where or {}).items():
                if not (r.get(k) in v if isinstance(v, (list, tuple, set)) else r.get(k) == v):
                    return False
            if after is not None and not (r.get("id") or 0) > after:
                return False
            return since is None or _as_time(r.get(ts_col)) >= since

        rows = sorted((r for r in self.tables.get(table, []) if keep(r)), key=lambda r: r.get(order) or 0, reverse=desc)
        return [_pick(r, columns) for r in rows[:limit]]

    def recent(self, table, ts_col="ts", since=None, limit=500, columns="*", before=None):
        rows = [r for r in self.tables.get(table, []) if (since is None or _as_time(r.get(ts_col)) >= since)
                and (before is None or _as_time(r.get(ts_col)) < before)]
        return [_pick(r, columns) for r in sorted(rows, key=lambda r: _as_time(r.get(ts_col)), reverse=True)[:limit]]

    def sample(self, table, ts_col="ts", since=None, n=200, columns="*"):
        everything = self.tables.get(table, [])
        rows = [r for r in everything if since is None or _as_time(r.get(ts_col)) >= since]
        if not rows:
            return []
        first = min(rows, key=lambda r: _as_time(r.get(ts_col)))["id"]
        last = max(everything, key=lambda r: _as_time(r.get(ts_col)))["id"]
        ids = set(_spread(first, last, n)) if last >= first else set()
        return [_pick(r, columns) for r in sorted(everything, key=lambda r: r["id"]) if r["id"] in ids]

    def peak_equity(self):
        values = [r["equity"] for r in self.tables.get("equity_snapshots", [])]
        return max(values) if values else None


def make_store(settings):
    if settings.supabase_url and settings.supabase_key:
        return SupabaseStore(settings.supabase_url, settings.supabase_key)
    print("Supabase not configured: printing records instead of saving them.")
    return MemoryStore()
