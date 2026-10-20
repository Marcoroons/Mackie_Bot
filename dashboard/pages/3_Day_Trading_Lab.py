"""Day-trading lab: intraday rules on 5-minute Alpaca bars, one trade per symbol per day, flat before the close."""
from datetime import datetime, timedelta, timezone

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import BENCHMARK, COLORS, require_password, secret

from mackie import intraday_backtest as ib

st.set_page_config(page_title="Day-trading lab", layout="wide")
require_password()
st.title("Day-trading lab")
st.caption("Each rule enters on the bar after its signal, checks the stop before the target on every bar, and sells "
           "anything still open at 15:50 ET. Each symbol gets an equal share of the account. Past results don't predict future ones.")

SYMBOLS = ["SPY", "QQQ", "IWM", "DIA"]


@st.cache_data(ttl=12 * 3600, show_spinner="Downloading 5-minute bars from Alpaca (a few years takes a minute)...")
def load_bars(symbols, years):
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical.stock import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    client = StockHistoricalDataClient(secret("ALPACA_API_KEY"), secret("ALPACA_SECRET_KEY"))
    end = datetime.now(timezone.utc) - timedelta(minutes=16)
    df = client.get_stock_bars(StockBarsRequest(symbol_or_symbols=list(symbols), timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                                                start=end - timedelta(days=365 * years), end=end,
                                                adjustment="all", feed=DataFeed.SIP)).df
    out = {}
    for s in symbols:
        if s in df.index.get_level_values("symbol"):
            bars = df.xs(s, level="symbol")
            bars.index = bars.index.tz_convert("America/New_York")
            out[s] = bars
    return out


if not (secret("ALPACA_API_KEY") and secret("ALPACA_SECRET_KEY")):
    st.error("Add ALPACA_API_KEY and ALPACA_SECRET_KEY to the app's secrets.")
    st.stop()

with st.form("settings"):
    c1, c2, c3 = st.columns(3)
    symbols = c1.multiselect("Symbols", SYMBOLS, default=["QQQ", "IWM", "DIA"])
    years = c2.slider("Years of history (Alpaca has minute data from 2016)", 1, 10, 2)
    cost = c3.slider("Cost per side incl. slippage (%)", 0.0, 0.2, 0.03, 0.01) / 100
    values = {}
    for col, (name, rule) in zip(st.columns(len(ib.RULES)), ib.RULES.items()):
        with col.expander(name, expanded=True):
            st.caption(rule.about)
            values[name] = {k: st.slider(label, low, high, default, step, key=f"{name}-{k}")
                            for k, (label, default, low, high, step) in rule.params.items()}
    st.form_submit_button("Run backtest", type="primary")

if not symbols:
    st.info("Pick at least one symbol.")
    st.stop()
try:
    bars = load_bars(tuple(symbols), years)
except Exception as e:
    st.error(f"Couldn't download bars from Alpaca: {e}")
    st.stop()


@st.cache_data(show_spinner="Running the rules...")
def run_all(symbols, years, cost, values_key):
    params = dict(values_key)
    daily, trades = {}, []
    for name, rule in ib.RULES.items():
        per_symbol = []
        for s in symbols:
            d, t = ib.run(bars[s], rule.fn, cost=cost, **dict(params[name]))
            per_symbol.append(d)
            if not t.empty:
                trades.append(t.assign(rule=name, symbol=s))
        daily[name] = pd.concat(per_symbol, axis=1).fillna(0.0).mean(axis=1)
    hold = pd.concat([ib.hold_returns(bars[s]) for s in symbols], axis=1).fillna(0.0).mean(axis=1)
    return daily, hold, (pd.concat(trades) if trades else pd.DataFrame())


key = tuple((n, tuple(sorted(v.items()))) for n, v in values.items())
daily, hold, trades = run_all(tuple(s for s in symbols if s in bars), years, cost, key)

fmt = {"Growth per year": "{:.1%}", "Sharpe": "{:.2f}", "Worst drop": "{:.1%}", "$10k becomes": "${:,.0f}",
       "Trades per year": "{:.0f}", "Win rate": "{:.0%}", "Average trade": "{:.3%}"}
rows = {"Buy & hold (same symbols)": ib.stats(hold)}
for name, d in daily.items():
    t = trades[trades["rule"] == name] if not trades.empty else pd.DataFrame(columns=["return"])
    rows[f"{name} ({', '.join(str(v) for v in values[name].values())})"] = ib.stats(d, t)
st.subheader(f"Scoreboard: last {years} year{'s' if years > 1 else ''}, {', '.join(symbols)}")
st.dataframe(pd.DataFrame(rows).T.style.format(fmt, na_rep="-"), width="stretch")
st.caption("A day trader is out of the market overnight, so compare Sharpe and worst drop as well as growth. "
           "With real money, US accounts under $25,000 are limited to 3 day trades per 5 business days.")

fig = go.Figure()
equity = 10_000 * (1 + hold).cumprod()
fig.add_trace(go.Scatter(x=equity.index, y=equity, name="Buy & hold", line=dict(color=BENCHMARK, width=2, dash="dot")))
for color, (name, d) in zip(COLORS, daily.items()):
    equity = 10_000 * (1 + d).cumprod()
    fig.add_trace(go.Scatter(x=equity.index, y=equity, name=name, line=dict(color=color, width=2)))
fig.update_layout(height=420, hovermode="x unified", margin=dict(l=0, r=0, t=10, b=0), yaxis_title="Account value ($)",
                  legend=dict(orientation="h", y=1.08))
st.plotly_chart(fig, width="stretch")

if not trades.empty:
    st.subheader("Trades")
    rule = st.selectbox("Rule", list(ib.RULES))
    shown = trades[trades["rule"] == rule].sort_values("entry_time", ascending=False)
    st.dataframe(shown[["symbol", "entry_time", "entry", "exit_time", "exit", "exit_reason", "return"]]
                 .style.format({"entry": "{:.2f}", "exit": "{:.2f}", "return": "{:+.2%}"}), width="stretch", hide_index=True)
