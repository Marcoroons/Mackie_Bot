"""Runs the standard backtests ahead of time and saves the results, so dashboards only read finished numbers.

    python -m mackie precompute

Each result is saved to the `results` table under a name ("backtest_lab", "bot_backtests", "day_trading_lab")
as JSON: score tables plus weekly equity curves for charts.
"""
import math
import traceback

import pandas as pd

from . import backtest as bt
from . import bot_backtest as rb
from . import history
from . import intraday_backtest as ib
from .store import now

SPLIT = "2016-01-01"


def _clean(x):
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, float) and not math.isfinite(x):
        return None
    if hasattr(x, "item"):  # numpy scalars
        return _clean(x.item())
    return x


def curve(daily):
    """Growth of $10,000, one point per week, as [["2024-01-05", 10123.4], ...]."""
    if daily.empty:
        return []
    equity = 10_000 * (1 + daily).cumprod()
    weekly = equity.resample("W-FRI").last().dropna()
    return [[d.strftime("%Y-%m-%d"), round(float(v), 2)] for d, v in weekly.items()]


def backtest_lab(close, cost=bt.COST_PER_SIDE):
    needed = sorted({t for s in bt.STRATEGIES.values() for t in s.tickers})
    start = history.first_full_date(close, needed) + pd.Timedelta(days=380)
    split = max(pd.Timestamp(SPLIT), start + pd.Timedelta(days=365))
    spy_net = bt.backtest(bt.buy_and_hold(close), close, 0.0)[0].loc[start:]
    spy_vol = spy_net.loc[:split].std() * 252 ** 0.5
    rows = []
    for name, strat in bt.STRATEGIES.items():
        net, held = bt.backtest(strat.run(close).fillna(0.0), close, cost)
        scaled, k = bt.match_volatility(net.loc[start:], spy_vol, close["SHY"].pct_change(), end=split, max_k=3.0)
        rows.append({"name": strat.label(name), "about": strat.about,
                     "all": bt.scorecard(net, held, start), "before_split": bt.scorecard(net, held, start, split - pd.Timedelta(days=1)),
                     "after_split": bt.scorecard(net, held, split),
                     "same_risk_as_spy": {"exposure": k, **bt.scorecard(scaled, held.loc[start:] * k)},
                     "curve": curve(net.loc[start:])})
    return {"start": start.strftime("%Y-%m-%d"), "split": split.strftime("%Y-%m-%d"), "cost": cost, "strategies": rows}


def bot_backtests(settings, close, intraday_bars, news_scores, news_ohlc, cost=0.0003):
    out = {"allocations": {"intraday": settings.alloc_intraday, "weekly": settings.alloc_weekly, "news": settings.alloc_news}}
    spy = close["SPY"].pct_change().fillna(0.0)
    daily = {}
    intraday, trades = rb.replay_intraday(intraday_bars, settings, cost) if intraday_bars else (pd.Series(dtype=float), pd.DataFrame())
    weekly, _ = rb.replay_weekly(close, settings, cost)
    weekly = weekly.loc[weekly.ne(0).idxmax():] if weekly.ne(0).any() else weekly
    news, news_trades = (rb.replay_news(news_scores, news_ohlc, settings, cost)
                         if news_scores is not None and not news_scores.empty else (pd.Series(dtype=float), pd.DataFrame()))
    if not news.empty:
        news = news.loc[news_scores["published_at"].min().tz_convert(None).normalize():]
    for bot, d, t in (("intraday", intraday, trades), ("weekly", weekly, None), ("news", news, news_trades)):
        if d.empty:
            out[bot] = None
            continue
        daily[bot] = d
        bench = spy.reindex(d.index).fillna(0.0)
        out[bot] = {"from": d.index[0].strftime("%Y-%m-%d"), "stats": ib.stats(d, t), "spy": ib.stats(bench),
                    "curve": curve(d), "spy_curve": curve(bench)}
    if len(daily) == 3:
        account = rb.combine(daily, settings)
        bench = spy.reindex(account.index).fillna(0.0)
        out["combined"] = {"from": account.index[0].strftime("%Y-%m-%d"), "stats": ib.stats(account), "spy": ib.stats(bench),
                           "curve": curve(account), "spy_curve": curve(bench)}
    else:
        out["combined"] = None
    return out


def day_trading_lab(bars, cost=0.0003):
    rows = []
    hold = pd.concat([ib.hold_returns(b) for b in bars.values()], axis=1).fillna(0.0).mean(axis=1)
    for name, rule in ib.RULES.items():
        params = {k: default for k, (_, default, *_rest) in rule.params.items()}
        per_symbol, trades = [], []
        for b in bars.values():
            d, t = ib.run(b, rule.fn, cost=cost, **params)
            per_symbol.append(d)
            trades.append(t)
        d = pd.concat(per_symbol, axis=1).fillna(0.0).mean(axis=1)
        t = pd.concat([x for x in trades if not x.empty]) if any(not x.empty for x in trades) else pd.DataFrame(columns=["return"])
        rows.append({"name": name, "about": rule.about, "params": params, "stats": ib.stats(d, t), "curve": curve(d)})
    return {"symbols": list(bars), "hold": {"stats": ib.stats(hold), "curve": curve(hold)}, "rules": rows}


def run(settings, store):
    """Compute everything and save it. One failing piece doesn't stop the others."""
    key, secret = settings.alpaca_key, settings.alpaca_secret
    done = []
    try:
        close = history.yahoo_closes(sorted(set(bt.TICKERS) | set(settings.weekly_symbols)))
    except Exception:
        print(f"precompute: couldn't load daily prices\n{traceback.format_exc(limit=2)}")
        return done
    start = pd.Timestamp.now() - pd.Timedelta(days=365 * 3)

    def save(name, fn):
        try:
            store.upsert("results", {"name": name, "computed_at": now(), "payload": _clean(fn())}, on_conflict="name")
            done.append(name)
        except Exception:
            print(f"precompute {name} failed\n{traceback.format_exc(limit=3)}")

    save("backtest_lab", lambda: backtest_lab(close))
    intraday = history.alpaca_bars(key, secret, sorted(set(settings.intraday_symbols) | {"SPY"}), start, minutes=5)
    save("day_trading_lab", lambda: day_trading_lab({s: intraday[s] for s in ("QQQ", "IWM", "DIA") if s in intraday}))

    def bots():
        scores = pd.DataFrame(store.rows("news_history", order="published_at"))
        ohlc = None
        if not scores.empty:
            scores["published_at"] = pd.to_datetime(scores["published_at"], utc=True)
            for col in ("sentiment", "confidence"):
                scores[col] = scores[col].astype(float)
            ohlc = history.alpaca_bars(key, secret, settings.news_symbols,
                                       scores["published_at"].min().tz_convert(None).normalize() - pd.Timedelta(days=5))
        return bot_backtests(settings, close, {s: intraday[s] for s in settings.intraday_symbols if s in intraday}, scores, ohlc)

    save("bot_backtests", bots)
    print(f"precompute saved: {', '.join(done) or 'nothing'}")
    return done
