"""Scores past headlines with Claude so the news bot can be backtested.

    python -m mackie backfill-news --days 90 --max 500

Works back from today a month at a time, skips headlines already scored, and saves each score to the
news_history table. Each headline costs one Claude call, so --max caps how many get scored per run.
"""
from datetime import timedelta

from .store import now


def backfill(settings, broker, store, scorer, days=90, max_articles=500):
    end, start, done = now(), now() - timedelta(days=days), 0
    window_end = end
    while window_end > start and done < max_articles:
        window_start = max(start, window_end - timedelta(days=30))
        articles = broker.latest_news(settings.news_symbols, window_start, window_end, limit=None)
        seen = store.seen_news_ids([a["id"] for a in articles], table="news_history")
        fresh = [a for a in articles if a["id"] not in seen]
        print(f"{window_start:%Y-%m-%d} to {window_end:%Y-%m-%d}: {len(articles)} headlines, {len(fresh)} new")
        for article in fresh:
            if done >= max_articles:
                break
            for symbol in [x for x in article["symbols"] if x in settings.news_symbols][:2]:
                result = scorer.score(symbol, article)
                if result is None:
                    continue
                store.upsert("news_history", {"news_id": article["id"], "symbol": symbol, "ts": now(),
                                              "published_at": article["created_at"], "headline": article["headline"],
                                              "source": article["source"], "url": article["url"],
                                              "model": settings.claude_model, **result},
                             on_conflict="news_id,symbol")
            done += 1
        window_end = window_start
    print(f"scored {done} headlines")
    return done
