"""Reading research trials without reading the whole table every time.

Every strategy research has ever tested is one row in research_trials: about 300 a night, each with its full recipe
and every score. Reading them all for one page view (as the pages used to) gets slower every night, and anything that
reads "the newest 10,000" stops seeing the older ones after about a month. The pages need two different things:

- `index(store)`: a few small columns of every trial, newest first: enough to count, rank, filter and sort them.
  It is kept in memory. A trial is saved once, with its result, and only ever added, so after the first read each
  call asks only for trials newer than the newest it has (one small request, usually with nothing in it). The whole
  index is read again every FULL_EVERY seconds, which picks up the rare edits to old trials (mackie/research/
  recheck.py and backfill.py, run by hand).
- `full(store, ids)`: every column of just those trials, for the handful a page actually shows.

Index rows have the shape the rest of the code reads trials in ("validation" and "holdout" are the whole scores,
the kind is at recipe["engine"], a locked-test result borrowed from an earlier version at checks["locked"]), so
near_misses, why_failed and the funnel work on them unchanged. A helper that needs another column of every trial
needs it added to LIGHT (or PICKED) here.
"""
import threading
import time
import weakref

TABLE = "research_trials"
LIGHT = "id,ts,name,status,failed_at,parent_id,origin,dsr,validation,holdout"
PICKED = "recipe->>engine,checks->locked"  # the one value needed out of each of the two big columns
FULL_EVERY = 600  # seconds between complete re-reads of the index
BY_ID = 200  # most ids in one request (they travel in its address)

_KEPT = weakref.WeakKeyDictionary()  # store -> {"rows": {id: row}, "list": newest first, "read": when read in full}
_LOCK = threading.Lock()


def _light(store, after=None):
    try:
        rows = store.rows(TABLE, columns=f"{LIGHT},{PICKED}", after=after)
    except Exception as e:
        # Asking for columns by name fails if Supabase is missing one (sql/schema.sql not rerun yet) or won't pick a
        # value out of a JSON column. Reading whole rows always works: slower, and the pages still load.
        print(f"trial index: reading whole rows instead ({type(e).__name__}: {e})")
        rows = [{**{k: r.get(k) for k in LIGHT.split(",")}, "engine": (r.get("recipe") or {}).get("engine"),
                 "locked": (r.get("checks") or {}).get("locked")} for r in store.rows(TABLE, after=after)]
    out = []
    for r in rows:
        engine, locked = r.pop("engine", None), r.pop("locked", None)
        out.append({**r, "recipe": {"engine": engine} if engine else {}, "checks": {"locked": locked} if locked else {}})
    return out


def _newest_first(rows):
    return sorted(rows, key=lambda r: r.get("id") or 0, reverse=True)


def index(store):
    """The small columns of every trial, newest first. Treat the rows as read-only: they are shared."""
    from .store import MemoryStore

    if isinstance(store, MemoryStore):  # already in memory: there is nothing to save by keeping a copy
        return _newest_first(_light(store))
    with _LOCK:  # one reader at a time, so two page views never both read the whole table
        kept = _KEPT.get(store)
        if kept is None or time.monotonic() - kept["read"] > FULL_EVERY:
            started = time.monotonic()
            rows = _light(store)
            kept = _KEPT[store] = {"rows": {r["id"]: r for r in rows}, "list": _newest_first(rows), "read": started}
        else:
            new = _light(store, after=max(kept["rows"], default=0))
            if new:
                kept["rows"].update({r["id"]: r for r in new})
                kept["list"] = _newest_first(kept["rows"].values())
        return list(kept["list"])


def full(store, ids):
    """{id: the whole row} for these trials, however big the table is. Ids that don't exist are just left out."""
    wanted = set()
    for i in ids:
        try:
            wanted.add(int(i))
        except (TypeError, ValueError):  # a strategy with no trial behind it
            pass
    ids, out = sorted(wanted), {}
    for lo in range(0, len(ids), BY_ID):
        out.update({r["id"]: r for r in store.rows(TABLE, where={"id": ids[lo:lo + BY_ID]})})
    return out
