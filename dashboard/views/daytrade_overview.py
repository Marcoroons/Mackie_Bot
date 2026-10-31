"""Day trading overview: every strategy side by side, their combined numbers, and Claude's carrots and lessons."""
import pandas as pd
import streamlit as st
from common import COLORS, info
from studio import PAGES, book, equity_chart, fmt, need_alpaca, report

from mackie.daytrade.spec import ENTRIES, METRICS, SCORE_EXPLAIN, DayStrategy

st.title("Day trading overview")
st.caption("Every active strategy, each tested on its own markets and dates. Open a strategy from the menu on the "
           "left to see it in detail, change it, or talk it through with Claude.")
c1, c2 = st.columns(2)
with c1:
    info("How to read this page", "\n".join([
        "- Each strategy is tested on its own markets and period, shown in the table.",
        "- **Practice** is the first 70% of that period, **exam** the last 30%, which Claude never sees while tuning.",
        "- Compare the **Sharpe ratio** more than growth: a day trader is out of the market overnight, so it should "
        "be judged on return per unit of risk.",
        "- Hover over any column title for what it means."]))
with c2:
    info("Carrot points", SCORE_EXPLAIN)

b = book()
rows = [r for r in b.strategies() if r.get("status") == "active" and r.get("spec")]
if not rows:
    st.info("No active strategies. Suggest one on the 'Suggest a strategy' page.")
    st.stop()
need_alpaca()

table, lines = [], []
for i, row in enumerate(rows):
    spec = DayStrategy.model_validate(row["spec"])
    r = report(spec, row["id"])
    if not r:
        continue
    exam = row.get("exam") or {}
    version = len(row.get("versions") or [])
    a = r["all"]
    table.append({
        "Strategy": row["name"], "Rule": ENTRIES[spec.entry].title, "Markets": ", ".join(spec.markets),
        "From": r["period"][0], "Growth per year": a.get("growth"), "Buy & hold growth": r["all_buy_hold"].get("growth"),
        "Sharpe": a.get("sharpe"), "Buy & hold Sharpe": r["all_buy_hold"].get("sharpe"), "Win rate": a.get("win_rate"),
        "Average win": a.get("avg_win"), "Average loss": a.get("avg_loss"), "Profit factor": a.get("profit_factor"),
        "Trades per year": a.get("trades_per_year"), "Worst drop": a.get("worst_drop"),
        "Exam": ("passed" if exam.get("passed") else "failed") if exam.get("version") == version else "not taken",
        "Best score": row.get("best_score")})
    lines.append((row["name"], r["daily"], COLORS[i % len(COLORS)], False))

df = pd.DataFrame(table)
st.subheader("All strategies together")
avg = {k: df[col].mean() for k, col in [("growth", "Growth per year"), ("sharpe", "Sharpe"), ("win_rate", "Win rate"),
                                         ("avg_win", "Average win"), ("avg_loss", "Average loss"),
                                         ("profit_factor", "Profit factor")]}
cols = st.columns(len(avg) + 1)
for col, (k, v) in zip(cols, avg.items()):
    col.metric(f"Average {METRICS[k][0].lower()}", fmt(k, v), help=METRICS[k][1] + " Averaged across strategies.")
cols[-1].metric("Exams passed", f"{(df['Exam'] == 'passed').sum()} of {len(df)}",
                help="Strategies whose current version passed the exam period it never saw while being tuned.")

pct, num = st.column_config.NumberColumn, st.column_config.NumberColumn
st.dataframe(df, width="stretch", hide_index=True, column_config={
    "Growth per year": pct(format="percent", help=METRICS["growth"][1]),
    "Buy & hold growth": pct(format="percent", help="Owning the same markets over the same days."),
    "Sharpe": num(format="%.2f", help=METRICS["sharpe"][1]),
    "Buy & hold Sharpe": num(format="%.2f", help="Buy & hold's return per unit of risk over the same days."),
    "Win rate": pct(format="percent", help=METRICS["win_rate"][1]),
    "Average win": pct(format="percent", help=METRICS["avg_win"][1]),
    "Average loss": pct(format="percent", help=METRICS["avg_loss"][1]),
    "Profit factor": num(format="%.2f", help=METRICS["profit_factor"][1]),
    "Trades per year": num(format="%.0f", help=METRICS["trades_per_year"][1]),
    "Worst drop": pct(format="percent", help=METRICS["worst_drop"][1]),
    "Exam": st.column_config.TextColumn(help="Whether the current version passed its exam period."),
    "Best score": num(help="Best practice score Claude has reached on this strategy."),
})

st.subheader("Growth of $10,000")
equity_chart(lines, height=420)
st.caption("Each line covers its own strategy's markets and dates.")

st.subheader("Open a strategy")
link_cols = st.columns(3)
for i, row in enumerate(rows):
    if row["id"] in PAGES:
        link_cols[i % 3].page_link(PAGES[row["id"]], label=row["name"], icon=":material/candlestick_chart:")

st.subheader("Claude's carrots")
c1, c2 = st.columns([1, 2])
c1.metric("Prize total", f"{b.prize_total():,} points", help=SCORE_EXPLAIN)
prizes = pd.DataFrame(b.prizes())
names = {r["id"]: r["name"] for r in b.strategies(include_declined=True)}
if prizes.empty:
    c2.info("No points yet. Ask Claude to refine a strategy to get it started.")
else:
    prizes["Strategy"] = prizes["strategy_id"].map(names)
    prizes["When"] = pd.to_datetime(prizes["ts"], utc=True).dt.strftime("%Y-%m-%d %H:%M")
    c2.dataframe(prizes[["When", "Strategy", "points", "reason"]].rename(columns={"points": "Points", "reason": "Why"}),
                 width="stretch", hide_index=True, height=220)
lessons = b.lessons(30)
with st.expander(f"Lessons Claude has written down ({len(lessons)})"):
    if not lessons:
        st.caption("None yet.")
    for l in lessons:
        st.markdown(f"- {l['lesson']}")
