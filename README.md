# mdog 110

mdog 110 is a Binance USDT perpetual open-interest radar with an optional
Telegram command bot and optional dry-run/live auto-trader.

The system watches perpetual futures market data, normalizes it into Postgres,
scores opportunity/risk structures, keeps a signal lifecycle audit trail, and
can send execution-focused Telegram notifications. Live trading is disabled by
default and requires explicit environment variables.

This repository is intentionally structured so an AI coding agent can read this
README first and then set up the project without needing private context.

> Safety note: this is trading infrastructure, not financial advice. Keep live
> trading disabled until you understand the gates, limits, failure modes, and
> exchange permissions. Use dry-run first.

## Repository Layout

```text
mdog-110/
  README.md              Public setup guide for humans and AI agents.
  oi-radar/
    auto_trader/         Signal gates, trade planning, Binance executor, audit store.
    cleaner/             CVD, depth/slippage, OI build state, normalized rows.
    collector/           Binance REST polling, pool filtering, backfill helpers.
    common/              Config loader, DB helpers, LISTEN/NOTIFY helpers, models.
    deploy/              Ubuntu bootstrap/update scripts and systemd units.
    replayer/            Replay/backtest entry point.
    scorer/              Opportunity/risk scoring, state machine, hit judgment.
    sql/                 Production/dev database schema.
    telegram_bot/        Telegram commands, formatter, policy, listener, throttling.
    tests/               Pytest coverage for scoring, bot, auto-trader, deploy.
    tools/               Operational CLIs: scores, storage, reports, backtests.
```

Most commands below run from `oi-radar/`.

## What It Does

The production-style pipeline is five long-running Python processes connected
through Postgres LISTEN/NOTIFY:

```text
Binance REST
  -> collector
       raw.market_snapshot / raw.book_snap
       NOTIFY raw_in
  -> cleaner
       analytics.kline_5m / oi_5m / book_5m
       NOTIFY clean_in
  -> scorer
       analytics.scores / analytics.signals
       NOTIFY signal_emit
  -> auto_trader
       optional dry-run/live trade audit
       NOTIFY auto_trade_emit
  -> telegram_bot
       commands, alerts, execution messages
       analytics.telegram_pushes
```

The core idea is to identify structure before action:

- collector pulls Binance USD-M futures data.
- cleaner builds normalized 5m analytics rows.
- scorer emits opportunity and high-control-risk signal state transitions.
- telegram_bot lets the operator inspect `/top`, `/risk`, `/signals`, reports,
  and system alerts.
- auto_trader can listen to selected transitions and record dry-run trades, or
  place live futures orders if explicitly enabled.

## Requirements

Local development:

- Python 3.11+
- PostgreSQL 14+
- `git`

Ubuntu server deployment:

- Ubuntu 22.04 LTS or 24.04 LTS
- root or sudo access
- outbound HTTPS access to GitHub and Binance
- optional Telegram bot token and chat id
- optional Binance futures API key for live trading

## Fresh Local Setup

```bash
git clone https://github.com/silenk1n/mdog-110.git
cd mdog-110/oi-radar

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

createdb oi_radar
psql oi_radar < sql/init_dev.sql

export OI_RADAR_DSN="postgresql://localhost/oi_radar"
pytest -q
```

Optional Telegram env:

```bash
export OI_RADAR_TELEGRAM_BOT_TOKEN="1234567890:REPLACE_WITH_YOUR_TOKEN"
export OI_RADAR_TELEGRAM_CHAT_ID="123456789"
```

Optional dry-run auto-trader env:

```bash
export OI_RADAR_AUTO_TRADER_ENABLED=true
export OI_RADAR_AUTO_TRADER_DRY_RUN=true
```

Run individual services in separate terminals:

```bash
python -m collector.main
python -m cleaner.main
python -m scorer.main
python -m telegram_bot.main
python -m auto_trader.main
```

Useful local CLIs:

```bash
python -m tools.score_cli top
python -m tools.score_cli risk
python -m tools.daily_report --days 7 --dry-run
python -m tools.storage_maintenance --status
```

## One-Command Ubuntu Server Bootstrap

SSH into a fresh Ubuntu server as root, or run `sudo -i`, then:

```bash
cd /tmp
git clone --depth 1 https://github.com/silenk1n/mdog-110.git
cd mdog-110/oi-radar
sudo bash deploy/bootstrap_server.sh
```

The bootstrap script:

- installs PostgreSQL, Python, Git, rsync, and system dependencies;
- creates the `oi-radar` system user;
- copies code to `/opt/oi-radar`;
- creates `/etc/oi-radar/oi-radar.env` from the example file;
- generates a random local Postgres password;
- creates the `oi_radar` database and role;
- applies the schema;
- installs systemd services and timers;
- starts collector, cleaner, and scorer;
- starts Telegram only if bot token/chat id are present;
- installs `sudo oi-update` for future GitHub updates.

The real env file lives on the server at:

```text
/etc/oi-radar/oi-radar.env
```

Never commit that file.

## Configure Telegram

Create a bot with BotFather, get your chat id, then edit:

```bash
sudo nano /etc/oi-radar/oi-radar.env
```

Set:

