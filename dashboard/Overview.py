"""Mackie Bot dashboard. This file builds the menu; each page lives in views/.

Run locally with:  streamlit run dashboard/Overview.py
"""
import streamlit as st
from common import require_password, store

st.set_page_config(page_title="Mackie Bot", page_icon=":chart_with_upwards_trend:", layout="wide")
require_password()

import studio  # noqa: E402  (after the password gate)
from views.daytrade_strategy import render  # noqa: E402


def strategy_page(strategy_id):
    def page():
        render(strategy_id)

    page.__name__ = f"strategy_{strategy_id}"
    return page


day_pages = []
store()  # fail early with a clear message if Supabase isn't set up
for row in studio.book().strategies():
    if row.get("status") != "active":
        continue
    page = st.Page(strategy_page(row["id"]), title=row["name"], url_path=f"strategy-{row['id']}",
                   icon=":material/candlestick_chart:")
    studio.PAGES[row["id"]] = page
    day_pages.append(page)

nav = st.navigation({
    "Paper trading": [st.Page("views/account.py", title="Account", icon=":material/monitoring:", default=True),
                      st.Page("views/bots.py", title="Bots", icon=":material/smart_toy:")],
    "Day trading": [st.Page("views/daytrade_overview.py", title="Day trading overview", icon=":material/dashboard:"),
                    st.Page("views/daytrade_coach.py", title="Suggest a strategy", icon=":material/forum:")]
                   + day_pages,
    "Research": [st.Page("views/backtest_lab.py", title="Backtest lab", icon=":material/science:"),
                 st.Page("views/bot_backtests.py", title="Bot backtests", icon=":material/history:"),
                 st.Page("views/research.py", title="Claude research", icon=":material/psychology:")],
})
nav.run()
