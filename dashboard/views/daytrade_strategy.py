"""One day-trading strategy: what it means, how it did, a chat with Claude to tweak it, its settings and history."""
from datetime import date

import pandas as pd
import streamlit as st
from common import BENCHMARK, COLORS, info
from studio import book, chat, equity_chart, fmt, metric_row, need_alpaca, report

from mackie.daytrade.spec import (ALL_MARKETS, DATA_START, DIRECTIONS, ENTRIES, MARKETS, MAX_MARKETS, METRICS,
                                  SCORE_EXPLAIN, TARGETS, DayStrategy)

HOW_TESTED = (
    "**How every strategy is tested**\n\n"
    "- Uses real 5-minute bars from Alpaca (history from 2016).\n"
    "- A signal is read when a 5-minute bar closes and the trade starts at the next bar's open, so it never "
    "peeks at the future.\n"
    "- On every bar the stop is checked before the target, which is the cautious order.\n"
    "- Everything is sold by the exit time. Nothing is held overnight.\n"
    "- Each market gets an equal share of the money, and costs are charged on the way in and out.\n\n"
    f"**Practice and exam.** {SCORE_EXPLAIN}")


def render(strategy_id):
    b = book()
    row = b.get(strategy_id)
    if not row or not row.get("spec"):
        st.error("This strategy no longer exists.")
        return
    spec = DayStrategy.model_validate(row["spec"])
    entry = ENTRIES[spec.entry]
    version = len(row.get("versions") or [])

    st.title(row["name"])
    exam = row.get("exam") or {}
    badges = [f":gray-badge[{'by Claude' if row.get('author') == 'claude' else 'starter' if row.get('author') == 'starter' else 'your idea'}]",
              f":gray-badge[version {version}]"]
    if exam.get("version") == version:
        badges.append(":green-badge[passed the exam]" if exam.get("passed") else ":red-badge[failed the exam]")
    else:
        badges.append(":orange-badge[exam not taken yet]")
    if row.get("best_score") is not None:
        badges.append(f":blue-badge[best practice score {row['best_score']}]")
    if row.get("status") == "archived":
        badges.append(":gray-badge[archived]")
    st.markdown(" ".join(badges))

    with st.container(border=True):
        st.markdown(f"**{entry.title}.** {entry.summary}")
        st.caption(spec.describe() + f". Markets: {', '.join(spec.markets)}. From {spec.start}"
                   + (f" to {spec.end}" if spec.end else " to today") + ".")
        c1, c2, c3 = st.columns(3)
        with c1:
            info("What this strategy means", f"**{entry.title}**\n\n{entry.explain}\n\n" + "\n".join(
                f"- **{s.label}:** {s.explain}" for s in entry.settings.values())
                 + (f"\n- **Its own stop:** {entry.natural_stop}" if entry.natural_stop else "")
                 + (f"\n- **Its own target:** {entry.natural_target}" if entry.natural_target else ""))
        with c2:
            info("How it's tested", HOW_TESTED)
        with c3:
            info("What the numbers mean", "\n".join(f"- **{label}:** {text}" for label, text in METRICS.values()))
        if row.get("reasoning"):
            st.markdown(f":material/lightbulb: **Why it should work** ({'Claude' if row.get('author') == 'claude' else 'reasoning'}): {row['reasoning']}")

    need_alpaca()
    r = report(spec, strategy_id)
    if not r:
        st.warning("No market data for these markets and dates.")
    else:
        st.subheader(f"Results {r['period'][0]} to {r['period'][1]}")
        metric_row(r["all"], r["all_buy_hold"])
        rows = {"Practice": r["practice"], "Exam (unseen)": r["exam"],
                "Buy & hold in practice": r["practice_buy_hold"], "Buy & hold in exam": r["exam_buy_hold"]}
        keys = ["growth", "sharpe", "worst_drop", "trades", "win_rate", "profit_factor", "avg_trade"]
        table = pd.DataFrame({name: {METRICS[k][0]: fmt(k, s.get(k)) for k in keys} for name, s in rows.items()}).T
        equity_chart([(spec.name, r["daily"], COLORS[0], False), ("Buy & hold (same markets)", r["bench"], BENCHMARK, True)],
                     exam_starts=r["exam_starts"])
        st.dataframe(table, width="stretch")
        st.caption(f"Practice: {r['period'][0]} to the day before {r['exam_starts']}. Exam: {r['exam_starts']} to "
                   f"{r['period'][1]}. Practice score {r['score']} ({r['score_breakdown']}).")

    tab_chat, tab_edit, tab_markets, tab_trades, tab_versions = st.tabs(
        ["Chat with Claude", "Edit settings", "Markets", "Trades", "Versions"])
    with tab_chat:
        st.caption("Ask Claude to explain the results, tweak one thing at a time, or refine the strategy on its own. "
                   "Every change is saved as a new version you can undo in the Versions tab.")
        chat(f"strategy:{strategy_id}", strategy_id, quick=[
            ("Explain these results", "Explain these results to me simply: what's working, what isn't, and why."),
            ("Refine it for me", "Refine this strategy: diagnose the weak spots, backtest changes, save the best "
                                 "version and take the exam when you're confident. Then write down what you learned."),
            ("Test on more markets", "Test this strategy across a wider range of markets and tell me where it works "
                                     "and where it doesn't. Only save if it clearly helps."),
        ])
    with tab_edit:
        edit_form(strategy_id, row, spec, version)
    if r:
        with tab_markets:
            t = r["trades"]
            per = []
            for sym in spec.markets:
                mt = t[t["symbol"] == sym] if len(t) else t
                per.append({"Market": sym, "Trades": len(mt),
                            "Win rate": (mt["return"] > 0).mean() if len(mt) else None,
                            "Average trade": mt["return"].mean() if len(mt) else None,
                            "Total": (1 + mt["return"]).prod() - 1 if len(mt) else None})
            st.dataframe(pd.DataFrame(per).style.format({"Win rate": "{:.0%}", "Average trade": "{:+.3%}",
                                                         "Total": "{:+.1%}"}, na_rep="-"),
                         width="stretch", hide_index=True,
                         column_config={"Total": st.column_config.Column(help="Gain from this market's trades alone, "
                                                                         "over the whole period")})
            st.caption("Results per market over the whole period. A rule that only works on one market is often luck.")
        with tab_trades:
            t = r["trades"]
            if len(t):
                st.dataframe(t.sort_values("date", ascending=False)[
                    ["date", "symbol", "side", "entry_time", "entry", "stop", "target", "exit", "exit_reason", "return"]]
                    .style.format({"entry": "{:.2f}", "stop": "{:.2f}", "target": "{:.2f}", "exit": "{:.2f}",
                                   "return": "{:+.2%}", "date": lambda d: d.strftime("%Y-%m-%d")}),
                    width="stretch", hide_index=True)
            else:
                st.info("No trades. Check the entry window and day filters.")
    with tab_versions:
        for i, v in reversed(list(enumerate(row.get("versions") or [], start=1))):
            with st.container(border=True):
                vs = DayStrategy.model_validate(v["spec"])
                st.markdown(f"**Version {i}** by {v.get('by', 'you')}, {str(v.get('ts', ''))[:16].replace('T', ' ')}"
                            f" UTC: {v.get('note') or ''}")
                st.caption(vs.describe() + f". Markets: {', '.join(vs.markets)}.")
                if i != version and st.button("Restore this version", key=f"restore-{strategy_id}-{i}"):
                    b.update(strategy_id, vs, v.get("reasoning"), note=f"restored version {i}", by="you")
                    st.rerun()


