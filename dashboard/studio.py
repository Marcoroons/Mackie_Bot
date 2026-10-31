"""Shared pieces of the day trading pages: market data, cached backtests, and the chat with Claude."""
import json

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import BENCHMARK, secret, store

from mackie import history
from mackie.daytrade import engine
from mackie.daytrade.book import StrategyBook
from mackie.daytrade.coach import Coach, _summary, transcript
from mackie.daytrade.spec import METRICS, DayStrategy

PAGES = {}  # strategy id -> st.Page, filled by Overview.py so pages can link to each other

FORMATS = {"growth": "{:+.1%}", "total_return": "{:+.1%}", "final_10k": "${:,.0f}", "sharpe": "{:.2f}",
           "worst_drop": "{:.1%}", "trades": "{:,.0f}", "trades_per_year": "{:.0f}", "win_rate": "{:.0%}",
           "avg_trade": "{:+.3%}", "avg_win": "{:+.2%}", "avg_loss": "{:+.2%}", "profit_factor": "{:.2f}"}


def fmt(key, value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "-"
    return FORMATS.get(key, "{}").format(value)


def book():
    return StrategyBook(store())


def need_alpaca():
    if not (secret("ALPACA_API_KEY") and secret("ALPACA_SECRET_KEY")):
        st.error("Add ALPACA_API_KEY and ALPACA_SECRET_KEY to the app's secrets to download market data.")
        st.stop()


@st.cache_resource(ttl=12 * 3600, show_spinner=False, max_entries=60)
def _market(symbol, from_year):
    """5-minute bars for one market from January of `from_year`, cut into trading days. Kept in memory for 12 hours."""
    bars = history.alpaca_bars(secret("ALPACA_API_KEY"), secret("ALPACA_SECRET_KEY"), [symbol],
                               pd.Timestamp(f"{from_year}-01-01"), minutes=5)
    return engine.prepare(bars[symbol]) if symbol in bars else []


def load_days(markets, start, end=None):
    """Prepared days for each market, starting a year before `start` so trend filters have history."""
    from_year = max(2016, pd.Timestamp(start).year - 1)
    out = {}
    for sym in markets:
        with st.spinner(f"Downloading 5-minute bars for {sym} since {from_year} (first time only)..."):
            out[sym] = _market(sym, from_year)
    return out


@st.cache_resource(show_spinner=False, max_entries=100)
def _report(spec_json):
    spec = DayStrategy.model_validate_json(spec_json)
    return engine.full_report(spec, load_days(tuple(spec.markets), spec.start, spec.end))


def report(spec, strategy_id=None):
    """Full backtest of a strategy (cached by its settings). Also keeps the overview's summary up to date."""
    spec_json = DayStrategy.model_validate(spec).model_dump_json()
    with st.spinner("Running the backtest..."):
        r = _report(spec_json)
    if r and strategy_id:
        row = book().get(strategy_id)
        if row and (row.get("last_result") or {}).get("spec") != spec_json:
            summary = _summary(r)
            summary.update({"spec": spec_json, "all": {k: r["all"].get(k) for k in FORMATS},
                            "all_buy_hold": {k: r["all_buy_hold"].get(k) for k in ("growth", "sharpe", "worst_drop")}})
            book().save_result(strategy_id, json.loads(json.dumps(summary, default=float)))
    return r


def metric_row(stats, bench=None, keys=("growth", "sharpe", "win_rate", "avg_win", "avg_loss", "profit_factor",
                                         "trades_per_year", "worst_drop")):
    cols = st.columns(len(keys))
    for col, k in zip(cols, keys):
        delta = None
        if bench and k in ("growth", "sharpe") and bench.get(k) is not None and stats.get(k) is not None:
            delta = f"{stats[k] - bench[k]:+.2f} vs buy & hold" if k == "sharpe" else f"{stats[k] - bench[k]:+.1%} vs buy & hold"
        col.metric(METRICS[k][0], fmt(k, stats.get(k)), delta, help=METRICS[k][1])


def equity_chart(lines, exam_starts=None, height=380):
    """lines: list of (name, daily returns, color, dashed)."""
    fig = go.Figure()
    for name, daily, color, dashed in lines:
        eq = 10_000 * (1 + daily).cumprod()
        fig.add_trace(go.Scatter(x=eq.index, y=eq, name=name,
                                 line=dict(color=color, width=2, dash="dot" if dashed else None)))
    if exam_starts:
        fig.add_vrect(x0=pd.Timestamp(exam_starts), x1=max(d.index[-1] for _, d, _, _ in lines), fillcolor=BENCHMARK, opacity=0.08,
                      line_width=0, annotation_text="exam", annotation_position="top left")
    fig.update_layout(height=height, hovermode="x unified", margin=dict(l=0, r=0, t=10, b=0),
                      yaxis_title="$10,000 grows to", legend=dict(orientation="h", y=1.1))
    st.plotly_chart(fig, width="stretch")


def coach(status=None):
    key = secret("ANTHROPIC_API_KEY")
    if not key:
        st.error("Add ANTHROPIC_API_KEY to the app's secrets to chat with Claude.")
        st.stop()
    icons = {"tool": ":material/science:", "saved": ":material/save:", "prize": ":material/emoji_events:",
             "declined": ":material/block:", "lesson": ":material/school:", "thinking": ":material/chat:"}

    def on_event(kind, text):
        if status is not None:
            status.write(f"{icons.get(kind, '')} {text}")

    return Coach(key, secret("CLAUDE_MODEL", "claude-opus-5-5"), book(), load_days, on_event)


def chat(key, strategy_id=None, quick=()):
    """Chat panel. `quick` is a list of (button label, message) shortcuts."""
    for role, text in transcript(book().chat(key)):
        if role == "tool":
            st.caption(f":material/build: Claude used: {text}")
        else:
            with st.chat_message(role):
                st.markdown(text)
    message = None
    if quick:
        for col, (label, text) in zip(st.columns(len(quick)), quick):
            if col.button(label, key=f"{key}-{label}", width="stretch"):
                message = text
    typed = st.chat_input("Message Claude", key=f"chat-{key}")
    message = typed or message
    if message:
        need_alpaca()
        with st.chat_message("user"):
            st.markdown(message)
        with st.status("Claude is working on it...", expanded=True) as status:
            reply = coach(status).talk(key, message, strategy_id)
            status.update(label="Done", state="complete", expanded=False)
        with st.chat_message("assistant"):
            st.markdown(reply)
        st.rerun()
