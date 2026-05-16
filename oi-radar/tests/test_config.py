import os, tempfile, time
import logging
from pathlib import Path
import pytest
from common.config import load_config, ConfigLoader, require_dsn
from common.db import table

REPO_CONFIG_TOML = Path(__file__).resolve().parents[1] / "config.toml"

MINIMAL_TOML = """
[binance]
base_url = "https://fapi.binance.com"

[collector]
symbols = ["XAIUSDT"]
poll_offset_seconds = 10
book_depth_limit = 50
http_timeout_seconds = 8
max_concurrent_symbols = 10
bar_retry_delay_seconds = 5
history_days_on_add = 5

[db]
dsn = "postgresql://localhost/test"
schema = "default"

[cleaner]
vol_zscore_windows = [72, 144, 288]
oi_build_start_threshold_pct = 2.0
oi_build_release_threshold_pct = 10.0
oi_build_min_bars = 3
ring_buffer_size = 288

[scorer.opportunity_weights]
oi = 0.25
vol = 0.20
cvd = 0.15
funding = 0.10
price = 0.15
depth = 0.15

[scorer.short_build_weights]
absorption = 0.25
oi_flat_build = 0.20
ask_reload = 0.15
price_vs_vwap = 0.15
funding_trend = 0.10
liq_fuel = 0.15

[scorer.control_risk_weights]
oi_depth_ratio = 0.30
slippage = 0.25
depth_vol = 0.20
wick = 0.15
oi_sticky = 0.10

[scorer.thresholds]
oi_depth_ratio_high = 80
oi_depth_ratio_extreme = 150
slippage_high_pct = 3.0
slippage_extreme_pct = 5.0
opportunity_hit_pct = 8.0
opportunity_early_hit_pct = 6.0
opportunity_24h_full_hit_pct = 12.0
risk_hit_pct = -10.0

[scorer.state_machine]
idle_to_watching_opp = 40
watching_to_candidate_opp = 60
watching_to_candidate_ctl_max = 70
watching_to_risk_sbr = 70
watching_to_risk_ctl = 80
candidate_to_launched_pct = 3.0
candidate_to_risk_any = 75
risk_cooldown_bars = 6
signal_max_age_hours = 24
launched_weak_bars = 6
pullback_watch_bars = 24
retired_cooldown_minutes = 60

[telegram]
bot_token = ""
chat_id = ""
proxy_url = ""
min_interval_seconds = 900
max_per_hour = 5
daily_review_utc_hour = 13
mute_retired = true

[auto_trader]
enabled = false
dry_run = true
account_equity_usdt = 600
position_margin_usdt = 20
position_notional_usdt = 0
risk_per_trade_usdt = 4.5
stop_loss_pct = 4.0
take_profit_pct = 6.0
leverage = 3
max_open_trades = 5
min_opportunity = 70
max_control_risk = 55
max_short_build_risk = 50
min_position_safety = 60
max_slippage_buy_pct = 3.0
max_entry_chase_pct = 0.5
one_symbol_cooldown_hours = 24
max_hold_hours = 24
daily_loss_stop_usdt = 12
consecutive_loss_stop = 3
weekly_loss_stop_usdt = 30
stale_bar_minutes = 15
enable_short = false
min_short_risk = 70
min_control_risk = 70
max_slippage_sell_pct = 3.0

"""


def test_repo_config_toml_actually_parses():
    """Smoke test: the shipped config.toml must round-trip through tomllib.
    Catches things like duplicate [section] declarations that crash service
    startup but slip past unit tests using bespoke MINIMAL_TOML fixtures."""
    cfg = load_config(str(REPO_CONFIG_TOML))
    assert cfg["binance"]["base_url"]
    assert cfg["auto_trader"]["enabled"] is False  # safe-by-default
    assert cfg["auto_trader"]["dry_run"] is True
    assert cfg["auto_trader"]["min_short_risk_overrides"] == {}
    assert cfg["telegram"]["max_per_hour"] == 5


def test_repo_config_uses_production_safe_binance_rate_defaults():
    cfg = load_config(str(REPO_CONFIG_TOML))

    assert cfg["collector"]["max_concurrent_symbols"] <= 8
    assert cfg["auto_trader"]["live_reconcile_poll_seconds"] >= 300
    assert cfg["auto_trader"]["live_manage_poll_seconds"] >= 300


def test_repo_config_does_not_trade_control_risk_only_shorts():
    cfg = load_config(str(REPO_CONFIG_TOML))

    assert cfg["auto_trader"]["max_short_opportunity"] <= cfg["auto_trader"]["max_short_build_risk"]
    assert cfg["auto_trader"]["min_control_risk"] >= 999


def test_load_config_from_file():
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(MINIMAL_TOML)
        f.flush()
        cfg = load_config(f.name)
    os.unlink(f.name)
    assert cfg['binance']['base_url'] == "https://fapi.binance.com"
    assert cfg['collector']['symbols'] == ["XAIUSDT"]
    assert cfg['scorer.opportunity_weights']['oi'] == 0.25
    assert cfg['scorer.thresholds']['opportunity_hit_pct'] == 8.0
    assert cfg['auto_trader']['position_margin_usdt'] == 20
    assert cfg['auto_trader']['leverage'] == 3
    assert cfg['auto_trader']['max_open_trades'] == 5


