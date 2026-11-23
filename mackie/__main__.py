"""Command line entry point.

    python -m mackie research                # one round of Claude strategy research
    python -m mackie worker                  # always-on runner for Railway: snapshots, Claude, nightly research
    python -m mackie watchdog                # alerts on Telegram if the worker, research or deploy went quiet
"""
import argparse

from .broker import AlpacaBroker
from .config import Settings
from .store import make_store


def main():
    parser = argparse.ArgumentParser(prog="mackie")
    parser.add_argument("command", choices=["research", "worker", "watchdog"])
    parser.add_argument("--per-round", type=int, default=8, help="research: recipes Claude proposes per round")
    parser.add_argument("--skip-if-worker", action="store_true",
                        help="do nothing if an always-on worker is running (used by GitHub's schedule)")
    args = parser.parse_args()

    settings = Settings()
    if args.command == "watchdog":  # GitHub Actions, hourly: only needs Supabase and Telegram
        import os

        import json

        from .watchdog import check, summary

        main_commit = {"sha": os.environ.get("MAIN_SHA"), "time": os.environ.get("MAIN_TIME")}
        store = make_store(settings)
        print(check(store, main=main_commit if main_commit["sha"] else None))
        print("state: " + json.dumps(summary(store), default=str, indent=1))
        return
    settings.check()
    broker, store = AlpacaBroker(settings), make_store(settings)

    if args.skip_if_worker:
        from .worker import worker_alive

        if worker_alive(store):
            print("An always-on worker is running, so this scheduled run stands down.")
            return

    if args.command == "worker":
        from .worker import run

        run(settings, broker, store)
        return

    if not settings.anthropic_key:
        raise SystemExit("research needs ANTHROPIC_API_KEY")
    from . import history
    from .research import engine
    from .research.loop import run_round
    from .research.researcher import Researcher

    run_round(store, Researcher(settings), history.yahoo_closes(engine.UNIVERSE), args.per_round)


if __name__ == "__main__":
    main()
