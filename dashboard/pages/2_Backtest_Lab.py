"""Backtest lab: the four daily strategies from the notebook, on Alpaca price history since 2016, vs buy-and-hold SPY."""
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import BENCHMARK, COLORS, require_password, secret

from mackie import backtest as bt

st.set_page_config(page_title="Backtest lab", layout="wide")
require_password()
st.title("Backtest lab")
st.caption("Each strategy decides at the close and trades the next day, paying a cost on every change. "
           "Results are on daily, dividend-adjusted prices from Alpaca. Past results don't predict future ones.")


@st.cache_data(ttl=12 * 3600)
def load_closes():
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical.stock import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    client = StockHistoricalDataClient(secret("ALPACA_API_KEY"), secret("ALPACA_SECRET_KEY"))
    end = datetime.now(timezone.utc) - timedelta(minutes=16)
    df = client.get_stock_bars(StockBarsRequest(symbol_or_symbols=bt.TICKERS, timeframe=TimeFrame.Day, start=datetime(2016, 1, 1),
                                                end=end, adjustment="all", feed=DataFeed.SIP)).df
    closes = df["close"].unstack("symbol")[bt.TICKERS].dropna()
    closes.index = closes.index.tz_convert("America/New_York").normalize().tz_localize(None)
    return closes


if not (secret("ALPACA_API_KEY") and secret("ALPACA_SECRET_KEY")):
    st.error("Add ALPACA_API_KEY and ALPACA_SECRET_KEY to the app's secrets.")
    st.stop()
close = load_closes()

with st.sidebar:
    st.header("Settings")
    cost = st.slider("Trading cost per side (%)", 0.0, 0.5, 0.05, 0.01) / 100
    trend_days = st.slider("Trend filter length (days)", 50, 300, 200, 10)
    first_scored = close.index[0] + pd.Timedelta(days=380)  # one year of warm-up for 12-month and 200-day rules
    split = st.date_input("Split date (in-sample / out-of-sample)", value=date(2022, 1, 1),
                          min_value=first_scored.date(), max_value=close.index[-1].date())
    chosen = st.multiselect("Strategies", list(bt.STRATEGIES), default=list(bt.STRATEGIES))

results = {}
for name in chosen:
    fn = bt.STRATEGIES[name]
    weights = fn(close, days=trend_days) if fn is bt.trend_filter else fn(close)
    results[name] = bt.backtest(weights, close, cost)

score_from = first_scored
fmt = {"Growth per year": "{:.1%}", "Volatility": "{:.1%}", "Sharpe": "{:.2f}", "Worst drop": "{:.1%}",
       "Time invested": "{:.0%}", "Trades per year": "{:.1f}", "$10k becomes": "${:,.0f}"}


def table(start, end=None):
    return pd.DataFrame({n: bt.scorecard(net, held, start, end) for n, (net, held) in results.items()}).T.style.format(fmt)


st.subheader(f"Scoreboard: {score_from:%b %Y} to today")
st.dataframe(table(score_from), width="stretch")
c1, c2 = st.columns(2)
with c1:
    st.markdown(f"**In-sample:** {score_from:%b %Y} to {split:%b %Y}")
    st.dataframe(table(score_from, pd.Timestamp(split) - pd.Timedelta(days=1)), width="stretch")
with c2:
    st.markdown(f"**Out-of-sample:** {split:%b %Y} to today")
    st.dataframe(table(pd.Timestamp(split)), width="stretch")
st.caption("Read each row against Buy & hold SPY: higher Sharpe, smaller worst drop, and it should hold up out-of-sample.")

st.subheader("Growth of $10,000")
growth, drawdown = go.Figure(), go.Figure()
color_iter = iter(COLORS)
for name, (net, _) in results.items():
    equity = 10_000 * (1 + net.loc[score_from:]).cumprod()
    color = BENCHMARK if name.startswith("Buy") else next(color_iter)
    dash = "dot" if name.startswith("Buy") else None
    growth.add_trace(go.Scatter(x=equity.index, y=equity, name=name, line=dict(color=color, width=2, dash=dash)))
    drawdown.add_trace(go.Scatter(x=equity.index, y=equity / equity.cummax() - 1, name=name, showlegend=False,
                                  line=dict(color=color, width=1.5, dash=dash)))
for f in (growth, drawdown):
    f.add_vline(x=pd.Timestamp(split), line_dash="dash", line_color=BENCHMARK, line_width=1)
    f.update_layout(hovermode="x unified", margin=dict(l=0, r=0, t=10, b=0))
growth.update_layout(height=420, yaxis_type="log", yaxis_title="Account value ($, log scale)", legend=dict(orientation="h", y=1.08))
drawdown.update_layout(height=220, yaxis_tickformat=".0%", yaxis_title="Drop from peak")
st.plotly_chart(growth, width="stretch")
st.plotly_chart(drawdown, width="stretch")