def test_inline_dicts_stay_inside_parent_section():
    """Inline tables are config values, not nested section tables.

    PR #29 uses auto_trader.min_short_risk_overrides as an inline table.
    The legacy loader still needs to flatten real section tables such as
    [collector.pool] and [scorer.state_machine], but must not flatten this
    value to cfg['auto_trader.min_short_risk_overrides'].
    """
    text = MINIMAL_TOML.replace(
        "max_slippage_sell_pct = 3.0\n",
        (
            "max_slippage_sell_pct = 3.0\n"
            "min_short_risk_overrides = { control_risk = 30, hidden_short = 60 }\n"
        ),
    ) + """
[collector.pool]
min_bars_in_pool = 24
"""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(text)
        f.flush()
        cfg = load_config(f.name)
    os.unlink(f.name)

    assert cfg["auto_trader"]["min_short_risk_overrides"] == {
        "control_risk": 30,
        "hidden_short": 60,
    }
    assert "auto_trader.min_short_risk_overrides" not in cfg
    assert cfg["collector.pool"]["min_bars_in_pool"] == 24
    assert cfg["scorer.state_machine"]["watching_to_risk_sbr"] == 70


def test_schema_override_from_env():
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(MINIMAL_TOML)
        f.flush()
        os.environ['OI_RADAR_SCHEMA'] = 'bt'
        cfg = load_config(f.name)
        os.environ.pop('OI_RADAR_SCHEMA')
    os.unlink(f.name)
    assert cfg['db']['schema'] == 'bt'


def test_dsn_override_from_env():
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(MINIMAL_TOML)
        f.flush()
        os.environ['OI_RADAR_DSN'] = 'postgresql://override/db'
        cfg = load_config(f.name)
        os.environ.pop('OI_RADAR_DSN')
    os.unlink(f.name)
    assert cfg['db']['dsn'] == 'postgresql://override/db'


def test_require_dsn_fails_fast_when_blank():
    with pytest.raises(ValueError, match='OI_RADAR_DSN'):
        require_dsn({'db': {'dsn': ''}})


def test_telegram_overrides_from_env():
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(MINIMAL_TOML)
        f.flush()
        os.environ['OI_RADAR_TELEGRAM_BOT_TOKEN'] = 'token-from-env'
        os.environ['OI_RADAR_TELEGRAM_CHAT_ID'] = '12345'
        os.environ['OI_RADAR_TELEGRAM_PROXY_URL'] = 'http://127.0.0.1:6152'
        cfg = load_config(f.name)
        os.environ.pop('OI_RADAR_TELEGRAM_BOT_TOKEN')
        os.environ.pop('OI_RADAR_TELEGRAM_CHAT_ID')
        os.environ.pop('OI_RADAR_TELEGRAM_PROXY_URL')
    os.unlink(f.name)
    assert cfg['telegram']['bot_token'] == 'token-from-env'
    assert cfg['telegram']['chat_id'] == '12345'
    assert cfg['telegram']['proxy_url'] == 'http://127.0.0.1:6152'


def test_auto_trader_overrides_from_env():
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(MINIMAL_TOML)
        f.flush()
        os.environ['OI_RADAR_AUTO_TRADER_ENABLED'] = 'true'
        os.environ['OI_RADAR_AUTO_TRADER_DRY_RUN'] = 'false'
        os.environ['OI_RADAR_AUTO_TRADER_ENABLE_SHORT'] = 'true'
        os.environ['OI_RADAR_BINANCE_API_KEY'] = 'binance-key'
        os.environ['OI_RADAR_BINANCE_API_SECRET'] = 'binance-secret'
        cfg = load_config(f.name)
        os.environ.pop('OI_RADAR_AUTO_TRADER_ENABLED')
        os.environ.pop('OI_RADAR_AUTO_TRADER_DRY_RUN')
        os.environ.pop('OI_RADAR_AUTO_TRADER_ENABLE_SHORT')
        os.environ.pop('OI_RADAR_BINANCE_API_KEY')
        os.environ.pop('OI_RADAR_BINANCE_API_SECRET')
    os.unlink(f.name)
    assert cfg['auto_trader']['enabled'] is True
    assert cfg['auto_trader']['dry_run'] is False
    assert cfg['auto_trader']['enable_short'] is True
    assert cfg['auto_trader']['api_key'] == 'binance-key'
    assert cfg['auto_trader']['api_secret'] == 'binance-secret'


def test_table_schema_mapping():
    assert table('raw.kline_5m') == 'raw.kline_5m'
    assert table('analytics.scores', 'bt') == 'analytics_bt.scores'


def test_hot_reload():
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(MINIMAL_TOML)
        f.flush()
        loader = ConfigLoader(f.name, reload_interval=0.1)
        cfg1 = loader.get()
        assert cfg1['collector']['symbols'] == ["XAIUSDT"]
        updated = MINIMAL_TOML.replace('["XAIUSDT"]', '["XAIUSDT", "PIXELUSDT"]')
        with open(f.name, 'w') as fw:
            fw.write(updated)
        time.sleep(0.2)
        cfg2 = loader.get()
    os.unlink(f.name)
    assert cfg2['collector']['symbols'] == ["XAIUSDT", "PIXELUSDT"]


def test_hot_reload_logs_invalid_config_and_keeps_previous(caplog):
    with tempfile.NamedTemporaryFile(mode='w', suffix='.toml', delete=False) as f:
        f.write(MINIMAL_TOML)
        f.flush()
        loader = ConfigLoader(f.name, reload_interval=0.1)
        assert loader.get()['collector']['symbols'] == ["XAIUSDT"]
        with open(f.name, 'w') as fw:
            fw.write("[collector\n")
        time.sleep(0.2)
        with caplog.at_level(logging.WARNING):
            cfg = loader.get()
    os.unlink(f.name)

    assert cfg['collector']['symbols'] == ["XAIUSDT"]
    assert "Config reload failed" in caplog.text
