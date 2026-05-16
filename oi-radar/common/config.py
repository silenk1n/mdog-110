from __future__ import annotations
import logging
import os, time, threading, tomllib


log = logging.getLogger("config")

_FLATTENED_SECTIONS = {"collector", "scorer"}


def load_config(path: str) -> dict:
    config_override = os.environ.get('OI_RADAR_CONFIG')
    if config_override and config_override != path:
        return load_config(config_override)
    with open(path, 'rb') as f:
        raw = tomllib.load(f)
    # Convert section tables such as {'scorer': {'opportunity_weights': {...}}}
    # to {'scorer.opportunity_weights': {...}} for legacy call sites, while
    # preserving inline dict values under sections such as [auto_trader].
    cfg = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            for sub_k, sub_v in v.items():
                if (
                    k in _FLATTENED_SECTIONS
                    and isinstance(sub_v, dict)
                    and sub_k not in ('symbols',)
                ):
                    cfg[f"{k}.{sub_k}"] = sub_v
                else:
                    cfg.setdefault(k, {})[sub_k] = sub_v
        else:
            cfg[k] = v
    schema_override = os.environ.get('OI_RADAR_SCHEMA')
    if schema_override:
        cfg.setdefault('db', {})['schema'] = schema_override
    dsn_override = os.environ.get('OI_RADAR_DSN')
    if dsn_override:
        cfg.setdefault('db', {})['dsn'] = dsn_override
    telegram_token = os.environ.get('OI_RADAR_TELEGRAM_BOT_TOKEN')
    if telegram_token:
        cfg.setdefault('telegram', {})['bot_token'] = telegram_token
    telegram_chat_id = os.environ.get('OI_RADAR_TELEGRAM_CHAT_ID')
    if telegram_chat_id:
        cfg.setdefault('telegram', {})['chat_id'] = telegram_chat_id
    telegram_proxy = os.environ.get('OI_RADAR_TELEGRAM_PROXY_URL')
    if telegram_proxy:
        cfg.setdefault('telegram', {})['proxy_url'] = telegram_proxy
    auto_trader_enabled = os.environ.get('OI_RADAR_AUTO_TRADER_ENABLED')
    if auto_trader_enabled:
        cfg.setdefault('auto_trader', {})['enabled'] = auto_trader_enabled.lower() in (
            '1', 'true', 'yes', 'on'
        )
    auto_trader_dry_run = os.environ.get('OI_RADAR_AUTO_TRADER_DRY_RUN')
    if auto_trader_dry_run:
        cfg.setdefault('auto_trader', {})['dry_run'] = auto_trader_dry_run.lower() in (
            '1', 'true', 'yes', 'on'
        )
    auto_trader_enable_short = os.environ.get('OI_RADAR_AUTO_TRADER_ENABLE_SHORT')
    if auto_trader_enable_short:
        cfg.setdefault('auto_trader', {})['enable_short'] = auto_trader_enable_short.lower() in (
            '1', 'true', 'yes', 'on'
        )
    binance_api_key = os.environ.get('OI_RADAR_BINANCE_API_KEY')
    if binance_api_key:
        cfg.setdefault('auto_trader', {})['api_key'] = binance_api_key
    binance_api_secret = os.environ.get('OI_RADAR_BINANCE_API_SECRET')
    if binance_api_secret:
        cfg.setdefault('auto_trader', {})['api_secret'] = binance_api_secret
    return cfg


def require_dsn(cfg: dict) -> str:
    dsn = str(cfg.get('db', {}).get('dsn') or '').strip()
    if not dsn:
        raise ValueError("Database DSN is not configured; set [db].dsn or OI_RADAR_DSN")
    return dsn


class ConfigLoader:
    def __init__(self, path: str, reload_interval: float = 60.0):
        self._path = path
        self._interval = reload_interval
        self._cfg = load_config(path)
        self._mtime = os.path.getmtime(path)
        self._lock = threading.Lock()
        self._last_check = time.monotonic()

    def get(self) -> dict:
        with self._lock:
            now = time.monotonic()
            if now - self._last_check >= self._interval:
                self._last_check = now
                try:
                    mt = os.path.getmtime(self._path)
                    if mt != self._mtime:
                        new_cfg = load_config(self._path)
                        self._cfg = new_cfg
                        self._mtime = mt
                except Exception as e:
                    log.warning("Config reload failed for %s: %s; keeping previous config",
                                self._path, e)
            return self._cfg
