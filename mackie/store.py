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

    def rows(self, table, order="id", desc=False, limit=100_000):
        out, page = [], 0
        while len(out) < limit:
            lo = page * 1000
            batch = self.db.table(table).select("*").order(order, desc=desc).range(lo, lo + 999).execute().data
            out += batch
            if len(batch) < 1000:
                break
            page += 1
        return out[:limit]

    def recent(self, table, ts_col="ts", since=None, limit=500):
        """Newest rows first, optionally only those at or after `since`."""
        q = self.db.table(table).select("*")
        if since is not None:
            q = q.gte(ts_col, since.isoformat())
        return q.order(ts_col, desc=True).limit(limit).execute().data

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

    def rows(self, table, order="id", desc=False, limit=100_000):
        rows = sorted(self.tables.get(table, []), key=lambda r: r.get(order) or 0, reverse=desc)
        return rows[:limit]

    def recent(self, table, ts_col="ts", since=None, limit=500):
        rows = [r for r in self.tables.get(table, []) if since is None or _as_time(r.get(ts_col)) >= since]
        return sorted(rows, key=lambda r: _as_time(r.get(ts_col)), reverse=True)[:limit]

    def peak_equity(self):
        values = [r["equity"] for r in self.tables.get("equity_snapshots", [])]
        return max(values) if values else None


def make_store(settings):
    if settings.supabase_url and settings.supabase_key:
        return SupabaseStore(settings.supabase_url, settings.supabase_key)
    print("Supabase not configured: printing records instead of saving them.")
    return MemoryStore()
