"""Command line entry point.

    python -m mackie tick                    # run all bots once (what GitHub Actions does)
    python -m mackie tick --only news        # run one bot
    python -m mackie tick --force-weekly     # rebalance the weekly bot now
    python -m mackie loop --every 60         # run continuously, for an always-on machine (true minute trading)
"""
import argparse
import time

from .bots import BOTS, tick
from .broker import AlpacaBroker
from .config import Settings
from .store import make_store


def main():
    parser = argparse.ArgumentParser(prog="mackie")
    parser.add_argument("command", choices=["tick", "loop"])
    parser.add_argument("--only", choices=BOTS, action="append", help="run only these bots")
    parser.add_argument("--force-weekly", action="store_true", help="rebalance the weekly bot even if done this week")
    parser.add_argument("--every", type=int, default=60, help="seconds between ticks in loop mode")
    args = parser.parse_args()

    settings = Settings()
    settings.check()
    broker, store = AlpacaBroker(settings), make_store(settings)
    scorer = None
    if settings.anthropic_key:
        from .sentiment import SentimentScorer

        scorer = SentimentScorer(settings)

    while True:
        status = tick(settings, broker, store, scorer, only=args.only, force_weekly=args.force_weekly)
        print(f"tick finished: {status}")
        if args.command == "tick":
            raise SystemExit(0 if status == "ok" else 1)
        args.force_weekly = False  # only the first loop iteration is forced
        time.sleep(args.every)


if __name__ == "__main__":
    main()
