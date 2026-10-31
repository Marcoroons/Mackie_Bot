"""Market data for day-trading backtests: 5-minute Alpaca bars per market, cut into days and kept in memory."""
import threading
import time

import pandas as pd

from .. import history
from . import engine

KEEP_SECONDS = 12 * 3600


class MarketData:
    def __init__(self, key, secret, fetch=None):
        self.key, self.secret = key, secret
        self.fetch = fetch or history.alpaca_bars
        self._cache, self._lock = {}, threading.Lock()

    def _market(self, symbol, from_year):
        k = (symbol, from_year)
        with self._lock:
            hit = self._cache.get(k)
            if hit and time.time() - hit[0] < KEEP_SECONDS:
                return hit[1]
        # A longer history already in memory covers this one too
        with self._lock:
            for (s, y), (ts, days) in self._cache.items():
                if s == symbol and y <= from_year and time.time() - ts < KEEP_SECONDS:
                    return days
        bars = self.fetch(self.key, self.secret, [symbol], pd.Timestamp(f"{from_year}-01-01"), minutes=5)
        days = engine.prepare(bars[symbol]) if symbol in bars else []
        with self._lock:
            self._cache[k] = (time.time(), days)
        return days

    def __call__(self, markets, start, end=None):
        """Days for each market, from a year before `start` so trend filters have history (engine.run trims)."""
        from_year = max(2016, pd.Timestamp(start).year - 1)
        return {s: self._market(s, from_year) for s in markets}
