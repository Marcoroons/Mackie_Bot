"""A small memory for answers that are slow to work out and change slowly (a month's Claude spend, how closely the
account moves with SPY), so opening a page doesn't work them out again every time.

Answers are kept per store, in this process only, for a few minutes each. Nothing is saved anywhere: a restart or
`clear` just means the next page view works the answer out again.
"""
import threading
import time
import weakref

_KEPT = weakref.WeakKeyDictionary()  # store -> {key: (when it was worked out, the answer)}
_LOCK = threading.Lock()


def cached(store, key, seconds, make):
    """The answer `make()` gave for `key` in the last `seconds`, or a fresh one. An error is never kept."""
    with _LOCK:
        hit = _KEPT.setdefault(store, {}).get(key)
    if hit and time.monotonic() - hit[0] < seconds:
        return hit[1]
    value = make()
    with _LOCK:
        _KEPT.setdefault(store, {})[key] = (time.monotonic(), value)
    return value


def clear(store=None):
    """Forgets everything kept for one store (or for all of them)."""
    with _LOCK:
        if store is None:
            _KEPT.clear()
        else:
            _KEPT.pop(store, None)
