# Mackie_Bot
Training a LLM on market news and backtesting strategies in various markets

Three paper-trading bots run on GitHub Actions, save everything to Supabase, and show up on a Streamlit dashboard.

| Bot | Trades | Rule | How often |
| --- | --- | --- | --- |
| Minute trader | QQQ, IWM, DIA | Opening range breakout: buy a break above the first 15 minutes' high, stop at its low, target 2x the risk, flat by 15:50 ET | Every 10 minutes |
| Weekly trader | SPY, EFA, AGG, SHY | Dual momentum: hold whichever of SPY or EFA rose more over 12 months if it beat SHY, otherwise AGG | Once a week (first run after 10:00 ET) |
| News trader | AAPL, MSFT, NVDA, AMZN, GOOGL, META, TSLA, JPM, AMD, NFLX | Claude scores each Benzinga headline; buys strong, material, positive news with a 3% stop and 6% target; exits after 3 trading days or on strongly negative news | Every 10 minutes |

Every buy passes the risk limits in `mackie/risk.py`: 1% of the bot's budget at risk per trade, 20% max per stock, new buys stop for the day after a 2% daily loss and stop entirely after a 15% drop from peak, no shorting or leverage. Each bot gets a fixed share of the account (30% / 40% / 30%).

Not financial advice. This trades a paper account; nothing here should touch real money until the paper results justify it.

## Keys you need