```text
OI_RADAR_TELEGRAM_BOT_TOKEN=1234567890:REPLACE_WITH_YOUR_TOKEN
OI_RADAR_TELEGRAM_CHAT_ID=123456789
OI_RADAR_TELEGRAM_PROXY_URL=
```

Then start or restart:

```bash
sudo systemctl enable --now oi-telegram
sudo systemctl restart oi-telegram
```

Test delivery:

```bash
cd /opt/oi-radar
sudo -u oi-radar ./.venv/bin/python -m tools.test_telegram --send
```

## Auto-Trader Modes

The repository default is safe:

```text
auto_trader.enabled = false
auto_trader.dry_run = true
auto_trader.enable_short = false
```

Use dry-run first:

```bash
sudo nano /opt/oi-radar/config.toml
# [auto_trader]
# enabled = true
# dry_run = true

sudo systemctl enable --now oi-auto-trader
sudo journalctl -u oi-auto-trader -f
```

Live trading requires all of this:

- explicit `enabled=true`
- explicit `dry_run=false`
- Binance API key and secret in `/etc/oi-radar/oi-radar.env`
- futures permission enabled on the key
- withdrawal permission disabled
- IP restriction enabled if your exchange account supports it
- config limits reviewed by a human

Live env variables:

```text
OI_RADAR_AUTO_TRADER_ENABLED=true
OI_RADAR_AUTO_TRADER_DRY_RUN=false
OI_RADAR_BINANCE_API_KEY=
OI_RADAR_BINANCE_API_SECRET=
```

Do not put real exchange keys in this repository, in GitHub issues, in PRs, or in
logs pasted to AI tools.

## Operations

Check status:

```bash
sudo /opt/oi-radar/deploy/serverctl.sh status
sudo /opt/oi-radar/deploy/serverctl.sh storage
sudo /opt/oi-radar/deploy/serverctl.sh top
sudo /opt/oi-radar/deploy/serverctl.sh risk
```

Follow logs:

```bash
sudo /opt/oi-radar/deploy/serverctl.sh logs
sudo journalctl -u oi-collector -n 100 --no-pager
sudo journalctl -u oi-auto-trader -n 100 --no-pager
```

Update from GitHub:

```bash
sudo oi-update
```

`oi-update` clones the latest `master`, syncs `oi-radar/` into `/opt/oi-radar`,
preserves server-owned `config.toml`, `.venv`, reports, data, and secrets,
applies the schema, refreshes systemd units, and restarts enabled services.

Deploy another branch or commit:

```bash
sudo BRANCH=my-branch oi-update
sudo BRANCH=<commit-sha> oi-update
```

## Telegram Commands

Common commands exposed by the bot:

```text
/top                 Opportunity leaderboard
/risk                Risk leaderboard
/signals             Active signal snapshot
/daily               Daily trade/report summary
/status              Bot/service status
/cleanup             Dry-run storage cleanup
/cleanup_run CONFIRM Execute reviewed cleanup
```

The exact command set is implemented in `oi-radar/telegram_bot/commands.py`.

## Configuration

Config is loaded from `config.toml` plus environment overrides.

Important environment variables:

```text
OI_RADAR_DSN
OI_RADAR_SCHEMA
OI_RADAR_TELEGRAM_BOT_TOKEN
OI_RADAR_TELEGRAM_CHAT_ID
OI_RADAR_TELEGRAM_PROXY_URL
OI_RADAR_AUTO_TRADER_ENABLED
OI_RADAR_AUTO_TRADER_DRY_RUN
OI_RADAR_AUTO_TRADER_ENABLE_SHORT
OI_RADAR_BINANCE_API_KEY
OI_RADAR_BINANCE_API_SECRET
```

Server-owned values should stay on the server. Repository defaults are templates,
not live trading recommendations.

## Tests

Run the full suite:

```bash
cd oi-radar
source .venv/bin/activate
pytest -q
```

Useful focused checks:

```bash
pytest tests/test_deploy_config.py -q
pytest tests/test_auto_trader_live_safety.py tests/test_auto_trader_exchange.py -q
pytest tests/test_telegram_service.py tests/test_formatter.py -q
python -m compileall -q auto_trader cleaner collector common replayer scorer telegram_bot tools tests
```

## Security Checklist Before Going Live

- Keep the GitHub repository free of real `.env` files.
- Keep `/etc/oi-radar/oi-radar.env` mode `600`.
- Use a Binance key restricted to futures trading only.
- Disable withdrawals on the exchange API key.
- Restrict the API key to your server IP when possible.
- Start with `dry_run=true`.
- Keep daily/weekly/consecutive loss stops enabled unless you know why not.
- Watch `journalctl -u oi-auto-trader` after every config change.
- Rotate any key that was ever pasted into Git, chat, issue comments, logs, or AI
  prompts.

## AI Agent Setup Prompt

If you give this repository to an AI agent, paste this:

```text
Read README.md first. The app lives in oi-radar/.
Do not commit secrets. Never create or commit .env files.
Set up Python 3.11+, create a virtualenv, install ".[dev]", initialize Postgres
with sql/init_dev.sql, run pytest -q, then help me configure Telegram and dry-run
mode only. Do not enable live trading unless I explicitly say so and provide
server-side environment variables outside Git.
```

## License

MIT. See `LICENSE`.
