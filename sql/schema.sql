-- Mackie_Bot tables. Paste this whole file into Supabase > SQL Editor > New query, then Run.
-- Row level security is switched on with no policies, so only the service key (bots + dashboard) can read or write.

create table if not exists bot_runs (
  id bigint generated always as identity primary key,
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  status text not null,            -- running | ok | error
  bots jsonb,
  message text
);

create table if not exists signals (
  id bigint generated always as identity primary key,
  run_id bigint references bot_runs(id) on delete set null,
  ts timestamptz not null default now(),
  bot text not null,                -- intraday | weekly | news
  symbol text not null,
  action text not null,             -- buy | close | hold | target
  reason text,
  details jsonb
);

create table if not exists orders (
  id bigint generated always as identity primary key,
  run_id bigint references bot_runs(id) on delete set null,
  submitted_at timestamptz not null default now(),
  bot text not null,
  symbol text not null,
  side text,
  qty numeric,
  notional numeric,
  status text,                      -- Alpaca status, or rejected_by_risk
  reason text,
  alpaca_order_id text,
  client_order_id text
);

create table if not exists news_scores (
  id bigint generated always as identity primary key,
  news_id text not null,
  symbol text not null,
  ts timestamptz not null default now(),
  published_at timestamptz,
  headline text,
  source text,
  url text,
  sentiment numeric,
  confidence numeric,
  materiality text,
  reasoning text,
  model text,
  acted boolean default false,
  unique (news_id, symbol)
);

create table if not exists equity_snapshots (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  equity numeric not null,
  last_equity numeric,
  cash numeric,
  buying_power numeric,
  spy_price numeric
);

create table if not exists position_snapshots (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  bot text,
  symbol text not null,
  qty numeric,
  avg_entry_price numeric,
  market_value numeric,
  current_price numeric,
  unrealized_pl numeric
);

create table if not exists bot_state (
  bot text primary key,
  state jsonb not null default '{}'::jsonb,
  updated_at timestamptz default now()
);

-- Past headlines scored by Claude for the news bot's backtest (filled by `python -m mackie backfill-news`)
create table if not exists news_history (
  id bigint generated always as identity primary key,
  news_id text not null,
  symbol text not null,
  ts timestamptz not null default now(),
  published_at timestamptz not null,
  headline text,
  source text,
  url text,
  sentiment numeric,
  confidence numeric,
  materiality text,
  reasoning text,
  model text,
  unique (news_id, symbol)
);

-- Claude research loop (`python -m mackie research`)
create table if not exists research_rounds (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  model text,
  notes text
);

create table if not exists research_trials (
  id bigint generated always as identity primary key,
  round_id bigint references research_rounds (id),
  ts timestamptz not null default now(),
  name text,
  hypothesis text,
  recipe jsonb not null,
  train jsonb,
  validation jsonb,
  holdout jsonb,
  dsr numeric,
  status text  -- tested | promoted | failed_holdout
);
-- Optimising: which rule a trial failed, and the strategy an improved version came from
alter table research_trials add column if not exists failed_at text;  -- no_result | validation | dsr | robust | holdout
alter table research_trials add column if not exists parent_id bigint;
alter table research_trials add column if not exists origin text default 'claude';  -- claude | improved | tuned
-- failed_at also takes money | walk_forward | consistency | params | costs | monte_carlo | downturn | upgrade
alter table research_trials add column if not exists monte_carlo jsonb;
alter table research_trials add column if not exists downturns jsonb;
alter table research_trials add column if not exists checks jsonb;    -- the numbers behind money .. params and costs
alter table research_trials add column if not exists capacity jsonb;  -- dollars it could run (shown only), or a note
alter table research_trials add column if not exists rechecked text;  -- why a later re-test changed its result (recheck.py, backfill.py)

-- Day trading studio: strategies (with every version), Claude's chats, carrot points and lessons
create table if not exists daytrade_strategies (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  name text,
  spec jsonb,                       -- null for a declined suggestion
  reasoning text,
  author text,                      -- you | claude | starter
  status text,                      -- active | archived | declined
  suggestion text,
  versions jsonb,
  last_result jsonb,
  best_score integer,
  exam jsonb
);

create table if not exists daytrade_chats (
  key text primary key,             -- coach | strategy:<id>
  updated_at timestamptz not null default now(),
  messages jsonb
);

create table if not exists daytrade_prizes (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  strategy_id bigint,
  points integer not null,
  reason text
);

create table if not exists daytrade_lessons (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  strategy_id bigint,
  lesson text
);

-- Precomputed dashboard results (`python -m mackie precompute`, run nightly by the worker)
create table if not exists results (
  name text primary key,
  computed_at timestamptz not null default now(),
  payload jsonb
);

-- Claude as the trader (mackie/agent): one row per run, and its plans, notes and lessons
create table if not exists agent_runs (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  kind text,                        -- open | check | review
  status text,                      -- running | ok | error | refused
  summary text,
  actions jsonb,
  cost numeric,
  tokens_in integer,
  tokens_out integer,
  tool_calls integer
);

create table if not exists agent_journal (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  kind text,                        -- plan | note | lesson
  text text
);

alter table orders add column if not exists details jsonb;

-- Trades Claude asks marco to approve (Settings > Claude's trades: ask)
create table if not exists agent_proposals (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  status text,                      -- pending | approved | declined | expired | failed
  symbol text,
  direction text,
  dollars numeric,
  qty numeric,
  price numeric,
  stop_pct numeric,
  target_pct numeric,
  hold text,
  reason text,
  report text,
  guard text,
  expires_at timestamptz,
  agent_run bigint,
  note text,
  decided_at timestamptz,
  result jsonb
);

-- Desks (stocks, crypto) and the research factory's batches. Safe to rerun.
alter table agent_runs add column if not exists desk text default 'stocks';
alter table agent_journal add column if not exists desk text default 'stocks';
alter table research_rounds add column if not exists cost numeric;
alter table research_rounds add column if not exists batch_id text;

create index if not exists signals_ts on signals (ts desc);
create index if not exists orders_ts on orders (submitted_at desc);
create index if not exists news_scores_ts on news_scores (ts desc);
create index if not exists news_history_published on news_history (published_at);
create index if not exists equity_ts on equity_snapshots (ts);
create index if not exists positions_ts on position_snapshots (ts desc);

alter table bot_runs enable row level security;
alter table signals enable row level security;
alter table orders enable row level security;
alter table news_scores enable row level security;
alter table news_history enable row level security;
alter table research_rounds enable row level security;
alter table research_trials enable row level security;
alter table results enable row level security;
alter table equity_snapshots enable row level security;
alter table position_snapshots enable row level security;
alter table bot_state enable row level security;
alter table daytrade_strategies enable row level security;
alter table daytrade_chats enable row level security;
alter table daytrade_prizes enable row level security;
alter table daytrade_lessons enable row level security;
alter table agent_runs enable row level security;
alter table agent_journal enable row level security;
alter table agent_proposals enable row level security;
