"""Backtests a DayStrategy on 5-minute bars across several markets.

Rules of the simulation (the same for every strategy):
- A signal is read at a bar's close and the trade is entered at the next bar's open, so nothing is seen early.
- While in a trade, each bar checks the stop before the target (the cautious order when a bar touches both).
  A bar that opens through the stop or target fills at that open.
- Anything still open is sold at the open of the exit-time bar. Nothing is held overnight.
- Each market gets an equal share of the account; costs are charged on the way in and out.
- Pair and residual reversion (spec.PAIR_ENTRIES) trade two legs at once: the market and, the other way round, the
  hedge market (the same dollars for a pair, beta-matched dollars for a residual). Both legs enter at the next bar's
  open, the stop and target are read on the pair's combined result at each bar's close and filled at the next open
  (there is no high or low for a pair), and costs are charged on both legs. The return is per dollar of both legs.

The period is split in two: the first 70% of days is practice, the last 30% is the exam (see SCORE_EXPLAIN).
"""
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .spec import PAIR_ENTRIES, DayStrategy

EXAM_SHARE = 0.3
MIN_TRADES = 20       # fewer trades than this and the practice score is 0
EXAM_MIN_TRADES = 10


@dataclass
class Day:
    date: pd.Timestamp
    minutes: np.ndarray   # minutes since midnight, New York time, for each bar's start
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    prev_close: float
    prev_range_pct: float
    avg_closes: dict      # trend_days -> average of the previous closes (filled on demand)
    past_closes: np.ndarray


def prepare(bars):
    """Turn one market's bars (New York time index) into a list of regular-hours Days."""
    bars = bars.between_time("09:30", "15:59")
    days, closes, ranges = [], [], []
    for d, g in bars.groupby(bars.index.date):
        if len(g) < 10:
            continue
        t = g.index.hour * 60 + g.index.minute
        days.append(Day(pd.Timestamp(d), np.asarray(t), g["open"].to_numpy(float), g["high"].to_numpy(float),
                        g["low"].to_numpy(float), g["close"].to_numpy(float), g["volume"].to_numpy(float),
                        closes[-1] if closes else np.nan, ranges[-1] if ranges else np.nan, {},
                        np.asarray(closes[-200:], dtype=float)))
        closes.append(float(g["close"].iloc[-1]))
        ranges.append(float((g["high"].max() - g["low"].min()) / g["close"].iloc[-1] * 100))
    return days


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _vwap(day):
    typical = (day.high + day.low + day.close) / 3
    vol = np.cumsum(day.volume)
    return np.where(vol > 0, np.cumsum(typical * day.volume) / np.where(vol > 0, vol, 1), typical)


def _rsi(close, n):
    """RSI over the last n bar-to-bar changes (NaN until there are n of them)."""
    n = int(n)
    out = np.full(len(close), np.nan)
    if len(close) <= n:
        return out
    diff = np.diff(close)
    up = np.concatenate([[0.0], np.cumsum(np.where(diff > 0, diff, 0.0))])
    down = np.concatenate([[0.0], np.cumsum(np.where(diff < 0, -diff, 0.0))])
    u, d = up[n:] - up[:-n], down[n:] - down[:-n]
    with np.errstate(divide="ignore", invalid="ignore"):
        out[n:] = np.where(d <= 1e-12, 100.0, 100 - 100 / (1 + u / np.where(d <= 1e-12, 1.0, d)))
    return out