| Key | Where to get it | Goes in |
| --- | --- | --- |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | [alpaca.markets](https://alpaca.markets) > Paper Trading > API Keys | GitHub secrets and Streamlit secrets |
| `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` | Supabase > Project Settings > API (use the `service_role` key) | GitHub secrets and Streamlit secrets |
| `ANTHROPIC_API_KEY` | [console.anthropic.com](https://console.anthropic.com) > API Keys | GitHub secrets and Streamlit secrets (for the day trading chat) |
| `DASHBOARD_PASSWORD` | Make one up | Streamlit secrets only |
| `ALPACA_CRYPTO_API_KEY`, `ALPACA_CRYPTO_SECRET_KEY` (optional) | A real Alpaca crypto account for the crypto desk. Without them it uses Mackie's own simulated paper account | Railway |
| `TELEGRAM_BOT_TOKEN` (optional) | @BotFather in Telegram | Railway |

Alpaca's free plan covers price data and news, so no separate news or price API is needed. The news bot uses `claude-opus-5-5` by default; set a `CLAUDE_MODEL` environment variable to change it.

## Setup

1. **Supabase:** create a project, open SQL Editor, paste all of [`sql/schema.sql`](sql/schema.sql), and run it.
2. **GitHub secrets:** in this repo, Settings > Secrets and variables > Actions > New repository secret. Add the five keys from the table above.
3. **First run:** Actions tab > Trading tick > Run workflow (tick "Rebalance the weekly bot now" if you want it to buy straight away). The bots only trade while the US market is open; outside market hours a run just records a snapshot.
4. **Dashboard:** on [share.streamlit.io](https://share.streamlit.io), create an app from this repo with main file `dashboard/Overview.py`, then paste the keys into the app's Secrets (format in [`.streamlit/secrets.toml.example`](.streamlit/secrets.toml.example)).

**Backtesting the news trader:** it needs past headlines scored by Claude. If you set up Supabase before this was added, run `sql/schema.sql` again (it only adds what's missing). Then Actions > Backfill news scores > Run workflow. Each headline is one Claude call, roughly a cent with the default model, so the default run of 500 headlines costs about $5. Headlines from before the model's training cutoff may be scored with hindsight, so the page can show only the period after it.

**Claude strategy research:** every night (and whenever you run Actions > Strategy research), Claude reads the results so far and proposes new ETF strategies built from tested pieces: trend, momentum (long the leaders, short the laggards), dip-buying, breakouts, a market filter, volatility targeting, leverage up to 3x and shorting. Each one is backtested with trading costs, margin interest and borrow fees. Claude sees full results for 1995-2012, only a summary for 2013-2019, and never 2020 to today. Code, not Claude, decides what gets promoted: it must beat SPY's Sharpe in 2013-2019, pass a deflated-Sharpe test that counts every strategy tried, survive its settings being nudged 20% either way, and then beat SPY once on 2020 to today. One round is one Claude call. Options aren't in the loop yet: Alpaca's free options history only starts in 2024.

To pause all trading without changing code, add a repository variable `TRADING_ENABLED` = `false` (Settings > Secrets and variables > Actions > Variables).

## The web app (Railway + Vercel)

The app in `web/` (Home, Strategies, Lab, Activity, Settings) talks to an API that runs on Railway next to the bots. Vercel only serves the pages.

1. **Railway:** New Project > Deploy from GitHub repo > Mackie_Bot. It reads `railway.json` and starts `uvicorn mackie.web.api:app`, which runs the API and the always-on bot worker in one service.
2. In the service's Variables tab, add `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `ANTHROPIC_API_KEY` and `DASHBOARD_PASSWORD` (the app's login). Optional: `RUN_WORKER` = `false` runs the API without the bots.
3. Settings > Networking > Generate Domain. Check `https://<that domain>/api/health` shows `{"ok":true,...}`.
4. Put that domain into [`web/vercel.json`](web/vercel.json) (it points at `mackiebot-production.up.railway.app` now) and commit it if it changes.
5. **Vercel:** Add New > Project > import Mackie_Bot, set **Root Directory** to `web`, framework "Other", no build command. Deploy and log in with `DASHBOARD_PASSWORD`.
6. Run `sql/schema.sql` in Supabase again (it adds the newer tables and skips what exists).

Vercel forwards `/api/...` to Railway, so the browser only ever talks to one address. The Settings page's trading switch and risk limits are saved in Supabase and win over the `TRADING_ENABLED` variable; real money stays a Railway variable (`ALPACA_PAPER`) on purpose.

To try it locally: `uvicorn mackie.web.api:app --port 8000`, then serve `web/` and point it at that port (or open it through any static server with an `/api` proxy).

What the worker does:
- **Market open:** runs the three bots every 60 seconds (`TICK_SECONDS` changes this).
- **Market closed:** records an account snapshot every 30 minutes.
- **Every night after 06:00 UTC** (`RESEARCH_HOUR_UTC`): one Claude research round, then saves fresh backtest results for the dashboards.

While the worker is running, GitHub's scheduled runs see its heartbeat and skip themselves, so nothing trades twice. If the worker stops, GitHub takes over again within 10 minutes.

## Claude as the trader

By default Claude makes the trading decisions (Settings > Who trades: Claude, Share, or Code bots). It runs inside the Railway worker, so nothing else needs connecting:

- **First check of each trading day:** Claude reads its lessons, the account and the news, writes the day's plan, and acts on it.
- **Every 20 minutes while the market is open** (`AGENT_EVERY_MINUTES`): it looks again and trades only with a reason. It can look up prices and today's chart, read news, see the day's biggest movers, go long or short, and close positions. Every trade has a stop and a target placed at Alpaca, so it's protected between checks. Day trades are sold by the code at 15:50 ET.
- **After the close:** it reviews the day and saves lessons it reads the next morning.

Claude sizes each trade itself, inside a safety net in `mackie/risk.py` (`AgentGuard`) that it can't change: a cap per position, a cap on the loss per trade at the stop, a cap on total invested (100% by default; up to 200% uses margin), a daily trade limit, the daily loss and drawdown stops, no stocks under $5, and shorts only when easy to borrow. A daily spend cap (`AGENT_DAILY_SPEND`, $5 by default) stops Claude calling the API once it has cost that much today. All of these are on the Settings page. The Claude page shows its plan, every decision with its reasons, open positions, lessons and the cost.

**Claude trades straight away (default).** When Claude sees a setup it places the trade at once, so you don't lose the entry, and sends you the full report on Telegram: the strategy, why now, what it expects, what you'd lose at the stop, and when it would exit early. If you'd rather approve each trade first, set Settings > Claude's trades to "Claude asks you before each new trade". Proposals then wait on the Claude page (and come to Telegram with Approve and Decline buttons) for 30 minutes (`PROPOSAL_MINUTES`); day trades expire at 15:40 ET. Closing a trade and the automatic stops never wait.

**Talk to Claude and the playbook.** The "Talk to Claude" chat on the Claude page (the same conversation as on Telegram) is where you discuss strategies with Claude. It can look up prices and news, and when you agree on a strategy it saves it to the playbook. Claude runs every strategy marked Running at each check, all at the same time, alongside its own judgement, and tags each trade with the strategy it came from. Pause or retire strategies on the Claude page or by telling Claude. Chat messages count toward the same daily Claude spend cap.

**Instructions for Claude.** The box on the Claude page ("stay out of Tesla", "be careful this week") is read at every check. Claude follows it unless it would break the safety net. Claude can also update it when you tell it to in the chat.

**Telegram.** Telegram bots are free; the only cost is Claude's API use.
1. In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot`, and pick a name. It gives you a token.
2. On Railway, add `TELEGRAM_BOT_TOKEN` (that token) and redeploy.
3. Open your new bot in Telegram and send `/start your-app-password` (your `DASHBOARD_PASSWORD`). Only that chat is listened to; everyone else is ignored.

Then just write to it like a trading partner. Commands: `/status` (account, positions, what's running), `/pause` and `/resume` (stop or allow new trades), `/check` (look at the market now), `/new` (fresh conversation). You get a message for each trade Claude opens or closes, with the report, and the daily review after the close.

**On your phone.** Open the Vercel address in Safari or Chrome and choose Add to Home Screen. Mackie then opens like an app, straight to the Claude page. Telegram (above) is the best way to get alerts. Without it, alerts can go to the free [ntfy](https://ntfy.sh) app: subscribe to a long random topic name, then add `NTFY_TOPIC` (that name) and `APP_URL` (your Vercel address) on Railway. ntfy alerts never include trade details, because anyone who knows the topic name can read them.

After updating, run `sql/schema.sql` in Supabase again: it adds the `agent_runs`, `agent_journal` and `agent_proposals` tables and a `details` column on `orders`.

## Desks and the research factory

Claude runs two desks, each with its own paper account, safety net, journal and daily spend cap. Both use `claude-sonnet-5-5` by default (`TRADER_MODEL`); the news bot and the lab keep `CLAUDE_MODEL`.

- **Stocks desk:** the main account. US stocks and ETFs in market hours, as described above.
- **Crypto desk** (`mackie/agent/crypto_desk.py`): trades crypto around the clock in a paper account. It writes a plan each UTC day, checks every hour (`CRYPTO_EVERY_MINUTES`) and reviews the day before. It is long only, because Alpaca can't short crypto, and limited to the coins in `Settings.crypto_symbols`. Alpaca can't attach a stop to a crypto order, so the worker checks every stop and target each minute. If the worker is down, nothing protects those positions until it's back. Its spend cap is `CRYPTO_DAILY_SPEND` (default $2) and its trade limit `CRYPTO_MAX_TRADES` (default 6). Turn it off with Settings > Crypto desk.

  Its account (`mackie/crypto.py`): by default a simulated paper account kept by Mackie in `bot_state` "sim_crypto", starting at $100,000. It fills at Alpaca's latest crypto trade price plus a 0.1% spread and a 0.25% fee per side. It needs only the main Alpaca keys for prices, so it works where Alpaca won't switch crypto on (Singapore, for one). To use a real Alpaca crypto account instead, add its keys as `ALPACA_CRYPTO_API_KEY` and `ALPACA_CRYPTO_SECRET_KEY`.

**Paper desk** (`mackie/paper.py`). Strategies that pass every research test run here exactly as coded, each in its own $100,000 paper book. Every night the same engine that backtested them runs them on the new day's prices, at twice the backtest's trading cost. Swing strategies need 6 months and day strategies 3 (`GRADUATE_MONTHS_SWING`, `GRADUATE_MONTHS_DAY`, or Settings), plus a minimum number of trades. Then you approve or decline them on Telegram or the Claude page; nothing graduates on its own. The approval message says whether the paper results stayed inside the range the backtest expected. A strategy whose paper drop is more than 1.5 times its worst backtest drop, or deeper than its Monte Carlo range allows (below), is retired automatically. `/pipeline` on Telegram shows how many strategies are at each stage.

**Loss limits** agreed on 2026-11-18: each trade risks at most 1% of equity (`RISK_PER_TRADE`), all new trades stop after a 7% fall from the peak (`MAX_DRAWDOWN`), and after a 2% loss in a day (`DAILY_LOSS_LIMIT`). All three can be changed in Settings.

**Research factory** (`mackie/research/factory.py`). Every night the worker sends one Message Batch (half price) asking Claude for `RESEARCH_PER_DAY` strategies (default 300, model `RESEARCH_MODEL`). The batch is requests of ten, each focused on a different family. When the batch is back, usually within the hour, the code backtests every strategy with the research loop's rules. Promoted strategies go to the paper desk (below), and you get a Telegram message.

**Day-trade research** (`mackie/research/intraday.py`). About 30% of each night's batch asks Claude for day-trade strategies instead, built from the day trading studio's pieces: an entry rule (opening-range breakout, gap fade, gap and go, VWAP reversion or trend, RSI reversion, first-hour momentum), a stop, a target, an entry window, day filters and up to 10 markets. The code backtests each one on Alpaca's 5-minute bars since 2016 with the studio's engine (entry at the next bar's open, stop checked before target, everything sold by the exit time, nothing held overnight, 0.03% per side). The same four rules decide, on their own years: training 2016-2021, validation 2022-2023 (beat SPY's Sharpe with at least 40 trades), the luck check counting only day-trade trials, the 20% nudge test, then the locked 2024+ test once. Winners join the paper desk as day strategies, which run every night on that day's 5-minute bars at twice the cost and need 3 months and 100 trades before you decide. The first night downloads about ten years of 5-minute bars for each market used, so it takes a few minutes; after that they're kept in memory for 12 hours. Day-trade near-misses are improved by Claude only, not by the code tuner.

**Improving winners, not only failures** (`mackie/research/optimise.py`). A strategy that passed every test still gets another look: weekly while it's on the paper desk and running in the bottom half of what its backtest expected (or behind SPY), and otherwise once a month. The code tunes up to 5 swing winners a night on the training years, and Claude gets the most urgent ones in an "improve these winners" request with the reason for each. The benchmark for keeping a change: the new version has to pass every rule again and beat the original's validation Sharpe by 10%. Then it runs on paper beside the original, which keeps going, so you can compare the two. A version that passes but isn't 10% better is kept as "not better" and goes nowhere.

**Monte Carlo checks** (`mackie/research/montecarlo.py`). A backtest is one path through history, so the code reshuffles it 1,000 times to see how much was luck. It costs nothing in Claude spend and never touches the locked test years. As a fifth research rule, before the locked test: the validation years are cut into month-long blocks and stitched back together at random, the same way for the strategy and for SPY, and the strategy has to beat SPY's Sharpe in at least 80% of those runs. A day strategy also has to make money without its best 5% of trades, and its page shows the drop the same trades give in a bad order. On the paper desk, each strategy's backtest is reshuffled over the days it has been on paper, which gives the usual range (drawn as light dashed lines on its chart) and the chance of losing money. A paper drop deeper than the reshuffled backtest shows 99% of the time (checked after 20 days) retires it, alongside the 1.5x-worst-drop rule.

**Market stress gauge** (`mackie/market.py`). Every night the code reads SPY's daily closes and asks two things: is SPY under its 200-day average, and are its daily swings over the last 20 days at least 1.5 times their usual size over the last five years? Neither is calm, one is cautious, both is stressed. The level is on the Claude page and in every desk's context. While stressed, the stocks desk may only invest `STRESS_EXPOSURE` of its usual "most invested at once" cap. It defaults to 100% (no cut, marco's choice on 2026-11-20); set it lower in Settings to trade smaller in stressed markets. It reacts to news through prices, which move faster than any headline reader; the desks still read the headlines themselves.

**Downturn tests** (`mackie/research/downturns.py`). A sixth research rule, after Monte Carlo and before the locked test: in every past sell-off inside the years a strategy was built and tested on (for swing: 2000-02, 2008, 2011, 2015-16 and late 2018; for day trades: late 2018, the 2020 Covid crash and the 2022 bear market), it has to lose no more than SPY over the same dates. Sell-offs inside the locked years are replayed only after the locked test, for the strategy's page. Each strategy's Sharpe is also shown separately for calm days and stressed days (SPY under its 200-day average).

**Limit changes** (`mackie/limits.py`). Claude can't change a safety limit, but the desks and the desk chat can ask: `propose_limit_change` with the new value and the evidence. You get Approve / Decline buttons on Telegram and on the Claude page, and nothing changes until you approve. A declined change can't be asked for again for a week.

**Research page.** Every strategy ever tested, filterable by swing or day, passed, near-miss, improved or failed, and sortable by validation Sharpe or how far ahead of SPY it is. Open one to see its idea, rules, the score for each period (including the locked test, which only you see), its rank among strategies of its kind, where it came from and its improved versions. The paper desk cards now draw each strategy against SPY over the same days.

**Checks on the rules** (`mackie/research/checks.py`, top of the Research page). Three code-only ways to tell whether the rules throw away strategies that would have made money: a funnel of how many strategies reached and failed each rule (last 7 days and all time, swing and day); a shadow paper desk, where up to 30 strategies that failed only Monte Carlo or the sell-off test run on paper, never graduate, and get a verdict (made money? beat SPY?) after the same months as a real one, with a Telegram message when one beats SPY; and a nightly run of three well-known strategies (200-day trend on SPY, dual momentum, trend across asset classes) through every rule except the locked test. If none of those pass, the bar may be too high; if all do, too low.

**Daily report** (`mackie/report.py`). Every morning after `REPORT_HOUR_UTC` (default 12, about 7 to 8am in New York) the worker sends one Telegram message covering both desks against SPY and BTC, the trades, each desk's review, last night's research and the Claude spend. The same report sits at the top of the Claude page, and `/report` in Telegram sends it again. The code writes it, so it costs nothing.

**Optimising near-misses** (`mackie/research/optimise.py`). Every strategy tested is kept, with the rule it failed. A near-miss (validation Sharpe within 15% of SPY's, but failed a rule) is worked on two ways. First, each night before the batch, the code tunes its settings one at a time, keeping a change only if it helps on the 1995-2012 training years, and tests the best tuned version like a new strategy. Second, up to 30% of the batch asks Claude to improve specific near-misses, showing it each one's recipe, scores and why it failed. Improved versions link to the strategy they came from, count towards the luck check like everything else, and only touch the locked 2020+ test if they pass every other rule. Strategies that already failed the locked test aren't re-tuned, since that would fit them to it.

**Rerun `sql/schema.sql`** after updating: it adds a `desk` column to `agent_runs` and `agent_journal`, plus `cost` and `batch_id` to `research_rounds`.

Rough Claude cost of this setup: about $135 a month at 300 strategies a night. The stocks desk on Sonnet costs about $1.50 per trading day, the crypto desk about $1.70 a day, chat about $0.50 a day and research about $1.20 a day.

## Dashboard pages

The menu on the left has three groups: paper trading, day trading and research.

- **Account:** account value vs SPY, today's profit or loss, open positions, recent orders, and whether the last bot run worked.
- **Bots:** one tab per bot with its orders and decisions; the news tab shows every headline Claude scored and why.
- **Backtest lab:** the four daily strategies vs buy-and-hold SPY on Yahoo prices back to 1993 (or Alpaca since 2016). Every strategy has its own settings; press Run backtest to apply them. The "At the same risk as SPY" table scales each strategy to SPY's swings, which is how a safer, slower strategy can still beat SPY.
- **Bot backtests:** the minute, weekly and news bots replayed on history with their real rules, sizes and 30/40/30 split, alone and as one account, against holding SPY. The news trader needs scored headlines first (see below).
- **Research:** every strategy Claude has proposed in the nightly research loop, how it scored, and which ones beat SPY on the locked 2020-to-today years (see below).
- **Day trading overview:** every day-trading strategy side by side (growth, Sharpe, win rate, average win and loss, profit factor, exam result), their growth on one chart, and Claude's carrot points and lessons.
- **Suggest a strategy:** describe an idea in your own words. Claude builds it, backtests it over a period it suggests, and accepts it (it gets its own page) or declines it with a reason.
- **One page per strategy:** what it means and why it should work (the info buttons explain every number), results against buy & hold on the same markets, a chat with Claude to explain or tweak it bit by bit or refine it on its own, editable settings, per-market results, every trade, and every version (any change can be undone).

### How the day trading studio tests and teaches

- Strategies are built from fixed pieces in `mackie/daytrade/spec.py`: 7 entry rules (opening range breakout, gap fade, gap and go, VWAP reversion, VWAP trend, RSI reversion, first-hour momentum), longs and/or shorts, stops, targets, trailing stops, an entry time window, day filters and up to 10 markets (ETFs, sectors, big stocks, commodities and bonds).
- Each test splits its period: the first 70% is **practice**, the last 30% is the **exam**. Claude tunes on practice only; the exam runs once per saved version and the pass rules are in code (`engine.exam_verdict`).
- **Carrots:** saving a version that beats the strategy's best practice score earns the improvement as points; passing the exam earns 100 (150 if it also beats buy & hold's Sharpe); failing costs 25. Claude sees its points and the lessons it wrote down at the start of every chat, so it learns across sessions. The model itself isn't retrained.
- The chat needs `ANTHROPIC_API_KEY` in the Streamlit secrets. Each message can use up to 12 backtests.

## Things to know

- **Schedule:** GitHub runs the tick every 10 minutes and can start runs a few minutes late. For true minute-by-minute trading, run `python -m mackie loop --every 60` on an always-on machine.
- **GitHub Actions minutes:** a private repo gets 2,000 free minutes a month, and this schedule uses roughly 1,000 to 2,000. Check Settings > Billing after the first week.
- **Day-trading rule:** with real money, US accounts under $25,000 are limited to 3 day trades in 5 business days. Paper accounts aren't.
- **Run locally:** `pip install -r requirements-dev.txt`, copy `.env.example` to `.env`, then `python -m mackie tick` for the bots or `streamlit run dashboard/Overview.py` for the dashboard. `python -m pytest` runs the tests without any keys.

## Layout

```
mackie/            the bots: config, Alpaca broker, Supabase store, risk limits, strategies, Claude news scoring,
                   the daily (backtest.py) and intraday (intraday_backtest.py) backtest engines, and research/ (Claude's
                   strategy research loop)
mackie/daytrade/   day trading studio: strategy pieces, backtester, strategy book and Claude coach
mackie/agent/      Claude as the trader: its tools, schedule and journal (trader.py)
mackie/web/        the API the web app uses (FastAPI on Railway)
web/               the web app itself (plain HTML, CSS and JS on Vercel)
dashboard/         Streamlit app: Overview.py builds the menu, views/ holds the pages
sql/schema.sql     Supabase tables
.github/workflows  tick.yml (runs the bots), research.yml (nightly Claude research), backfill-news.yml (scores past
                   headlines) and ci.yml (tests)
notebooks/         the original strategy lab notebook
tests/             tests using a fake broker
```

**Sharpe above cash (2026-11-21).** Research Sharpe ratios (and SPY's, and the Monte Carlo reshuffles) are measured on the return above short-term Treasuries (SHY). Before, a strategy that left most of its money idle earned the Treasury rate with almost no swing and looked skilful. On the first night after this change the worker re-scores every swing trial once (`mackie/research/recheck.py`) and retires paper strategies that no longer beat SPY, with one message listing them.

**Strategies page.** Lists every strategy on the paper desk, explained rule by rule (`mackie/research/explain.py`): each market by name, when it buys, when it sells, how much it puts in, where idle money waits, how often it trades, and a warning when it mostly sits in cash. The Lab's day trades and the old bots are under their own tabs.
