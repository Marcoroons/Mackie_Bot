"""Command line entry point.

    python -m mackie tick                    # run all bots once (what GitHub Actions does)
    python -m mackie tick --only news        # run one bot
    python -m mackie tick --force-weekly     # rebalance the weekly bot now
    python -m mackie loop --every 60         # run continuously, for an always-on machine (true minute trading)
    python -m mackie backfill-news --days 90 # score past headlines with Claude for the news bot's backtest
    python -m mackie research                # one round of Claude strategy research
    python -m mackie precompute              # save standard backtest results for the dashboards
    python -m mackie worker                  # always-on runner for Railway: bots, nightly research, precompute
"""
import argparse
import time

from .bots import BOTS, tick
from .broker import AlpacaBroker
from .config import Settings
from .store import make_store


def main():
    parser = argparse.ArgumentParser(prog="mackie")
    parser.add_argument("command", choices=["tick", "loop", "backfill-news", "research", "precompute", "worker"])
    parser.add_argument("--only", choices=BOTS, action="append", help="run only these bots")
    parser.add_argument("--force-weekly", action="store_true", help="rebalance the weekly bot even if done this week")
    parser.add_argument("--every", type=int, default=60, help="seconds between ticks in loop mode")
    parser.add_argument("--days", type=int, default=90, help="backfill-news: how far back to go")
    parser.add_argument("--max", type=int, default=500, help="backfill-news: most headlines to score this run")
    parser.add_argument("--per-round", type=int, default=8, help="research: recipes Claude proposes per round")
    parser.add_argument("--skip-if-worker", action="store_true",
                        help="do nothing if an always-on worker is running (used by GitHub's schedule)")
    args = parser.parse_args()

    settings = Settings()
    settings.check()
    broker, store = AlpacaBroker(settings), make_store(settings)
    scorer = None
    if settings.anthropic_key:
        from .sentiment import SentimentScorer

        scorer = SentimentScorer(settings)

    if args.skip_if_worker:
        from .worker import worker_alive

        if worker_alive(store):
            print("An always-on worker is running, so this scheduled run stands down.")
            return

    if args.command == "worker":
        from .worker import run

        run(settings, broker, store, scorer)
        return

    if args.command == "precompute":
        from .precompute import run

        run(settings, store)
        return

    if args.command == "research":
        if not settings.anthropic_key:
            raise SystemExit("research needs ANTHROPIC_API_KEY")
        from . import history
        from .research import engine
        from .research.loop import run_round
        from .research.researcher import Researcher

        run_round(store, Researcher(settings), history.yahoo_closes(engine.UNIVERSE), args.per_round)
        return

    if args.command == "backfill-news":
        if scorer is None:
            raise SystemExit("backfill-news needs ANTHROPIC_API_KEY")
        from .news_backfill import backfill

        backfill(settings, broker, store, scorer, days=args.days, max_articles=args.max)
        return

    while True:
        status = tick(settings, broker, store, scorer, only=args.only, force_weekly=args.force_weekly)
        print(f"tick finished: {status}")
        if args.command == "tick":
            raise SystemExit(0 if status == "ok" else 1)
        args.force_weekly = False  # only the first loop iteration is forced
        time.sleep(args.every)


if __name__ == "__main__":
    main()
