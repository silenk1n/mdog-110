CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS analytics;

-- raw.kline_5m
CREATE TABLE IF NOT EXISTS raw.kline_5m (
  symbol           text        NOT NULL,
  ts               timestamptz NOT NULL,
  open             numeric,
  high             numeric,
  low              numeric,
  close            numeric,
  volume           numeric,
  quote_volume     numeric,
  taker_buy_volume numeric,
  taker_buy_quote  numeric,
  trade_count      int,
  PRIMARY KEY (symbol, ts)
);
SELECT create_hypertable('raw.kline_5m','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- raw.oi_5m
CREATE TABLE IF NOT EXISTS raw.oi_5m (
  symbol   text        NOT NULL,
  ts       timestamptz NOT NULL,
  oi_coin  numeric,
  oi_value numeric,
  PRIMARY KEY (symbol, ts)
);
SELECT create_hypertable('raw.oi_5m','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- raw.funding_5m
CREATE TABLE IF NOT EXISTS raw.funding_5m (
  symbol            text        NOT NULL,
  ts                timestamptz NOT NULL,
  funding_rate      numeric,
  next_funding_time timestamptz,
  mark_price        numeric,
  index_price       numeric,
  PRIMARY KEY (symbol, ts)
);
SELECT create_hypertable('raw.funding_5m','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- raw.book_snap
CREATE TABLE IF NOT EXISTS raw.book_snap (
  symbol text        NOT NULL,
  ts     timestamptz NOT NULL,
  bids   jsonb       NOT NULL,
  asks   jsonb       NOT NULL,
  PRIMARY KEY (symbol, ts)
);
SELECT create_hypertable('raw.book_snap','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- raw.system_alerts
CREATE TABLE IF NOT EXISTS raw.system_alerts (
  id         bigserial PRIMARY KEY,
  ts         timestamptz NOT NULL DEFAULT now(),
  source     text        NOT NULL,
  level      text        NOT NULL,
  message    text        NOT NULL
);

-- raw.cleanup_history: audit log for storage_maintenance executions
CREATE TABLE IF NOT EXISTS raw.cleanup_history (
  id            bigserial   PRIMARY KEY,
  ts            timestamptz NOT NULL DEFAULT now(),
  source        text        NOT NULL,   -- 'timer' | 'cli' | 'telegram'
  action        text        NOT NULL,   -- 'symbol' | 'age' | 'symbol_dry' | 'age_dry'
  table_name    text,
  symbol        text,
  rows_affected bigint      NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cleanup_history_ts ON raw.cleanup_history (ts DESC);

-- analytics.kline_5m
CREATE TABLE IF NOT EXISTS analytics.kline_5m (
  symbol         text        NOT NULL,
  ts             timestamptz NOT NULL,
  open           numeric,
  high           numeric,
  low            numeric,
  close          numeric,
  volume         numeric,
  quote_volume   numeric,
  cvd_delta      numeric,
  vol_zscore_6h  numeric,
  vol_zscore_12h numeric,
  vol_zscore_24h numeric,
  funding_rate   numeric,
  mark_price     numeric,
  PRIMARY KEY (symbol, ts)
);
ALTER TABLE analytics.kline_5m ADD COLUMN IF NOT EXISTS open numeric;
ALTER TABLE analytics.kline_5m ADD COLUMN IF NOT EXISTS high numeric;
ALTER TABLE analytics.kline_5m ADD COLUMN IF NOT EXISTS low numeric;
ALTER TABLE analytics.kline_5m ADD COLUMN IF NOT EXISTS funding_rate numeric;
ALTER TABLE analytics.kline_5m ADD COLUMN IF NOT EXISTS mark_price numeric;

SELECT create_hypertable('analytics.kline_5m','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- analytics.book_5m
CREATE TABLE IF NOT EXISTS analytics.book_5m (
  symbol             text        NOT NULL,
  ts                 timestamptz NOT NULL,
  best_bid           numeric,
  best_ask           numeric,
  mid                numeric,
  bid_depth_05       numeric,
  ask_depth_05       numeric,
  bid_depth_1        numeric,
  ask_depth_1        numeric,
  bid_depth_2        numeric,
  ask_depth_2        numeric,
  slippage_buy_100k  numeric,
  slippage_sell_100k numeric,
  PRIMARY KEY (symbol, ts)
);
SELECT create_hypertable('analytics.book_5m','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- analytics.oi_5m
CREATE TABLE IF NOT EXISTS analytics.oi_5m (
  symbol              text        NOT NULL,
  ts                  timestamptz NOT NULL,
  oi_value            numeric,
  oi_change_5m_pct    numeric,
  oi_change_15m_pct   numeric,
  oi_change_1h_pct    numeric,
  oi_build_phase      text,
  oi_build_started_at timestamptz,
  oi_build_vwap       numeric,
  oi_build_cum_pv     numeric,
  oi_build_cum_v      numeric,
  oi_depth_ratio_1    numeric,
  PRIMARY KEY (symbol, ts)
);
ALTER TABLE analytics.oi_5m ADD COLUMN IF NOT EXISTS oi_build_cum_pv numeric;
ALTER TABLE analytics.oi_5m ADD COLUMN IF NOT EXISTS oi_build_cum_v  numeric;
SELECT create_hypertable('analytics.oi_5m','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- analytics.scores
CREATE TABLE IF NOT EXISTS analytics.scores (
  symbol           text        NOT NULL,
  ts               timestamptz NOT NULL,
  opportunity      numeric,
  short_build_risk numeric,
  control_risk     numeric,
  position_safety  numeric,
  labels           jsonb,
  explanation      text,
  PRIMARY KEY (symbol, ts)
);
SELECT create_hypertable('analytics.scores','ts',chunk_time_interval=>INTERVAL '7 days',if_not_exists=>TRUE);

-- analytics.signals
CREATE TABLE IF NOT EXISTS analytics.signals (
  id              bigserial PRIMARY KEY,
  symbol          text        NOT NULL,
  signal_type     text        NOT NULL,
  status          text        NOT NULL,
  first_seen_at   timestamptz NOT NULL,
  last_updated_at timestamptz NOT NULL,
  entry_price     numeric,
  max_price_after numeric,
  min_price_after numeric,
  max_return_pct  numeric,
  min_return_pct  numeric,
  hit_outcome     text,
  trigger_reasons jsonb,
  closed_at       timestamptz,
  low_risk_count  int         NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS signals_symbol_status_idx ON analytics.signals (symbol, status);
CREATE INDEX IF NOT EXISTS signals_first_seen_at_idx ON analytics.signals (first_seen_at);
ALTER TABLE analytics.signals ADD COLUMN IF NOT EXISTS low_risk_count int NOT NULL DEFAULT 0;

-- analytics.telegram_pushes: audit trail of proactive Telegram messages.
CREATE TABLE IF NOT EXISTS analytics.telegram_pushes (
  id           bigserial PRIMARY KEY,
  sent_at      timestamptz NOT NULL DEFAULT now(),
  symbol       text,
  signal_id    bigint,
  event_type   text        NOT NULL,
  transition   text,
  message_text text        NOT NULL,
  status       text        NOT NULL DEFAULT 'sent',
  error        text
);
ALTER TABLE analytics.telegram_pushes ADD COLUMN IF NOT EXISTS signal_id bigint;
CREATE INDEX IF NOT EXISTS telegram_pushes_sent_at_idx ON analytics.telegram_pushes (sent_at DESC);
CREATE INDEX IF NOT EXISTS telegram_pushes_symbol_sent_at_idx ON analytics.telegram_pushes (symbol, sent_at DESC);
CREATE INDEX IF NOT EXISTS telegram_pushes_signal_idx
  ON analytics.telegram_pushes (signal_id, sent_at DESC)
  WHERE signal_id IS NOT NULL;

-- analytics.auto_trades: audit trail for dry-run/live automated entries.
CREATE TABLE IF NOT EXISTS analytics.auto_trades (
  id               bigserial   PRIMARY KEY,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  signal_id        bigint,
  symbol           text        NOT NULL,
  mode             text        NOT NULL, -- 'dry_run' | 'live'
  side             text        NOT NULL,
  -- status lifecycle:
  --   live:    entry_submitting -> open -> sl_hit | tp_hit | error | protect_failed
  --            entry_unknown | panic_failed require manual reconciliation
  --   dry_run: paper_open -> sl_hit | tp_hit | time_exit
  --   any:     rejected | entry_expired
  status           text        NOT NULL,
  entry_price      numeric,
  quantity         numeric,
  notional_usdt    numeric,
  margin_usdt      numeric,
  leverage         int,
  stop_loss_price  numeric,
  take_profit_price numeric,
  max_loss_usdt    numeric,
  target_profit_usdt numeric,
  exit_price       numeric,
  realized_pnl_usdt numeric,
  exchange_order_id text,
  stop_order_id    text,
  take_profit_order_id text,
  reject_reasons   jsonb,
  error            text,
  opened_at        timestamptz,
  closed_at        timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS auto_trades_signal_mode_idx
  ON analytics.auto_trades (signal_id, mode)
  WHERE signal_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS auto_trades_status_idx ON analytics.auto_trades (status);
CREATE INDEX IF NOT EXISTS auto_trades_symbol_created_idx ON analytics.auto_trades (symbol, created_at DESC);
-- Managed-exit telemetry. Populated by the paper exit loop and the live
-- manage loop; columns are nullable so legacy rows stay valid.
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS max_favorable_pct numeric;
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS max_adverse_pct numeric;
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS breakeven_armed boolean NOT NULL DEFAULT false;
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS trail_armed boolean NOT NULL DEFAULT false;
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS trail_peak_pct numeric;
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS partial_closed boolean NOT NULL DEFAULT false;
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS managed_reason text;
ALTER TABLE analytics.auto_trades ADD COLUMN IF NOT EXISTS managed_at timestamptz;