def edit_form(strategy_id, row, spec, version):
    k = f"s{strategy_id}v{version}-"  # new widget keys after each save, so they show the saved values
    name = st.text_input("Name", spec.name, key=k + "name")
    entries = list(ENTRIES)
    entry = st.selectbox("Entry rule", entries, index=entries.index(spec.entry), key=k + "entry",
                         format_func=lambda e: ENTRIES[e].title, help="\n\n".join(
                             f"**{e.title}:** {e.summary}" for e in ENTRIES.values()))
    st.caption(ENTRIES[entry].explain)
    params = {}
    cols = st.columns(max(1, len(ENTRIES[entry].settings)))
    for col, (p, s) in zip(cols, ENTRIES[entry].settings.items()):
        value = spec.params.get(p, s.default) if entry == spec.entry else s.default
        params[p] = col.slider(s.label, float(s.low), float(s.high), float(value), float(s.step), key=k + p, help=s.explain)

    c1, c2, c3 = st.columns(3)
    direction = c1.radio("Direction", list(DIRECTIONS), index=list(DIRECTIONS).index(spec.direction),
                         format_func=lambda d: DIRECTIONS[d], key=k + "dir",
                         help="Shorting means selling borrowed shares to profit when the price falls.")
    own_stop = c2.checkbox("Use the rule's own stop", spec.stop_pct is None, key=k + "ownstop",
                           help=f"This rule's own stop: {ENTRIES[entry].natural_stop or 'none, so 1% is used'}.")
    stop_pct = None if own_stop else c2.slider("Stop (% from entry)", 0.1, 5.0, float(spec.stop_pct or 1.0), 0.1,
                                               key=k + "stop", help="Sell if the price moves this far against you.")
    trail = c2.slider("Trailing stop (%; 0 = off)", 0.0, 5.0, float(spec.trail_pct or 0.0), 0.1, key=k + "trail",
                      help="Moves the stop up behind the best price reached, locking in gains.")
    target = c3.radio("Target", list(TARGETS), index=list(TARGETS).index(spec.target), format_func=lambda t: TARGETS[t],
                      key=k + "target", help="Where to take profit.")
    target_value = c3.slider("Target size (x risk, or %)", 0.2, 10.0, float(spec.target_value), 0.1, key=k + "tv",
                             help="For 'multiple of the risk': 2 means aim to win twice what you risk. For 'fixed %': "
                                  "the % gain to sell at.", disabled=target == "natural")

    c1, c2, c3, c4 = st.columns(4)
    times = [f"{h:02d}:{m:02d}" for h in range(9, 16) for m in range(0, 60, 5) if (h, m) >= (9, 35)]
    earliest = c1.selectbox("Earliest entry", times, index=times.index(spec.earliest_entry) if spec.earliest_entry in times else 2,
                            key=k + "early", help="No new trades before this time (New York). Gap rules need 09:35.")
    latest = c2.selectbox("Latest entry", times, index=times.index(spec.latest_entry) if spec.latest_entry in times else 65,
                          key=k + "late", help="No new trades after this time.")
    exit_time = c3.selectbox("Sell everything at", times, index=times.index(spec.exit_time) if spec.exit_time in times else 75,
                             key=k + "exit", help="Anything still open is sold at this time, so nothing is held overnight.")
    max_trades = c4.number_input("Max trades per day per market", 1, 3, spec.max_trades_per_day, key=k + "max")

    with st.expander("Day filters (optional)"):
        f1, f2, f3, f4 = st.columns(4)
        min_gap = f1.number_input("Min gap (%)", 0.0, 5.0, float(spec.min_gap_pct or 0.0), 0.1, key=k + "mingap",
                                  help="Only trade days that open at least this far from yesterday's close. 0 = off.")
        max_gap = f2.number_input("Max gap (%)", 0.0, 10.0, float(spec.max_gap_pct or 0.0), 0.1, key=k + "maxgap",
                                  help="Skip days that open further than this from yesterday's close. 0 = off.")
        trend = f3.number_input("Trend filter (days)", 0, 200, int(spec.trend_days or 0), 5, key=k + "trend",
                                help="Only buy when yesterday closed above this many days' average close, and only "
                                     "short below it. 0 = off.")
        rng = f4.number_input("Min yesterday's range (%)", 0.0, 10.0, float(spec.min_prev_range_pct or 0.0), 0.1,
                              key=k + "range", help="Only trade after a day that moved at least this much high to "
                                                    "low. 0 = off.")

    c1, c2, c3 = st.columns([3, 1, 1])
    markets = c1.multiselect(f"Markets (up to {MAX_MARKETS})", ALL_MARKETS, spec.markets, key=k + "markets",
                             max_selections=MAX_MARKETS,
                             help="\n\n".join(f"**{g}:** {', '.join(s)}" for g, s in MARKETS.items()))
    start = c2.date_input("From", spec.start, min_value=DATA_START, max_value=date.today(), key=k + "start",
                          help="Alpaca's 5-minute history starts in 2016. Longer periods take longer to download.")
    cost = c3.number_input("Cost per side (%)", 0.0, 0.5, float(spec.cost_pct), 0.01, key=k + "cost",
                           help="Commission plus slippage each way. 0.03% is realistic for big ETFs.")
    reasoning = st.text_area("Why it should work", row.get("reasoning") or "", key=k + "why")
    note = st.text_input("What did you change? (optional)", key=k + "note")

    b1, b2 = st.columns([1, 4])
    if b1.button("Save as new version", type="primary", key=k + "save"):
        try:
            new = DayStrategy(name=name, entry=entry, params=params, direction=direction, stop_pct=stop_pct,
                              target=target, target_value=target_value, trail_pct=trail or None,
                              earliest_entry=earliest, latest_entry=latest, exit_time=exit_time,
                              max_trades_per_day=int(max_trades), min_gap_pct=min_gap or None,
                              max_gap_pct=max_gap or None, trend_days=int(trend) or None,
                              min_prev_range_pct=rng or None, markets=markets, start=start, end=spec.end,
                              cost_pct=cost)
        except Exception as e:
            st.error(f"Couldn't save: {e}")
        else:
            book().update(strategy_id, new, reasoning, note=note or "edited settings", by="you")
            st.rerun()
    if row.get("status") == "archived":
        if b2.button("Bring back from the archive", key=k + "unarchive"):
            book().set_status(strategy_id, "active")
            st.rerun()
    elif b2.button("Archive this strategy", key=k + "archive",
                   help="Hides it from the overview. Nothing is deleted."):
        book().set_status(strategy_id, "archived")
        st.rerun()
