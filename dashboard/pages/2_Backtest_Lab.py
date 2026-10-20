"""Backtest lab: daily strategies vs buy-and-hold SPY, on up to 30 years of prices."""
from datetime import date

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import BENCHMARK, COLORS, require_password, secret

from mackie import backtest as bt
from mackie import history

st.set_page_config(page_title="Backtest lab", layout="wide")
require_password()
st.title("Backtest lab")
st.caption("Each strategy decides at the close and trades the next day, paying a cost on every change. "
           "Prices are daily and dividend-adjusted. Past results don't predict future ones.")

SOURCES = {"Yahoo (back to 1993)": "yahoo", "Alpaca (since 2016)": "alpaca"}


@st.cache_data(ttl=12 * 3600, show_spinner="Downloading prices...")
def load_closes(source):
    if source == "yahoo":
        return history.yahoo_closes(bt.TICKERS)
    return history.alpaca_closes(secret("ALPACA_API_KEY"), secret("ALPACA_SECRET_KEY"), bt.TICKERS)


with st.form("settings"):
    c1, c2, c3 = st.columns(3)
    source = SOURCES[c1.selectbox("Price data", list(SOURCES))]
    cost = c2.slider("Trading cost per side (%)", 0.0, 0.5, 0.05, 0.01) / 100
    split = c3.date_input("Split date (in-sample / out-of-sample)", value=date(2016, 1, 1),
                          min_value=date(1995, 1, 1), max_value=date.today())
    chosen = st.multiselect("Strategies", list(bt.STRATEGIES), default=list(bt.STRATEGIES))
    values = {}
    cols = st.columns(len(bt.STRATEGIES) - 1)
    for col, (name, strat) in zip(cols, [(n, s) for n, s in bt.STRATEGIES.items() if s.params]):
        with col.expander(name, expanded=True):
            st.caption(strat.about)
            values[name] = {k: st.slider(p.label, p.low, p.high, p.default, p.step, key=f"{name}-{k}")
                            for k, p in strat.params.items()}
    st.form_submit_button("Run backtest", type="primary")

if source == "alpaca" and not (secret("ALPACA_API_KEY") and secret("ALPACA_SECRET_KEY")):
    st.error("Add ALPACA_API_KEY and ALPACA_SECRET_KEY to the app's secrets, or pick Yahoo.")
    st.stop()
try:
    close = load_closes(source)
except Exception as e:
    st.error(f"Couldn't download prices: {e}")
    st.stop()
if not chosen:
    st.info("Pick at least one strategy.")
    st.stop()

# Score every strategy over the same dates: from when all their ETFs exist, plus a year to warm up 12-month rules
needed = sorted({t for n in chosen for t in bt.STRATEGIES[n].tickers})
score_from = history.first_full_date(close, needed) + pd.Timedelta(days=380)
late = {t: history.first_full_date(close, [t]) for t in needed}
latest = max(late, key=late.get)
st.caption(f"Scoring from {score_from:%b %Y}, a year after the last ETF these strategies need starts trading "
           f"({latest}, {late[latest]:%b %Y}). Untick strategies to go further back.")

results = {}
for name in chosen:
    strat = bt.STRATEGIES[name]
    params = values.get(name, {})
    label = strat.label(name, **params)
    results[label] = bt.backtest(strat.run(close, **params).fillna(0.0), close, cost)

fmt = {"Growth per year": "{:.1%}", "Volatility": "{:.1%}", "Sharpe": "{:.2f}", "Worst drop": "{:.1%}",
       "Time invested": "{:.0%}", "Trades per year": "{:.1f}", "$10k becomes": "${:,.0f}"}
split = max(pd.Timestamp(split), score_from + pd.Timedelta(days=365))


def table(start, end=None):
    return pd.DataFrame({n: bt.scorecard(net, held, start, end) for n, (net, held) in results.items()}).T.style.format(fmt)


st.subheader(f"Scoreboard: {score_from:%b %Y} to today")
st.dataframe(table(score_from), width="stretch")
c1, c2 = st.columns(2)
with c1:
    st.markdown(f"**In-sample:** {score_from:%b %Y} to {split:%b %Y}")
    st.dataframe(table(score_from, split - pd.Timedelta(days=1)), width="stretch")
with c2:
    st.markdown(f"**Out-of-sample:** {split:%b %Y} to today")
    st.dataframe(table(split), width="stretch")
st.caption("Read each row against Buy & hold SPY: higher Sharpe, smaller worst drop, and it should hold up out-of-sample.")

MAX_EXPOSURE = 3.0  # the most a 3x ETF or a margin account would allow

# Same risk as SPY: scale each strategy to SPY's in-sample volatility, borrowing or holding cash at SHY's return
spy_net = bt.backtest(bt.buy_and_hold(close), close, 0.0)[0].loc[score_from:]
spy_vol = spy_net.loc[:split].std() * (252 ** 0.5)
cash = close["SHY"].pct_change()
rows = {}
for label, (net, held) in results.items():
    scaled, k = bt.match_volatility(net.loc[score_from:], spy_vol, cash, end=split, max_k=MAX_EXPOSURE)
    card = bt.scorecard(scaled, held.loc[score_from:] * k)
    rows[label] = {"Exposure (x)": k, "Growth per year": card["Growth per year"], "Worst drop": card["Worst drop"],
                   "$10k becomes": card["$10k becomes"]}
st.subheader("At the same risk as SPY")
st.dataframe(pd.DataFrame(rows).T.style.format({"Exposure (x)": "{:.2f}", **fmt}), width="stretch")
st.caption("An estimate: each strategy is scaled up or down until its in-sample swings match SPY's. Above 1x means "
           "borrowing, charged here at the short-term Treasury rate (SHY); a real broker charges more, and in "
           "practice it means margin or leveraged ETFs. This is how a lower-return, lower-risk strategy can still beat SPY.")

st.subheader("Growth of $10,000")
growth, drawdown = go.Figure(), go.Figure()
color_iter = iter(COLORS)
for label, (net, _) in results.items():
    equity = 10_000 * (1 + net.loc[score_from:]).cumprod()
    is_bench = label.startswith("Buy")
    color = BENCHMARK if is_bench else next(color_iter)
    dash = "dot" if is_bench else None
    growth.add_trace(go.Scatter(x=equity.index, y=equity, name=label, line=dict(color=color, width=2, dash=dash)))
    drawdown.add_trace(go.Scatter(x=equity.index, y=equity / equity.cummax() - 1, name=label, showlegend=False,
                                  line=dict(color=color, width=1.5, dash=dash)))
for f in (growth, drawdown):
    f.add_vline(x=split, line_dash="dash", line_color=BENCHMARK, line_width=1)
    f.update_layout(hovermode="x unified", margin=dict(l=0, r=0, t=10, b=0))
growth.update_layout(height=420, yaxis_type="log", yaxis_title="Account value ($, log scale)", legend=dict(orientation="h", y=1.08))
drawdown.update_layout(height=220, yaxis_tickformat=".0%", yaxis_title="Drop from peak")
st.plotly_chart(growth, width="stretch")
st.plotly_chart(drawdown, width="stretch")
