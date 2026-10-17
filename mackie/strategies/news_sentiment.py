"""News trading: buy on strongly positive, material news; exit on the stop/target bracket, after a few days,
or when strongly negative news arrives for a stock we hold."""
from datetime import date


def entries(scored, held, open_count, settings):
    """scored: list of {"symbol", "sentiment", "confidence", "materiality", ...}. Returns symbols to buy."""
    picks = []
    for s in sorted(scored, key=lambda x: x["sentiment"] * x["confidence"], reverse=True):
        if open_count + len(picks) >= settings.news_max_positions:
            break
        if (
            s["symbol"] in settings.news_symbols
            and s["symbol"] not in held
            and s["symbol"] not in [p["symbol"] for p in picks]
            and s["sentiment"] >= settings.news_min_sentiment
            and s["confidence"] >= settings.news_min_confidence
            and s["materiality"] in ("medium", "high")
        ):
            picks.append(s)
    return picks


def exits(holdings, scored, today, settings):
    """holdings: {symbol: {"entry_date": "YYYY-MM-DD"}}. Returns {symbol: reason} to close."""
    out = {}
    for symbol, info in holdings.items():
        held_days = _business_days(date.fromisoformat(info["entry_date"]), today)
        if held_days >= settings.news_hold_days:
            out[symbol] = f"held {held_days} trading days"
    for s in scored:
        if s["symbol"] in holdings and s["sentiment"] <= -settings.news_min_sentiment and s["confidence"] >= settings.news_min_confidence:
            out[s["symbol"]] = f"negative news: {s['headline'][:80]}"
    return out


def _business_days(start, end):
    import numpy as np

    return int(np.busday_count(start, end))
