"""Overview page: account value vs SPY, today's P&L, bot health and open positions.

Run locally with:  streamlit run dashboard/Overview.py
"""
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import BENCHMARK, BOT_NAMES, COLORS, money, pct, read, require_password

st.set_page_config(page_title="Mackie Bot", page_icon=":chart_with_upwards_trend:", layout="wide")
require_password()
st.title("Mackie Bot: paper trading")
if st.button("Refresh"):
    st.cache_data.clear()

equity = read("equity_snapshots", order="ts", desc=False, limit=20000)
if equity.empty:
    st.info("No data yet. Once the GitHub Actions tick has run during market hours, numbers appear here.")
    st.stop()

latest = equity.iloc[-1]
start = equity.iloc[0]
total_ret = latest.equity / start.equity - 1
spy_ret = (latest.spy_price / start.spy_price - 1) if pd.notna(latest.spy_price) and pd.notna(start.spy_price) else None
today_pl = latest.equity - latest.last_equity if pd.notna(latest.last_equity) else None
peak = equity.equity.max()

c1, c2, c3, c4 = st.columns(4)
c1.metric("Account value", money(latest.equity), money(today_pl) + " today" if today_pl is not None else None)
c2.metric("Return since start", pct(total_ret), f"{total_ret - spy_ret:+.2%} vs SPY" if spy_ret is not None else None)
c3.metric("SPY over same period", pct(spy_ret))
c4.metric("Drop from peak", pct(latest.equity / peak - 1), help="The bots stop opening new trades at -15%.")
st.caption(f"Last update {latest.ts.tz_convert('America/New_York'):%a %d %b %H:%M} ET")

# Account vs SPY, both indexed to 100 at the first snapshot
st.subheader("Account vs SPY (both start at 100)")
fig = go.Figure()
fig.add_trace(go.Scatter(x=equity.ts, y=100 * equity.equity / start.equity, name="Account", line=dict(color=COLORS[0], width=2)))
if equity.spy_price.notna().any():
    spy = equity.spy_price.ffill().bfill()
    fig.add_trace(go.Scatter(x=equity.ts, y=100 * spy / spy.iloc[0], name="SPY", line=dict(color=BENCHMARK, width=2, dash="dot")))
fig.update_layout(height=360, margin=dict(l=0, r=0, t=10, b=0), hovermode="x unified", legend=dict(orientation="h", y=1.08),
                  yaxis_title="Indexed value")
fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
st.plotly_chart(fig, width="stretch")

# Positions from the latest snapshot
st.subheader("Open positions")
positions = read("position_snapshots", order="ts", limit=200)
if positions.empty:
    st.write("No open positions.")
else:
    now_pos = positions[positions.ts == positions.ts.max()].copy()
    now_pos["Bot"] = now_pos.bot.map(BOT_NAMES).fillna(now_pos.bot)
    st.dataframe(
        now_pos[["Bot", "symbol", "qty", "avg_entry_price", "current_price", "market_value", "unrealized_pl"]].rename(
            columns={"symbol": "Symbol", "qty": "Shares", "avg_entry_price": "Entry", "current_price": "Price",
                     "market_value": "Value", "unrealized_pl": "Profit/loss"}),
        hide_index=True, width="stretch",
        column_config={c: st.column_config.NumberColumn(format="$%.2f") for c in ("Entry", "Price", "Value", "Profit/loss")},
    )

left, right = st.columns(2)
with left:
    st.subheader("Bot runs")
    runs = read("bot_runs", limit=30)
    if not runs.empty:
        last = runs.iloc[0]
        status = {"ok": "Last run OK", "error": "Last run had an error", "running": "Run in progress"}.get(last.status, last.status)
        st.write(f"**{status}** at {last.started_at.tz_convert('America/New_York'):%a %H:%M} ET")
        runs["When (ET)"] = runs.started_at.dt.tz_convert("America/New_York").dt.strftime("%a %d %b %H:%M")
        st.dataframe(runs[["When (ET)", "status", "message"]].rename(columns={"status": "Status", "message": "Notes"}),
                     hide_index=True, width="stretch", height=300)
with right:
    st.subheader("Recent orders")
    orders = read("orders", order="submitted_at", limit=30)
    if orders.empty:
        st.write("No orders yet.")
    else:
        orders["When (ET)"] = orders.submitted_at.dt.tz_convert("America/New_York").dt.strftime("%a %d %b %H:%M")
        orders["Bot"] = orders.bot.map(BOT_NAMES).fillna(orders.bot)
        st.dataframe(orders[["When (ET)", "Bot", "symbol", "side", "qty", "notional", "status", "reason"]].rename(
            columns={"symbol": "Symbol", "side": "Side", "qty": "Shares", "notional": "Dollars", "status": "Status", "reason": "Why"}),
            hide_index=True, width="stretch", height=300)
