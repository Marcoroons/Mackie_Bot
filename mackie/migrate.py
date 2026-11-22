"""Applies sql/schema.sql to Supabase when the worker starts, so the database is never behind the code.

Before this, every new column meant marco rerunning sql/schema.sql by hand in Supabase's SQL editor, and a missed
rerun made saves fail (November 2026). The file only ever adds things ("create table if not exists", "add column if
not exists"), so running it again is harmless.

It needs a direct Postgres connection, which the Supabase API keys can't give: set SUPABASE_DB_URL on Railway to the
connection string from Supabase > Project Settings > Database > Connection string (URI, with the password filled
in). Without it nothing runs here, saves skip the columns that are missing (mackie/store.py) and the watchdog
reminds marco to rerun the file.

The file's hash is kept in bot_state "migrations", so it is only applied again when it changes.
"""
import hashlib
import os
from pathlib import Path

from .store import now

STATE = "migrations"
SCHEMA = Path(__file__).resolve().parent.parent / "sql" / "schema.sql"


def _connect(url):
    import psycopg

    return psycopg.connect(url, autocommit=True, connect_timeout=15)


def apply(store, url=None, connect=_connect, path=SCHEMA):
    """Returns "applied", "current" (already applied), "off" (no SUPABASE_DB_URL) or "failed"."""
    url = url or os.environ.get("SUPABASE_DB_URL")
    if not url:
        return "off"
    try:
        sql = Path(path).read_text()
        digest = hashlib.sha256(sql.encode()).hexdigest()
        if (store.get_state(STATE) or {}).get("applied") == digest:
            return "current"
        with connect(url) as db:
            db.execute(sql)
            db.execute("notify pgrst, 'reload schema'")  # so the API sees the new columns straight away
        store.set_state(STATE, {"applied": digest, "ts": now().isoformat()})
        store.set_state("schema", {"missing": [], "ts": now().isoformat()})  # clears the watchdog's reminder
        if hasattr(store, "missing"):
            store.missing.clear()
        print("database schema applied from sql/schema.sql")
        return "applied"
    except Exception as e:  # never worth stopping the worker over: saves still skip what's missing
        print(f"database schema not applied: {e}")
        try:
            store.set_state(STATE, {**(store.get_state(STATE) or {}), "error": str(e)[:300], "ts": now().isoformat()})
        except Exception:
            pass
        return "failed"
