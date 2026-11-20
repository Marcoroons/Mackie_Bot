"""Command line entry point.

    python -m mackie research                # one round of Claude strategy research
    python -m mackie worker                  # always-on runner for Railway: snapshots, Claude, nightly research
"""
import argparse

from .broker import AlpacaBroker
from .config import Settings
from .store import make_store


def main():
    parser = argparse.ArgumentParser(prog="mackie")
    parser.add_argument("command", choices=["research", "worker"])
    parser.add_argument("--per-round", type=int, default=8, help="research: recipes Claude proposes per round")
    parser.add_argument("--skip-if-worker", action="store_true",
                        help="do nothing if an always-on worker is running (used by GitHub's schedule)")
    args = parser.parse_args()

    settings = Settings()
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
