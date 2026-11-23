# Mackie_Bot
Training a LLM on market news and backtesting strategies in various markets

Claude trades an Alpaca paper account from an always-on Railway worker, inside a safety net in the code it can't change. Every night Claude designs hundreds of strategies, the code backtests every one, and the few that pass every test run on a paper desk exactly as coded until you approve or decline them. Everything is saved to Supabase and shown in a web app on Vercel; Telegram carries the alerts and a chat with Claude.

The three old code bots (minute opening-range trader, weekly rotation, news reader), their Streamlit dashboard and the manual day-trading Lab were removed in November 2026; the research strategies replaced them. The crypto desk is parked (see Desks below).

Not financial advice. This trades a paper account; nothing here should touch real money until the paper results justify it.

## Keys you need

| Key | Where to get it | Goes in |
| --- | --- | --- |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | [alpaca.markets](https://alpaca.markets) > Paper Trading > API Keys | Railway (and GitHub secrets for the research workflow) |
| `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` | Supabase > Project Settings > API (use the `service_role` key) | Railway (and GitHub secrets) |
| `ANTHROPIC_API_KEY` | [console.anthropic.com](https://console.anthropic.com) > API Keys | Railway (and GitHub secrets) |
| `DASHBOARD_PASSWORD` | Make one up | Railway (the web app's login) |
| `SUPABASE_DB_URL` (recommended) | Supabase > Project Settings > Database > Connection string (URI, with your database password filled in) | Railway. Lets the worker apply `sql/schema.sql` by itself |
| `TELEGRAM_BOT_TOKEN` | @BotFather in Telegram | Railway, and GitHub secrets (so the hourly watchdog can message you) |

Alpaca's free plan covers price data and news, so no separate news or price API is needed.

## Setup

1. **Supabase:** create a project, open SQL Editor, paste all of [`sql/schema.sql`](sql/schema.sql), and run it.
2. **Railway and Vercel:** see "The web app" below. The Railway service runs the worker, the API and the Telegram bot.
3. **GitHub secrets:** Settings > Secrets and variables > Actions. Add `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` and `TELEGRAM_BOT_TOKEN` for the hourly watchdog (see **Watchdog** below), which tells you when the worker, research or a deploy has gone quiet. Add the Alpaca and Anthropic keys too if you want the manual research workflow to work when the worker is down.

**Claude strategy research:** every night (and whenever you run Actions > Strategy research), Claude reads the results so far and proposes new ETF strategies built from tested pieces: trend, momentum (long the leaders, short the laggards), dip-buying, breakouts, a market filter, volatility targeting, leverage up to 3x and shorting. Each one is backtested with trading costs, margin interest and borrow fees. Claude sees full results for 1995-2012, only a summary for 2013-2019, and never 2020 to today. Code, not Claude, decides what gets promoted (see **Research rules** below): it must beat SPY's Sharpe in 2013-2019, earn real money above cash, hold up out of sample, make money most years, have few settings, still earn at a size that fits prop-firm loss limits, pass a deflated-Sharpe test that counts every strategy tried, survive its settings being nudged 20% either way and double trading costs, pass the Monte Carlo and sell-off tests, and then beat SPY once on 2020 to today. One round is one Claude call. Options aren't in the loop yet: Alpaca's free options history only starts in 2024.

To pause all trading without changing code, set `TRADING_ENABLED` = `false` on Railway, or use Settings > Trading in the app (or `/pause` on Telegram).

## The web app (Railway + Vercel)

The app in `web/` (Home, Claude, Research, Strategies, Activity, Settings) talks to an API that runs on Railway next to the worker. Vercel only serves the pages.

1. **Railway:** New Project > Deploy from GitHub repo > Mackie_Bot. It reads `railway.json` and starts `uvicorn mackie.web.api:app`, which runs the API and the always-on worker in one service.
2. In the service's Variables tab, add `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `ANTHROPIC_API_KEY` and `DASHBOARD_PASSWORD` (the app's login). Optional: `RUN_WORKER` = `false` runs the API without the worker.
3. Settings > Networking > Generate Domain. Check `https://<that domain>/api/health` shows `{"ok":true,...}`.
4. Put that domain into [`web/vercel.json`](web/vercel.json) (it points at `mackiebot-production.up.railway.app` now) and commit it if it changes.
5. **Vercel:** Add New > Project > import Mackie_Bot, set **Root Directory** to `web`, framework "Other", no build command. Deploy and log in with `DASHBOARD_PASSWORD`.
6. Run `sql/schema.sql` in Supabase again (it adds the newer tables and skips what exists).

Vercel forwards `/api/...` to Railway, so the browser only ever talks to one address. The Settings page's trading switch and risk limits are saved in Supabase and win over the `TRADING_ENABLED` variable; real money stays a Railway variable (`ALPACA_PAPER`) on purpose.

To try it locally: `uvicorn mackie.web.api:app --port 8000`, then serve `web/` and point it at that port (or open it through any static server with an `/api` proxy).

What the worker does:
- **Market open:** records an account snapshot (equity, SPY and positions, for the home page and the daily report) every 60 seconds (`TICK_SECONDS` changes this), and runs Claude's checks (below).
- **Market closed:** records an account snapshot every 30 minutes.
- **Every night after 06:00 UTC** (`RESEARCH_HOUR_UTC`), while the market is closed: scores the paper desk, works out the approved strategies' allocation, tunes near-misses, updates the Claude desk scoreboard and sends the research factory's batch (below).
- **First check after the open:** the approved swing strategies' daily rebalance (below).
- **Every hour:** the watchdog (below) looks for things that have gone quiet.

While the worker is running, a manually started GitHub research run sees its heartbeat and skips itself.

## Claude as the trader

By default Claude makes the trading decisions (Settings > Who trades: Claude trades the whole account, Share trades 60% and keeps the rest in cash, Overseer makes no trades but still talks to you). It runs inside the Railway worker, so nothing else needs connecting:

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

Then just write to it like a trading partner. The desk chat can see research too: it looks up what has been tested and what passed (`research_status`), lists its own trades with profit and loss (`my_trades`), and sends an idea you agree on to tonight's research batch (`send_to_research`). Playbook strategies agreed in the chat are judgement rules; they are only backtested once sent to research.

 Commands: `/status` (account, positions, the 3-month test, what's running), `/report` (the latest daily report), `/pipeline` (strategies at each stage), `/pause` and `/resume` (stop or allow new trades), `/check` (look at the market now), `/idea <text>` (a strategy idea for tonight's research), `/new` (fresh conversation). You get a message for each trade Claude opens or closes, with the report, and the daily review after the close.

**On your phone.** Open the Vercel address in Safari or Chrome and choose Add to Home Screen. Mackie then opens like an app, straight to the Claude page. Telegram (above) is the best way to get alerts. Without it, alerts can go to the free [ntfy](https://ntfy.sh) app: subscribe to a long random topic name, then add `NTFY_TOPIC` (that name) and `APP_URL` (your Vercel address) on Railway. ntfy alerts never include trade details, because anyone who knows the topic name can read them.

After updating, run `sql/schema.sql` in Supabase again: it adds the `agent_runs`, `agent_journal` and `agent_proposals` tables and a `details` column on `orders`.

## Desks and the research factory

Claude runs one desk with its own paper account, safety net, journal and daily spend cap, on the `TRADER_MODEL` model (the one-off `python -m mackie research` round uses `CLAUDE_MODEL`).

- **Stocks desk:** the main account. US stocks and ETFs in market hours, as described above.
- **Crypto desk** (`mackie/agent/crypto_desk.py`), **parked:** Alpaca crypto is blocked in Singapore, so it only ever traded a simulation; the code is kept but it's off by default (`CRYPTO_DESK`), the worker doesn't run it, and it no longer shows in the app or on Telegram. What follows describes it as it was. It traded crypto around the clock in a paper account. It writes a plan each UTC day, checks every hour (`CRYPTO_EVERY_MINUTES`) and reviews the day before. It is long only, because Alpaca can't short crypto, and limited to the coins in `Settings.crypto_symbols`. Alpaca can't attach a stop to a crypto order, so the worker checks every stop and target each minute. If the worker is down, nothing protects those positions until it's back. Its spend cap is `CRYPTO_DAILY_SPEND` (default $2) and its trade limit `CRYPTO_MAX_TRADES` (default 6).

  Its account (`mackie/crypto.py`): by default a simulated paper account kept by Mackie in `bot_state` "sim_crypto", starting at $100,000. It fills at Alpaca's latest crypto trade price plus a 0.1% spread and a 0.25% fee per side. It needs only the main Alpaca keys for prices, so it works where Alpaca won't switch crypto on (Singapore, for one). To use a real Alpaca crypto account instead, add its keys as `ALPACA_CRYPTO_API_KEY` and `ALPACA_CRYPTO_SECRET_KEY`.

**Paper desk** (`mackie/paper.py`). Strategies that pass every research test run here exactly as coded, each in its own $100,000 paper book. Every night the same engine that backtested them runs them on the new day's prices, at twice the backtest's trading cost. Swing strategies need 2 months (lowered from 6 on 2026-11-21, at marco's request; the worker lowered a saved 6 once) and day strategies 3 (`GRADUATE_MONTHS_SWING`, `GRADUATE_MONTHS_DAY`, or Settings), plus a minimum number of trades. Then you approve or decline them on Telegram or the Claude page; nothing graduates on its own. The approval message says whether the paper results stayed inside the range the backtest expected. A strategy whose paper drop is more than 1.5 times its worst backtest drop, or deeper than its Monte Carlo range allows (below), is retired automatically. `/pipeline` on Telegram shows how many strategies are at each stage.

**Approved strategies trade the account** (`mackie/executor.py`). Approving a swing strategy now means it trades the Alpaca paper account for real, in a strategy sleeve kept apart from the Claude desk's trades:
- **Once a day**, at the first worker check after the open, each approved swing strategy's target weights come from the same `engine.weights()` its backtest and paper book use, on the closes up to yesterday (the backtest decides at a close and holds from the next day; weekly and monthly strategies keep last period's weights until a new period starts). Weights times the strategy's allocation times the sleeve's equity give dollars per symbol; all strategies are netted per symbol and compared with what the sleeve holds, and a market order goes for each difference of at least $100 and 0.5% of the sleeve (whole shares; a flip from long to short goes as two orders).
- **Stops:** nothing is sent while trading is off (Settings, `/pause`, `TRADING_ENABLED`). After the daily loss stop or the 7% drawdown stop (on the whole account) only orders that shrink a position go. While the market gauge says stressed, the sleeve's total invested is capped like the desk's (`STRESS_EXPOSURE`). New shorts need an easy-to-borrow stock, and a symbol the Claude desk holds the other way round is skipped. The one-position cap (`MAX_POSITION_PCT`) is not applied: these are ETF allocations the strategy was tested with, often 100% in one fund.
- **The ledger** (bot_state `strategy_book`): the sleeve's share, money moved in, cash, shares per symbol, which strategies own them, each strategy's profit, a daily mark and the last 60 rebalances. Orders are tagged `strat-<paper ids>-...` and saved in `orders` (bot `strategies`) with the decision price, the backtest's price (yesterday's close) and, once Alpaca reports it, the fill price. The Strategies page and the home page show each strategy's fills vs backtest (average slippage in basis points).
- **The Claude desk stays off the sleeve:** it sees the account minus the sleeve's shares, can't open a trade in a symbol the sleeve holds, closes only its own shares there (it cancels only its own stop and target), and its budget and total-invested cap apply to its own share of the account.
- **`strategy_share`** (Settings > Research and paper, `STRATEGY_SHARE`, default 50%): the sleeve's share of the account, taken only once a strategy is approved. Changing it moves cash between the desk and the sleeve at the next rebalance. With nothing approved and nothing held, the sleeve hands its cash back to the desk.
- Approved strategies keep being scored on the paper desk every night, and one that decays is retired like any other; the executor then sells what it held.
- **Day strategies are not executed yet** (TODO in `mackie/executor.py`): trading them needs intraday scheduling on 5-minute bars and a forced flat before the close, a separate design. They keep running on paper.
- **Real money is not built.** Everything here trades the Alpaca paper account. Moving any of it to a live account needs a broker decision (which broker and account, fractional shares, short borrow, pattern-day-trader rules) and isn't done.

**Allocator** (`mackie/allocator.py`, every night, saved in bot_state `allocation` with a reason per strategy). Each approved swing strategy starts at 1 / its volatility over the last 252 days of its engine returns, is divided by 1 + its average (positive) correlation with the others (for each pair, the higher of how their returns moved together over the last 252 days and what their leans on the market, size, value and momentum factors alone would give them, so two strategies that both lean on small companies count as one bet; see **Factor check**), gets 0 while its paper growth is outside its Monte Carlo band or its drop from the paper high is deeper than its 1-in-100 Monte Carlo drop, and is capped at 40%. Weights are normalised to 1; with fewer than three live strategies the cap leaves the rest of the sleeve in cash.

**Health alerts** (`mackie/health.py`, bot_state `health`). When the same job fails twice in a row (the Claude desk run, sending or collecting the research batch, the paper desk update, the executor), Telegram gets one message with the error's first line, and one more when it works again. At most one failure alert per job every 6 hours; a recovery message is only sent after an alert.

**Watchdog** (`mackie/watchdog.py`, bot_state `watchdog`). Health alerts only fire when something crashes. The watchdog catches things that break by going quiet, which is how research stalled for days in November 2026 without anyone noticing. All in code, no Claude spend. It alerts when:
- the Railway worker hasn't checked in for 30 minutes;
- no research batch has been tested for 30 hours (with the waiting batch's error, if there is one);
- Railway is running a different commit from the latest on main 45 minutes after a merge (a failed or paused deploy; the worker records `RAILWAY_GIT_COMMIT_SHA`);
- Supabase is missing columns the code saves (`sql/schema.sql` not rerun; bot_state `schema` lists them).
- the last research batch tested no day-trade strategies, with the reason (see **No day trades tested** below).

Each problem gets one message when it starts, a reminder every 24 hours while it lasts, and a "fixed" message when it clears. The worker runs it every hour, and so does GitHub Actions (`.github/workflows/watchdog.yml`, about 720 Actions minutes a month), so a dead worker or an old deploy is still reported. The GitHub run needs the `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` and `TELEGRAM_BOT_TOKEN` secrets.

**No day trades tested** (`mackie/research/factory.py` `collect`, `mackie/research/loop.py` `score`). By 2026-11-23 research had tested 928 swing strategies and not one day trade, and nothing said why. A day-trade idea can be lost in five places, and each used to be silent or nearly so: Anthropic can refuse the request, Claude's answer can be cut off, the idea can fail validation, the 5-minute bars can fail to load, or the backtest can raise. Now every batch records, for each kind, how many requests failed, how many ideas weren't valid, how many couldn't be backtested, and the first reason (`research_factory.last.kinds`). When a batch that asked for day trades tests none, `last.day_error` says which of those it was. It is in the Telegram summary after the batch, in `/status`, red on Home's System health, and a watchdog alarm. Two fixes went in with it:
- **The form Claude fills in** (`intraday.ask_schema`). Anthropic compiles the form into a grammar before Claude writes, and each optional or "this or null" field roughly doubles it. The day-trade form had 17 optional fields and 8 nullable ones (the swing form has 2 and 3), which Anthropic can refuse as too complex even inside its published limits. Now every field is required and none is nullable: Claude writes 0 (or `""`) for a setting that is off and `intraday.from_claude` turns that back into "off". This is the likeliest cause, but it could not be confirmed from outside production.
- **One recipe can't sink the rest** (`loop.score`). Trials are saved at the end of a round, so one recipe whose backtest raised lost all of them. Such a recipe is now left out and reported, and is not counted as tried, so it is tested once the engine can run it. If no recipe at all can be tested the round fails with the first error.

The hourly watchdog run on GitHub also prints a short state summary (worker check-in and commit, the last batch's numbers and errors, trials by kind, the factor download) to its log, with no keys or account numbers, so a fault can be read there.

**Missing columns don't stop saves** (`mackie/store.py`). When Supabase says a column doesn't exist, the save is retried without it, so a database that's behind the code loses those values instead of the whole row. The watchdog and `/status` say which columns to add. A score that is "not a number" (a correlation over days with no trades, say) is saved as blank; before 2026-11-23 one such value made Supabase refuse the whole night's batch.

**Database changes apply themselves** (`mackie/migrate.py`). With `SUPABASE_DB_URL` set on Railway, the worker runs `sql/schema.sql` when it starts, whenever the file has changed (its hash is kept in bot_state `migrations`). The file only ever adds tables and columns, so running it again is harmless. Without the variable, rerun the file by hand after updating, as before.

**Things that used to lose work silently, fixed 2026-11-23:**
- The nightly job is marked done only when it finishes with prices. A redeploy halfway through, or Yahoo being down, gets up to 3 tries a day, 20 minutes apart. Each stage is safe to run twice, and only one research batch goes out per day.
- Research (collecting a batch, the nightly job) only runs while the market is closed, so a long backtest can never hold up Claude's checks, the 15:50 close or the executor.
- A winner saved by a batch that was then cut short is put on the paper desk at the next nightly run (`factory.adopt_orphans`). A failure in the day-trade half no longer leaves the swing half collected but unreported.
- An Approve or Decline tapped while the nightly paper update is running (about 2pm Singapore) is kept (`paper._merge`).
- Everything that acts for the Claude desk (the schedule, the app, Telegram) takes turns (`trader.one_at_a_time`), so two runs can't overwrite each other's record of a position.
- The executor's order ids are fixed per strategy, symbol and day, and the ledger is saved after every order. A rebalance that dies halfway and runs again picks up orders already at the broker instead of sending them twice.

**Where the money comes from** (Home). The account's growth today, this month and since the first snapshot against SPY, split into the Claude desk and each approved strategy (from the ledger; the desk's part is the account's change minus the strategies'), with each part's share of the account and the allocation's reasons. The same split is one line in the daily report and in `/status`.

**System health** (top of Home, `mackie/web/status.py`). One row each for the worker (when it last checked in), research (when the last batch was tested, how many passed, whether a batch is waiting or failing to collect), the code version Railway runs, the database (missing columns) and Claude spend this calendar month. Each is green, amber or red with one sentence. The red states are the watchdog's own (`watchdog.problems` and its saved state), so the panel and the Telegram alarms always agree. The spend adds up every desk check and chat message (`agent_runs.cost`) and every nightly research batch (`research_rounds.cost`); a research round started by hand from GitHub saves no cost, so it isn't counted.

**Risk right now** (Home, same file). The account against the limits in Settings, each with a bar: the drop from its highest value against the drawdown stop, how much of today's loss limit is used, total invested (long plus short) and net invested (long minus short) against "most invested at once", the largest position against the one-position cap (a fund held by the approved strategies is shown but not held to that cap), and how closely the account moves with SPY (from the saved account values; it needs 20 trading days first). The numbers come from Alpaca; if Alpaca can't be reached they come from the last saved snapshot, and anything that can't be worked out says "Not available" instead of breaking the page.

**Keeping the pages fast as the tables grow.** Supabase returns at most 1,000 rows per request, and research adds about 300 strategies a night, so nothing a page does may depend on reading a whole table.
- Research trials (`mackie/trials.py`): the pages keep a small index of every trial in memory (its name, kind, result and validation score, not its recipe) and after the first read only ask for trials newer than the newest they have. The full details are read by id, for just the rows a page shows, so any strategy opens however old it is. The whole index is read again every 10 minutes.
- Home's chart reads about 240 account values spread evenly over the chosen period (`store.sample`) instead of the newest 1,000, which only reached back two or three trading days. "Where the money came from" reads the four values it needs (the first ever, the last before this month, the last before today, the newest).
- The desk chat sends Claude its newest four exchanges word for word. In older ones, long tool results (price tables, research summaries) and the account context are replaced by one line saying they were left out; the words, the tool calls and short results stay. Claude can call a tool again if it needs an old result.

**Loss limits** agreed on 2026-11-18: each trade risks at most 1% of equity (`RISK_PER_TRADE`), all new trades stop after a 7% fall from the peak (`MAX_DRAWDOWN`), and after a 2% loss in a day (`DAILY_LOSS_LIMIT`). All three can be changed in Settings.

**Research factory** (`mackie/research/factory.py`). Every night the worker sends one Message Batch (half price) asking Claude for `RESEARCH_PER_DAY` strategies (default 300, model `RESEARCH_MODEL`). The batch is requests of ten, each focused on a different family. When the batch is back, usually within the hour, the code backtests every strategy with the research loop's rules. Promoted strategies go to the paper desk (below), and you get a Telegram message. After every batch you also get one summary: how many were tested (swing, day, improved), how many stopped at each rule, which passed, the batch's cost and the totals so far.

A batch that still hasn't been collected after 22 hours (a failed save, an expired batch, a key from another workspace) is dropped with its error and one message, so it can't block every later night. Before 2026-11-22 a stuck batch did exactly that. `/status` shows a waiting batch, since when, and why collecting it fails.

**Day-trade research** (`mackie/research/intraday.py`). About 30% of each night's batch asks Claude for day-trade strategies instead, built from the fixed pieces in `mackie/daytrade/spec.py`: an entry rule (opening-range breakout, gap fade, gap and go, VWAP reversion or trend, RSI reversion, first-hour momentum, or the two statistical-arbitrage rules below), a stop, a target, an entry window, day filters and up to 10 markets. The code backtests each one on Alpaca's 5-minute bars since 2016 with `mackie/daytrade/engine.py` (entry at the next bar's open, stop checked before target, everything sold by the exit time, nothing held overnight, 0.03% per side). The same rules decide (see **Research rules** below), on their own years: training 2016-2021, validation 2022-2023 (beat SPY's Sharpe with at least 40 trades), the luck check counting only day-trade trials, then the locked 2024+ test once. Winners join the paper desk as day strategies, which run every night on that day's 5-minute bars at twice the cost and need 3 months and 100 trades before you decide. The first night downloads about ten years of 5-minute bars for each market used, so it takes a few minutes; after that they're kept in memory for 12 hours. Day-trade near-misses are improved by Claude only, not by the code tuner.

**Statistical arbitrage** (`pair_reversion`, `residual_reversion` in `mackie/daytrade/spec.py`). Two-legged day trades that earn when a gap between related markets closes, whichever way the market moves. Each traded market is paired against one `hedge` market (a stock against its sector ETF, SLV against GLD, QQQ against SPY). Pair reversion compares the two moves since the open one for one; residual reversion first takes out the part of the move the hedge explains, using the market's beta to the hedge over the previous 60 days. When the gap passes `stretch_pct`, the rule buys the laggard and shorts the same (or beta-matched) dollars of the other, and closes both when the gap is back to zero, at the stop (1% of the market's leg by default), or at the exit time. The engine reads the pair's result at each bar's close and fills at the next bar's open, charges costs on both legs, and reports returns per dollar of both legs. They go through the same research rules as every other strategy.

**Research rules** (`mackie/research/loop.py`, `gates`). All in code, cheapest first, the same for swing and day strategies (each on its own years). A trial keeps the first rule it failed (`failed_at`), and the numbers behind the newer rules (`checks`):

1. `validation` Beat SPY in the test years: validation Sharpe (above cash) beats SPY's; a day trade also needs 40 trades and a Sharpe of at least 1.0 (`intraday.MIN_SHARPE`) whatever SPY did. Its validation years, 2022-2023, were poor ones for SPY, so beating SPY alone is a low bar there. The same floor applies to a day trade's double-costs test and locked test.
2. `money` Earn 4% a year above cash: validation growth, at the risk the strategy actually runs, beats cash's growth by at least 4% a year (`MIN_EDGE_OVER_CASH`). A day trade holds nothing overnight, so it must simply grow at least 4% a year.
3. `walk_forward` Hold up in the test years: when the training Sharpe is above 0, the validation Sharpe must be at least half of it. Less usually means the settings were fitted to the training years.
4. `consistency` Make money most years: a positive return above cash (day: a positive return) in more than half of the calendar years of training and validation together (years with under 60 trading days are left out; the locked years never count).
5. `params` Few settings: at most 6 settings that could be tuned (`MAX_PARAMS`). Swing: every setting of every signal (defaults count, since they're still used), one blend weight per extra signal, `regime_days` when the market filter is on, `target_vol` when set and `max_leverage` above 1x. Day: every setting of the entry rule, each stop or day filter switched on (`stop_pct`, `trail_pct`, gap limits, `trend_days`, `min_prev_range_pct`), `target_value` unless the rule's own target is used, and each entry/exit time or trades-per-day limit moved from the default. Pick-one choices (sizing, rebalance, direction, markets) don't count. The code tuner never tries a change that would go over 6.
6. `prop` Fit prop-firm limits, built on one real firm (`PROP_FIRM`: FTMO's 2-Step Challenge on a Swing account, read from ftmo.com on 2026-11-23): the account is closed after one day down 5% of its starting balance (`PROP_DAILY_LOSS`) or once it is down 10% (`PROP_MAX_DRAWDOWN`; FTMO counts from the start, the code counts from the high, which is stricter and is what the limit comes to once profits are paid out). Over training and validation, on the return above cash (a prop account pays no interest), the code finds the largest size, up to the strategy's own, that keeps the worst day and the worst drop inside 80% of those limits (`PROP_BUFFER`). At that size it must still earn 4% a year in the validation years. The size is shown on each strategy's card ("On a prop account: run it at 60% size").
7. `dsr` Not luck: deflated Sharpe at least 0.95 after counting every trial of that kind.
8. `robust` Survive 20% nudges: every setting 20% up and down keeps at least 70% of the validation Sharpe.
9. `costs` Survive double costs: the validation years again at twice the trading costs (0.1% instead of 0.05% for swing, 0.06% instead of 0.03% per side for day trades) must still beat SPY's Sharpe.
10. `monte_carlo` and 11. `downturn`: below.
12. `holdout` Locked test, once per idea. A strategy and every improved version of it (`parent_id`) are one idea, and the locked years are only unseen the first time. The first version to pass rules 1-11 takes the test (the best validation Sharpe, if several pass the same night). If it fails, later versions stop here without a second look and the idea is no longer sent for improvement. If it passes, later versions are compared with the idea's winner instead (10% better validation Sharpe puts them on paper beside it). `checks.locked` says whose result was used.

**Duplicates.** Two recipes with the same rules are one trial whatever they're called: the key that spots a repeat (`loop._key`) leaves out the name and the idea sentence and ignores the order of markets and signals. The luck check counts distinct recipes, so a repeat neither gets tested twice nor raises the bar for everything else.

**Prop extras** (shown with rule 6, never rules). `challenge`: started on every month of the strategy's history at its prop size, how often it would have reached FTMO's two targets (+10%, then +5% on a fresh account, at least 4 trading days each, no time limit) before breaking a limit, and the median time it took. `best_day`: the best day's share of the validation profit (FTMO's 1-Step and most other firms cap it at 50%). `unmapped`: markets the strategy trades that FTMO has no market for. FTMO trades index, gold, silver, oil and big-stock CFDs, not ETFs, so bond, sector, property and foreign-stock funds can't run there (`PROP_MARKETS`, from a third-party symbol list: check it on a free FTMO trial). One nightly research focus asks for strategies that use only the markets FTMO can trade.

**Factor check** (`mackie/research/factors.py`, shown on a winner's page, never a rule). Every strategy that passes rules 1-11 has its daily returns, first trade to the end of validation, compared with the four factors Kenneth French publishes for every day since 1926: the market, small against big companies (SMB), cheap against expensive (HML) and momentum. The page says how much return is left a year once those are taken out (alpha), how much of the day-to-day movement they explain, and the biggest lean. "Mostly a well-known factor bet" means it could be bought as a cheap ETF and will lose when that factor does. The files are downloaded at most once a day and kept in memory; if the download fails, research carries on without the check and `/status` says so (bot_state `factors`).

**Capacity** (shown on each strategy's research page, not a rule): roughly how many dollars a strategy could run before its average trade is more than 1% of the median daily dollar volume of the least traded market it uses, in the validation years. Each market gets an equal slice of the account, so the estimate is 1% x that median x the number of markets. Day strategies get it from the 5-minute bars' volume. The daily ETF history is closing prices only, so swing strategies show "not known". Trials tested before these rules keep their old result, except winners (below).

**Old winners re-tested** (`mackie/research/backfill.py`, once, bot_state `paper_backfill`). Until 2026-11-22 the paper desk only took each night's new winners, and it only started taking them on 2026-11-18. So strategies promoted earlier were counted as passed but never ran on paper. The first night after that fix, every promoted strategy that was never on the paper desk is re-run through today's 12 rules, the locked test included (already seen once, so nothing new leaks). Survivors go on paper as coded; the rest are marked with the rule they now fail; you get one message. `/pipeline` and the Paper desk card show how many are still waiting.

**Improving winners, not only failures** (`mackie/research/optimise.py`). A strategy that passed every test still gets another look: weekly while it's on the paper desk and running in the bottom half of what its backtest expected (or behind SPY), and otherwise once a month. The code tunes up to 5 swing winners a night on the training years, and Claude gets the most urgent ones in an "improve these winners" request with the reason for each. The benchmark for keeping a change: the new version has to pass every rule again and beat the original's validation Sharpe by 10%. Then it runs on paper beside the original, which keeps going, so you can compare the two. A version that passes but isn't 10% better is kept as "not better" and goes nowhere.

**Monte Carlo checks** (`mackie/research/montecarlo.py`). A backtest is one path through history, so the code reshuffles it 1,000 times to see how much was luck. It costs nothing in Claude spend and never touches the locked test years. As a research rule, after the double-costs test and before the sell-off test: the validation years are cut into month-long blocks and stitched back together at random, the same way for the strategy and for SPY, and the strategy has to beat SPY's Sharpe in at least 80% of those runs. A day strategy also has to make money without its best 5% of trades, and its page shows the drop the same trades give in a bad order. On the paper desk, each strategy's backtest is reshuffled over the days it has been on paper, which gives the usual range (drawn as light dashed lines on its chart) and the chance of losing money. A paper drop deeper than the reshuffled backtest shows 99% of the time (checked after 20 days) retires it, alongside the 1.5x-worst-drop rule.

**Market stress gauge** (`mackie/market.py`). Every night the code reads SPY's daily closes and asks two things: is SPY under its 200-day average, and are its daily swings over the last 20 days at least 1.5 times their usual size over the last five years? Neither is calm, one is cautious, both is stressed. The level is on the Claude page and in every desk's context. While stressed, the stocks desk may only invest `STRESS_EXPOSURE` of its usual "most invested at once" cap. It defaults to 100% (no cut, marco's choice on 2026-11-20); set it lower in Settings to trade smaller in stressed markets. It reacts to news through prices, which move faster than any headline reader; the desks still read the headlines themselves.

**Downturn tests** (`mackie/research/downturns.py`). The last research rule, after Monte Carlo and before the locked test: in every past sell-off inside the years a strategy was built and tested on (for swing: 2000-02, 2008, 2011, 2015-16 and late 2018; for day trades: late 2018, the 2020 Covid crash and the 2022 bear market), it has to lose no more than SPY over the same dates. Sell-offs inside the locked years are replayed only after the locked test, for the strategy's page. Each strategy's Sharpe is also shown separately for calm days and stressed days (SPY under its 200-day average).

**Limit changes** (`mackie/limits.py`). Claude can't change a safety limit, but the desks and the desk chat can ask: `propose_limit_change` with the new value and the evidence. You get Approve / Decline buttons on Telegram and on the Claude page, and nothing changes until you approve. A declined change can't be asked for again for a week.

**Research page.** Every strategy ever tested, filterable by swing or day, passed, near-miss, improved or failed, and sortable by validation Sharpe or how far ahead of SPY it is. Open one to see its idea, rules, the score for each period (including the locked test, which only you see), its rank among strategies of its kind, where it came from and its improved versions. The paper desk cards now draw each strategy against SPY over the same days.

**Checks on the rules** (`mackie/research/checks.py`, top of the Research page). Three code-only ways to tell whether the rules throw away strategies that would have made money: a funnel of how many strategies reached and failed each rule (last 7 days and all time, swing and day); a shadow paper desk, where up to 30 strategies that failed only Monte Carlo or the sell-off test run on paper, never graduate, and get a verdict (made money? beat SPY?) after the same months as a real one, with a Telegram message when one beats SPY; and a nightly run of three well-known strategies (200-day trend on SPY, dual momentum, trend across asset classes) through every rule except the locked test. If none of those pass, the bar may be too high; if all do, too low.

**Daily report** (`mackie/report.py`). Every morning after `REPORT_HOUR_UTC` (default 12, about 7 to 8am in New York) the worker sends one Telegram message covering the stocks desk against SPY, the 3-month test, the trades, the desk's review, last night's research and the Claude spend. The same report sits at the top of the Claude page, and `/report` in Telegram sends it again. The code writes it, so it costs nothing.

**Optimising near-misses** (`mackie/research/optimise.py`). Every strategy tested is kept, with the rule it failed. A near-miss (validation Sharpe within 15% of SPY's, but failed a rule) is worked on two ways. First, each night before the batch, the code tunes its settings one at a time, keeping a change only if it helps on the 1995-2012 training years, and tests the best tuned version like a new strategy. Second, up to 30% of the batch asks Claude to improve specific near-misses, showing it each one's recipe, scores and why it failed. Improved versions link to the strategy they came from, count towards the luck check like everything else, and only touch the locked 2020+ test if they pass every other rule. An idea that has had its one locked test, passed or failed, is no longer a near-miss: working on it again would fit it to the locked years.

**Rerun `sql/schema.sql`** after updating (until you do, the watchdog reminds you once a day): it adds a `desk` column to `agent_runs` and `agent_journal`, plus `cost` and `batch_id` to `research_rounds`, and `monte_carlo`, `downturns`, `checks` and `capacity` to `research_trials` (research saves them with every trial, so run it before the next nightly batch).

**Claude desk scoreboard** (`mackie/scoreboard.py`). marco keeps the Claude desk trading for a 3-month test. The first nightly run saves the start (date, account equity and SPY's close) and the end, three months later (2027-02-21 for a 2026-11-21 start). Every night it updates the account's growth since the start against SPY's, and the days left. It's a card on the Claude page and a line in `/status` and the daily report. On the end date you get one Telegram message with the result: if Claude beat SPY, the recommendation is to keep it trading; if not, to switch it to overseer only in Settings > Who trades. The code never switches it on its own.

**Suggest an idea** (top of the Research page, or `/idea <text>` on Telegram). Type a strategy idea in plain words. It waits in `bot_state` "research_ideas", and the next nightly batch asks Claude to design testable strategies from every waiting idea (one swing request and one day-trade request), then marks them sent. The strategies go through the same tests as everything else. This replaced the manual day-trading Lab.

Rough Claude cost of this setup: about $85 a month at 300 strategies a night. The stocks desk costs about $1.50 per trading day, chat about $0.50 a day and research about $1.20 a day.

## Things to know

- **Schedule:** the Railway worker runs everything (Claude's desk checks, the paper desk, nightly research). GitHub Actions runs the tests and the hourly watchdog; the Strategy research workflow is a manual backup and no longer uses Actions minutes on a schedule.
- **Day-trading rule:** with real money, US accounts under $25,000 are limited to 3 day trades in 5 business days. Paper accounts aren't.
- **Run locally:** `pip install -r requirements-dev.txt`, copy `.env.example` to `.env`, then `python -m mackie worker` for the worker or `uvicorn mackie.web.api:app` for the API and worker together. `python -m pytest` runs the tests without any keys.

## Layout

```
mackie/            config, Alpaca broker, Supabase store, risk limits, the worker, the paper desk, the scoreboard, the
                   daily report, the watchdog, the daily backtest engine research uses (backtest.py), reading research
                   trials cheaply (trials.py), and research/ (Claude's strategy research)
mackie/daytrade/   day-trade pieces and the 5-minute trade simulator (used by day-trade research), and the saved desk chat
mackie/agent/      Claude as the trader (trader.py), the desk chat (desk.py) and the parked crypto desk
mackie/web/        the API the web app uses (FastAPI on Railway): the pages (views.py), Home's health and risk
                   panels (status.py)
web/               the web app itself (plain HTML, CSS and JS on Vercel)
sql/schema.sql     Supabase tables. Eight are left from the old bots and the Lab and nothing reads or writes them
                   (bot_runs, signals, news_scores, news_history, results, daytrade_strategies, daytrade_prizes,
                   daytrade_lessons); they stay so their history isn't lost
.github/workflows  ci.yml (tests), watchdog.yml (hourly outside check) and research.yml (manual research backup)
notebooks/         the original strategy lab notebook (runs by itself in Colab; the app doesn't use it)
tests/             tests using a fake broker, a fake Claude and a fake Supabase
```

**Sharpe above cash (2026-11-21).** Research Sharpe ratios (and SPY's, and the Monte Carlo reshuffles) are measured on the return above short-term Treasuries (SHY). Before, a strategy that left most of its money idle earned the Treasury rate with almost no swing and looked skilful. On the first night after this change the worker re-scores every swing trial once (`mackie/research/recheck.py`) and retires paper strategies that no longer beat SPY, with one message listing them.

**Strategies page.** Lists every strategy on the paper desk, explained rule by rule (`mackie/research/explain.py`): each market by name, when it buys, when it sells, how much it puts in, where idle money waits, how often it trades, and a warning when it mostly sits in cash.