def signals(day, entry, p):
    """For each bar, whether the rule wants to buy or short at that bar's close, plus the rule's own stop and
    target prices (NaN where it has none)."""
    n = len(day.close)
    long_, short = np.zeros(n, bool), np.zeros(n, bool)
    nan = np.full(n, np.nan)
    ls, ss, lt, st = nan.copy(), nan.copy(), nan.copy(), nan.copy()
    bar = max(1, int(day.minutes[1] - day.minutes[0])) if n > 1 else 5
    gap = (day.open[0] / day.prev_close - 1) * 100 if day.prev_close == day.prev_close else np.nan
    c = day.close

    if entry == "opening_range_breakout":
        k = max(1, int(p["minutes"] // bar))
        hi, lo = day.high[:k].max(), day.low[:k].min()
        long_[k:], short[k:] = c[k:] > hi, c[k:] < lo
        ls[:], ss[:] = lo, hi
    elif entry in ("gap_fade", "gap_and_go") and gap == gap:
        big = abs(gap) >= p["gap_pct"]
        if entry == "gap_fade":
            long_[0], short[0] = big and gap < 0, big and gap > 0
            lt[0] = st[0] = day.prev_close
        else:
            long_[0], short[0] = big and gap > 0 and c[0] > day.open[0], big and gap < 0 and c[0] < day.open[0]
            ls[0], ss[0] = day.low[0], day.high[0]
    elif entry == "vwap_reversion":
        vwap = _vwap(day)
        long_, short = c < vwap * (1 - p["stretch_pct"] / 100), c > vwap * (1 + p["stretch_pct"] / 100)
        lt, st = vwap, vwap
    elif entry == "vwap_trend":
        vwap = _vwap(day)
        above = c > vwap
        k = int(p["confirm_bars"])
        for i in range(k, n):
            if above[i] and not above[i - k:i].any():
                long_[i] = True
            elif not above[i] and above[i - k:i].all():
                short[i] = True
    elif entry == "rsi_reversion":
        r = _rsi(c, p["rsi_bars"])
        long_, short = r < p["level"], r > 100 - p["level"]
    elif entry == "first_hour_momentum":
        at = np.searchsorted(day.minutes, 570 + p["minutes"]) - 1  # the bar that closes at the end of the window
        if 0 <= at < n - 1:
            move = (c[at] / day.open[0] - 1) * 100
            long_[at], short[at] = move >= p["move_pct"], move <= -p["move_pct"]
            ls[at], ss[at] = day.low[:at + 1].min(), day.high[:at + 1].max()
    return long_, short, ls, ss, lt, st


def _day_allowed(day, s):
    """Day filters. Returns (longs allowed, shorts allowed)."""
    gap = abs(day.open[0] / day.prev_close - 1) * 100 if day.prev_close == day.prev_close else np.nan
    if s.min_gap_pct is not None and not gap >= s.min_gap_pct:
        return False, False
    if s.max_gap_pct is not None and gap > s.max_gap_pct:
        return False, False
    if s.min_prev_range_pct is not None and not day.prev_range_pct >= s.min_prev_range_pct:
        return False, False
    ok_long, ok_short = s.direction in ("long", "both"), s.direction in ("short", "both")
    if s.trend_days:
        if len(day.past_closes) < s.trend_days:
            return False, False
        above = day.prev_close > day.past_closes[-s.trend_days:].mean()
        ok_long, ok_short = ok_long and above, ok_short and not above
    return ok_long, ok_short


def trade_day(day, s, p, symbol=""):
    """All trades for one market on one day."""
    ok_long, ok_short = _day_allowed(day, s)
    if not (ok_long or ok_short):
        return []
    long_, short, ls, ss, lt, st = signals(day, s.entry, p)
    earliest, latest, exit_at = _minutes(s.earliest_entry), _minutes(s.latest_entry), _minutes(s.exit_time)
    cost = s.cost_pct / 100
    trades, i, n = [], 0, len(day.close)
    while i < n - 1 and len(trades) < s.max_trades_per_day:
        nxt = day.minutes[i + 1]
        side = 1 if ok_long and long_[i] else -1 if ok_short and short[i] else 0
        if side == 0 or nxt < earliest or nxt > latest or nxt >= exit_at:
            i += 1
            continue
        entry = day.open[i + 1]
        natural_stop = ls[i] if side == 1 else ss[i]
        if s.stop_pct:
            stop = entry * (1 - side * s.stop_pct / 100)
        elif natural_stop == natural_stop:
            stop = natural_stop
        else:
            stop = entry * (1 - side * 0.01)
        risk = (entry - stop) * side
        if risk <= 0:  # opened through the stop already
            i += 1
            continue
        natural_target = lt[i] if side == 1 else st[i]
        if s.target == "pct":
            target = entry * (1 + side * s.target_value / 100)
        elif s.target == "natural" and natural_target == natural_target:
            target = natural_target
        else:
            target = entry + side * (s.target_value if s.target == "r" else 2.0) * risk
        if (target - entry) * side <= 0:  # already past the target
            i += 1
            continue
        best, exit_price, why, j = entry, None, "time", i + 1
        while j < n:
            if day.minutes[j] >= exit_at:
                exit_price = day.open[j]
                break
            o, h, lo = day.open[j], day.high[j], day.low[j]
            if (lo <= stop) if side == 1 else (h >= stop):
                exit_price, why = (min(o, stop) if side == 1 else max(o, stop)), "stop"
                break
            if (h >= target) if side == 1 else (lo <= target):
                exit_price, why = (max(o, target) if side == 1 else min(o, target)), "target"
                break
            if s.trail_pct:
                best = max(best, h) if side == 1 else min(best, lo)
                trail = best * (1 - side * s.trail_pct / 100)
                stop = max(stop, trail) if side == 1 else min(stop, trail)
            j += 1
        if exit_price is None:
            exit_price, j = day.close[-1], n - 1
        trades.append({"symbol": symbol, "date": day.date, "side": "long" if side == 1 else "short",
                       "entry_time": f"{day.minutes[i + 1] // 60:02d}:{day.minutes[i + 1] % 60:02d}",
                       "entry": entry, "stop": stop, "target": target, "exit": exit_price, "exit_reason": why,
                       "return": side * (exit_price / entry - 1) - 2 * cost})
        i = j
    return trades


BETA_DAYS = 60           # residual reversion: beta from this many previous daily closes
BETA_RANGE = (0.2, 3.0)  # kept inside this range, so one odd stretch can't size the hedge leg absurdly


def betas(days, hedge_days, entry):
    """Date -> how much the market moves per 1% of the hedge, from the BETA_DAYS days before (1.0 for a pair)."""
    if entry == "pair_reversion":
        return {}
    a = pd.Series({d.date: d.close[-1] for d in days}).pct_change(fill_method=None)
    b = pd.Series({d.date: d.close[-1] for d in hedge_days}).pct_change(fill_method=None)
    both = pd.concat([a, b], axis=1, keys=["a", "b"]).dropna()
    beta = (both["a"].rolling(BETA_DAYS).cov(both["b"]) / both["b"].rolling(BETA_DAYS).var()).shift(1)
    return beta.clip(*BETA_RANGE).dropna().to_dict()


def trade_pair_day(day, hday, s, p, symbol="", beta=1.0):
    """All pair trades for one market against its hedge on one day. Long = buy the market, short the hedge."""
    ok_long, ok_short = _day_allowed(day, s)
    if hday is None or not (ok_long or ok_short):
        return []
    common, ia, ib = np.intersect1d(day.minutes, hday.minutes, return_indices=True)
    if len(common) < 10 or common[0] != day.minutes[0]:
        return []
    o, c, ho, hc = day.open[ia], day.close[ia], hday.open[ib], hday.close[ib]
    rel = ((c / o[0] - 1) - beta * (hc / ho[0] - 1)) * 100  # % the market is ahead of what the hedge explains
    stretch = p["stretch_pct"]
    earliest, latest, exit_at = _minutes(s.earliest_entry), _minutes(s.latest_entry), _minutes(s.exit_time)
    cost, size = s.cost_pct / 100, 1 + beta
    stop = (s.stop_pct or 1.0) / 100
    trades, i, n = [], 0, len(common)
    while i < n - 1 and len(trades) < s.max_trades_per_day:
        nxt = common[i + 1]
        side = 1 if ok_long and rel[i] <= -stretch else -1 if ok_short and rel[i] >= stretch else 0
        if side == 0 or nxt < earliest or nxt > latest or nxt >= exit_at:
            i += 1
            continue
        target = {"pct": s.target_value / 100, "r": s.target_value * stop}.get(s.target, abs(rel[i]) / 100)
        ea, eb = o[i + 1], ho[i + 1]
        pnl = lambda a, b: side * ((a / ea - 1) - beta * (b / eb - 1))  # noqa: E731  the market leg's dollars
        why, j = "time", i + 1
        xa, xb = c[-1], hc[-1]
        while j < n:
            if common[j] >= exit_at:
                xa, xb = o[j], ho[j]
                break
            now_pnl = pnl(c[j], hc[j])
            if now_pnl <= -stop or now_pnl >= target:
                why = "stop" if now_pnl <= -stop else "target"
                k = min(j + 1, n - 1)  # seen at this bar's close, filled at the next bar's open
                xa, xb, j = (o[k], ho[k], k) if k > j else (c[j], hc[j], j)
                break
            j += 1
        j = min(j, n - 1)
        trades.append({"symbol": symbol, "date": day.date, "side": "long" if side == 1 else "short",
                       "entry_time": f"{common[i + 1] // 60:02d}:{common[i + 1] % 60:02d}", "entry": ea,
                       "stop": ea * (1 - side * stop), "target": ea * (1 + side * target), "exit": xa,
                       "exit_reason": why, "hedge_entry": eb, "hedge_exit": xb, "beta": beta,
                       "return": (pnl(xa, xb) - 2 * cost * size) / size})
        i = j if j > i else i + 1
    return trades


def run(strategy, days_by_symbol):
    """Backtest one strategy. `days_by_symbol` maps each market to prepare()'s output.
    Returns (daily account returns, buy & hold daily returns, trades)."""
    s = strategy if isinstance(strategy, DayStrategy) else DayStrategy.model_validate(strategy)
    p = s.settings()
    start, end = pd.Timestamp(s.start), pd.Timestamp(s.end) if s.end else pd.Timestamp.max
    daily, hold, trades = {}, {}, []
    for sym in s.markets:
        days = [d for d in days_by_symbol.get(sym, []) if start <= d.date <= end]
        if not days:
            continue
        r = {}
        pair = s.entry in PAIR_ENTRIES
        if pair:
            hedge_days = days_by_symbol.get(s.hedge, [])
            hedge_by_date = {d.date: d for d in hedge_days}
            beta = betas(days_by_symbol.get(sym, []), hedge_days, s.entry)
        for d in days:
            if pair:
                b = 1.0 if s.entry == "pair_reversion" else beta.get(d.date)
                t = trade_pair_day(d, hedge_by_date.get(d.date), s, p, sym, b) if b == b and b is not None else []
            else:
                t = trade_day(d, s, p, sym)
            trades += t
            r[d.date] = float(np.prod([1 + x["return"] for x in t]) - 1) if t else 0.0
        daily[sym] = pd.Series(r)
        hold[sym] = pd.Series({d.date: d.close[-1] / d.prev_close - 1 for d in days if d.prev_close == d.prev_close})
    if not daily:
        return pd.Series(dtype=float), pd.Series(dtype=float), pd.DataFrame()
    account = pd.concat(daily, axis=1).fillna(0.0).mean(axis=1).sort_index()
    bench = pd.concat(hold, axis=1).fillna(0.0).mean(axis=1).reindex(account.index).fillna(0.0)
    return account, bench, pd.DataFrame(trades)


def stats(daily, trades=None):
    if daily is None or len(daily) < 5:
        return {}
    equity = (1 + daily).cumprod()
    years = max(len(daily) / 252, 1e-9)
    sd = daily.std()
    out = {"growth": float(equity.iloc[-1] ** (1 / years) - 1), "total_return": float(equity.iloc[-1] - 1),
           "final_10k": float(10_000 * equity.iloc[-1]),
           "sharpe": float(daily.mean() / sd * np.sqrt(252)) if sd > 0 else 0.0,
           "worst_drop": float((equity / equity.cummax() - 1).min()), "days": int(len(daily))}
    if trades is not None:
        r = trades["return"] if len(trades) else pd.Series(dtype=float)
        wins, losses = r[r > 0], r[r <= 0]
        out.update({"trades": int(len(r)), "trades_per_year": float(len(r) / years),
                    "win_rate": float((r > 0).mean()) if len(r) else 0.0,
                    "avg_trade": float(r.mean()) if len(r) else 0.0,
                    "avg_win": float(wins.mean()) if len(wins) else 0.0,
                    "avg_loss": float(losses.mean()) if len(losses) else 0.0,
                    "profit_factor": float(wins.sum() / -losses.sum()) if losses.sum() < 0 else (9.99 if len(wins) else 0.0)})
    return out


def split_date(daily):
    """First day of the exam period."""
    if len(daily) < 10:
        return None
    return daily.index[int(len(daily) * (1 - EXAM_SHARE))]


def _slice(daily, bench, trades, lo=None, hi=None):
    keep = (daily.index >= (lo or daily.index[0])) & (daily.index < (hi or daily.index[-1] + pd.Timedelta(days=1)))
    d, b = daily[keep], bench[keep]
    t = trades[(trades["date"] >= d.index[0]) & (trades["date"] <= d.index[-1])] if len(trades) and len(d) else trades.iloc[:0]
    return d, b, t


def practice_score(st, hold, by_market):
    """Carrot points for a practice result: 0 if there are too few trades, then up to ~100."""
    if not st or st.get("trades", 0) < MIN_TRADES:
        return 0, f"fewer than {MIN_TRADES} trades, so the result can't be trusted"
    pts = np.clip(st["sharpe"], -2, 3) * 20
    notes = [f"Sharpe {st['sharpe']:.2f} -> {pts:+.0f}"]
    if st["sharpe"] > hold.get("sharpe", 0):
        pts += 15
        notes.append("beats buy & hold's Sharpe +15")
    pf = float(np.clip((st["profit_factor"] - 1) * 50, -20, 20))
    pts += pf
    notes.append(f"profit factor {st['profit_factor']:.2f} -> {pf:+.0f}")
    if by_market:
        share = np.mean([m.get("total_return", 0) > 0 for m in by_market.values()])
        pts += 10 * share
        notes.append(f"profitable in {share:.0%} of markets -> {10 * share:+.0f}")
    if st["worst_drop"] < -0.25:
        pts -= 20
        notes.append("worst drop beyond -25% -> -20")
    return int(round(pts)), "; ".join(notes)


def exam_verdict(exam, exam_hold, practice):
    """Pass rules for the exam (all in code): positive in practice, enough trades, Sharpe of at least 0.5 that holds up against practice,
    and a profit factor above 1.1. Beating buy & hold's Sharpe earns a bonus."""
    if not exam or exam.get("trades", 0) < EXAM_MIN_TRADES:
        return False, False, f"fewer than {EXAM_MIN_TRADES} trades in the exam period"
    reasons = []
    if not practice or practice.get("sharpe", 0) <= 0:
        reasons.append("it lost money in practice, so an exam pass would be luck")
    if exam["sharpe"] < 0.5:
        reasons.append(f"exam Sharpe {exam['sharpe']:.2f} is below 0.5")
    if practice and practice.get("sharpe", 0) > 0 and exam["sharpe"] < 0.5 * practice["sharpe"]:
        reasons.append("exam Sharpe fell to less than half the practice Sharpe (likely overfit)")
    if exam["profit_factor"] < 1.1:
        reasons.append(f"exam profit factor {exam['profit_factor']:.2f} is below 1.1")
    passed = not reasons
    beat = passed and exam["sharpe"] > exam_hold.get("sharpe", 0)
    return passed, beat, "; ".join(reasons) or "passed"


def curve(daily, points=150):
    if daily is None or daily.empty:
        return []
    equity = 10_000 * (1 + daily).cumprod()
    step = max(1, len(equity) // points)
    pts = equity.iloc[::step]
    if pts.index[-1] != equity.index[-1]:
        pts = pd.concat([pts, equity.iloc[-1:]])
    return [[d.strftime("%Y-%m-%d"), round(float(v), 2)] for d, v in pts.items()]


def evaluate(strategy, days_by_symbol, include_exam=False, ran=None):
    """Everything the pages and Claude need about one strategy, as plain JSON-friendly values.
    The exam slice is only included when asked for. `ran` reuses run()'s output if it's already been computed."""
    s = strategy if isinstance(strategy, DayStrategy) else DayStrategy.model_validate(strategy)
    daily, bench, trades = ran or run(s, days_by_symbol)
    if daily.empty:
        return {"error": "no bars for these markets and dates"}
    cut = split_date(daily)
    pd_, pb, pt = _slice(daily, bench, trades, hi=cut)
    practice, practice_hold = stats(pd_, pt), stats(pb)
    by_market = {}
    for sym in s.markets:
        mt = pt[pt["symbol"] == sym] if len(pt) else pt
        if len(mt):
            r = mt.groupby("date")["return"].apply(lambda x: float(np.prod(1 + x) - 1))
            by_market[sym] = {"trades": int(len(mt)), "win_rate": float((mt["return"] > 0).mean()),
                              "total_return": float(np.prod(1 + r) - 1), "avg_trade": float(mt["return"].mean())}
        else:
            by_market[sym] = {"trades": 0, "win_rate": 0.0, "total_return": 0.0, "avg_trade": 0.0}
    score, why = practice_score(practice, practice_hold, by_market)
    out = {"period": [daily.index[0].strftime("%Y-%m-%d"), daily.index[-1].strftime("%Y-%m-%d")],
           "exam_starts": cut.strftime("%Y-%m-%d") if cut is not None else None,
           "practice": practice, "practice_buy_hold": practice_hold, "by_market": by_market,
           "by_side": {side: {"trades": int((pt["side"] == side).sum()),
                              "avg_trade": float(pt.loc[pt["side"] == side, "return"].mean())
                              if (pt["side"] == side).any() else 0.0}
                       for side in ("long", "short")} if len(pt) else {},
           "exit_reasons": pt["exit_reason"].value_counts().to_dict() if len(pt) else {},
           "score": score, "score_breakdown": why}
    if include_exam:
        ed, eb, et = _slice(daily, bench, trades, lo=cut)
        exam, exam_hold = stats(ed, et), stats(eb)
        passed, beat, verdict = exam_verdict(exam, exam_hold, practice)
        out.update({"exam": exam, "exam_buy_hold": exam_hold, "passed": passed, "beat_buy_hold": beat,
                    "verdict": verdict})
    return out


def full_report(strategy, days_by_symbol):
    """For the dashboard: whole-period stats, both slices, curves and the trade list."""
    s = strategy if isinstance(strategy, DayStrategy) else DayStrategy.model_validate(strategy)
    daily, bench, trades = run(s, days_by_symbol)
    if daily.empty:
        return None
    report = evaluate(s, days_by_symbol, include_exam=True, ran=(daily, bench, trades))
    report.update({"all": stats(daily, trades), "all_buy_hold": stats(bench), "daily": daily, "bench": bench,
                   "trades": trades, "curve": curve(daily), "bench_curve": curve(bench)})
    return report
