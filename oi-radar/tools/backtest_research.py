from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

import httpx

from cleaner.cvd import calc_cvd_delta
from cleaner.oi_build import OiBuildTracker
from cleaner.vol_stats import calc_vol_zscore
from common.config import load_config
from scorer.control_risk import calc_control_risk
from scorer.explainer import build_explanation
from scorer.hit_judge import judge_hit
from scorer.opportunity import calc_opportunity
from scorer.position_safety import calc_position_safety
from scorer.short_build import calc_short_build_risk
from scorer.state_machine import SignalStateMachine

BASE_URL = "https://fapi.binance.com"
INTERVAL_MS = 5 * 60 * 1000
OI_LIMIT = 500
KLINE_LIMIT = 1000
MAJORS = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT"}


async def request(client: httpx.AsyncClient, path: str, params: dict | None = None):
    delays = [1, 2, 5]
    for idx, delay in enumerate([0] + delays):
        if delay:
            await asyncio.sleep(delay)
        r = await client.get(BASE_URL + path, params=params)
        if r.status_code in (418, 429):
            if idx < len(delays):
                continue
            raise RuntimeError(f"Rate limited after {len(delays)} retries: {path}")
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"Request failed: {path} {params}")


async def get_valid_symbols(client: httpx.AsyncClient) -> set[str]:
    info = await request(client, "/fapi/v1/exchangeInfo")
    return {
        s["symbol"]
        for s in info["symbols"]
        if s.get("contractType") == "PERPETUAL"
        and s.get("quoteAsset") == "USDT"
        and s.get("status") == "TRADING"
    }


async def get_tickers(client: httpx.AsyncClient) -> list[dict]:
    rows = await request(client, "/fapi/v1/ticker/24hr")
    return [r for r in rows if r.get("symbol", "").endswith("USDT")]


async def choose_symbols(client: httpx.AsyncClient, cfg: dict, small_n: int, gainer_n: int):
    valid, tickers = await asyncio.gather(get_valid_symbols(client), get_tickers(client))
    by_symbol = {r["symbol"]: r for r in tickers if r["symbol"] in valid and r["symbol"] not in MAJORS}
    configured = [s for s in cfg["collector"]["symbols"] if s in by_symbol]
    small = sorted(configured, key=lambda s: float(by_symbol[s].get("quoteVolume") or 0))[:small_n]
    gainers = sorted(by_symbol, key=lambda s: float(by_symbol[s].get("priceChangePercent") or 0), reverse=True)[:gainer_n]
    return small, gainers, by_symbol


async def fetch_klines(client: httpx.AsyncClient, symbol: str, start_ms: int, end_ms: int):
    out = []
    cursor = start_ms
    while cursor < end_ms:
        rows = await request(client, "/fapi/v1/klines", {
            "symbol": symbol,
            "interval": "5m",
            "startTime": cursor,
            "endTime": end_ms - 1,
            "limit": KLINE_LIMIT,
        })
        if not rows:
            break
        out.extend(rows)
        cursor = rows[-1][6] + 1
        if len(rows) < KLINE_LIMIT:
            break
    return out


async def fetch_oi(client: httpx.AsyncClient, symbol: str, start_ms: int, end_ms: int):
    out = []
    cursor = start_ms
    while cursor < end_ms:
        rows = await request(client, "/futures/data/openInterestHist", {
            "symbol": symbol,
            "period": "5m",
            "startTime": cursor,
            "endTime": end_ms - 1,
            "limit": OI_LIMIT,
        })
        if not rows:
            break
        out.extend(rows)
        cursor = int(rows[-1]["timestamp"]) + INTERVAL_MS
        if len(rows) < OI_LIMIT:
            break
    return out


def parse_series(klines: list, oi_rows: list[dict]) -> list[dict]:
    oi_by_ts = {int(r["timestamp"]): float(r.get("sumOpenInterestValue") or 0) for r in oi_rows}
    series = []
    for row in klines:
        ts_ms = int(row[0])
        oi_val = oi_by_ts.get(ts_ms)
        if oi_val is None:
            continue
        quote_volume = float(row[7])
        taker_buy_quote = float(row[10])
        series.append({
            "ts": datetime.fromtimestamp(ts_ms / 1000, timezone.utc),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]),
            "quote_volume": quote_volume,
            "cvd_delta": calc_cvd_delta(taker_buy_quote, quote_volume),
            "oi_value": oi_val,
        })
    return series


def pct(a: float, b: float) -> float:
    return (a - b) / b * 100 if b > 0 else 0.0


def neutral_liquidity(row: dict) -> dict:
    depth_total = max(row["quote_volume"] * 4, row["oi_value"] / 30, 1.0)
    bid = depth_total / 2
    ask = depth_total / 2
    return {
        "bid_depth_1": bid,
        "ask_depth_1": ask,
        "oi_depth_ratio_1": row["oi_value"] / depth_total,
        "slippage_buy_100k": 1.0,
        "slippage_sell_100k": 1.0,
    }


def _retire_latest_signal(active_by_id: dict, signal_id: int, symbol: str, closed_at: datetime):
    sig = active_by_id.get(signal_id)
    if not sig or sig["symbol"] != symbol or sig["status"] == "retired":
        return
    sig["status"] = "retired"
    sig["closed_at"] = closed_at


def run_symbol_backtest(symbol: str, series: list[dict], cfg: dict) -> dict:
    sm = SignalStateMachine(cfg["scorer.state_machine"])
    tracker = OiBuildTracker(
        start_threshold_pct=cfg["cleaner"]["oi_build_start_threshold_pct"],
        release_threshold_pct=cfg["cleaner"]["oi_build_release_threshold_pct"],
        min_bars=cfg["cleaner"]["oi_build_min_bars"],
    )
    hist = []
    signals = []
    active_by_id = {}
    signal_id = 0

    for idx, row in enumerate(series):
        quote_hist = [h["quote_volume"] for h in hist]
        windows = cfg["cleaner"]["vol_zscore_windows"]
        zscores = [calc_vol_zscore(row["quote_volume"], quote_hist[-w:]) for w in windows]
        tracker.update(row["oi_value"], row["close"], row["quote_volume"])
        liq = neutral_liquidity(row)
        prev_close_15m = hist[-3]["close"] if len(hist) >= 3 else row["close"]
        cvd_mean = sum(abs(h["cvd_delta"]) for h in hist[-288:]) / max(1, min(len(hist), 288))
        prev_rates = [0.0, 0.0]
        ask_depth_hist = [h["ask_depth_1"] for h in hist[-3:]]
        wick_history = [
            {"open": h["open"], "high": h["high"], "low": h["low"], "close": h["close"]}
            for h in hist[-12:]
        ]
        tick = {
            "oi_change_5m_pct": pct(row["oi_value"], hist[-1]["oi_value"]) if len(hist) >= 1 else 0,
            "oi_change_15m_pct": pct(row["oi_value"], hist[-3]["oi_value"]) if len(hist) >= 3 else 0,
            "oi_change_1h_pct": pct(row["oi_value"], hist[-12]["oi_value"]) if len(hist) >= 12 else 0,
            "vol_zscore_6h": zscores[0],
            "vol_zscore_12h": zscores[1],
            "vol_zscore_24h": zscores[2],
            "cvd_delta": row["cvd_delta"],
            "cvd_mean_24h": cvd_mean,
            "price_change_15m_pct": pct(row["close"], prev_close_15m),
            "funding_rate": 0.0,
            "prev_funding_rates": prev_rates,
            "close": row["close"],
            "oi_build_vwap": tracker.vwap,
            "high_24h": max([h["high"] for h in hist[-288:]] + [row["high"]]),
            "low_24h": min([h["low"] for h in hist[-288:]] + [row["low"]]),
            "oi_value": row["oi_value"],
            "ask_depth_1_history": ask_depth_hist,
            "wick_history": wick_history,
            "oi_change_after_wick_pct": 0,
            "quote_volume": row["quote_volume"],
            **liq,
        }
        opp, opp_labels = calc_opportunity(tick, cfg["scorer.opportunity_weights"])
        sbr, sbr_labels = calc_short_build_risk(tick, cfg["scorer.short_build_weights"])
        ctl, ctl_labels = calc_control_risk(tick, cfg["scorer.control_risk_weights"])
        ps = calc_position_safety(sbr, ctl)
        labels = sorted(set(opp_labels + sbr_labels + ctl_labels))
        result = sm.step(symbol, opp, sbr, ctl, row["close"], row["ts"])
        if result.transition in ("watching->candidate", "watching->risk_alert"):
            signal_id += 1
            sig = {
                "id": signal_id,
                "symbol": symbol,
                "signal_type": result.signal_type,
                "status": result.new_status,
                "first_seen_at": row["ts"],
                "entry_price": row["close"],
                "max_price_after": row["close"],
                "min_price_after": row["close"],
                "max_return_pct": 0.0,
                "min_return_pct": 0.0,
                "opp": opp,
                "sbr": sbr,
                "ctl": ctl,
                "ps": ps,
                "labels": labels,
                "explanation": build_explanation(tick, labels),
            }
            signals.append(sig)
            active_by_id[signal_id] = sig
        elif result.transition and result.new_status == "retired":
            _retire_latest_signal(active_by_id, signal_id, symbol, row["ts"])

        for sig in active_by_id.values():
            if sig["status"] == "retired":
                continue
            sig["max_price_after"] = max(sig["max_price_after"], row["high"])
            sig["min_price_after"] = min(sig["min_price_after"], row["low"])
            sig["max_return_pct"] = (sig["max_price_after"] / sig["entry_price"] - 1) * 100
            sig["min_return_pct"] = (sig["min_price_after"] / sig["entry_price"] - 1) * 100

        hist.append({**row, **liq})
        if len(hist) > 300:
            hist = hist[-300:]

    opp_pct = cfg["scorer.thresholds"]["opportunity_hit_pct"]
    early_pct = cfg["scorer.thresholds"].get("opportunity_early_hit_pct", 6.0)
    full_24h_pct = cfg["scorer.thresholds"].get("opportunity_24h_full_hit_pct", 12.0)
    risk_pct = cfg["scorer.thresholds"]["risk_hit_pct"]
    for sig in signals:
        sig_for_hit = {
            "signal_type": sig["signal_type"],
            "max_return_pct": sig["max_return_pct"],
            "min_return_pct": sig["min_return_pct"],
        }
        sig["hit_4h"] = judge_hit(sig_for_hit, "4h", opp_pct, risk_pct, early_pct, full_24h_pct)
        sig["hit_24h"] = judge_hit(sig_for_hit, "24h", opp_pct, risk_pct, early_pct, full_24h_pct)
        sig["first_seen_at"] = sig["first_seen_at"].isoformat()
        if "closed_at" in sig:
            sig["closed_at"] = sig["closed_at"].isoformat()
    total_return = pct(series[-1]["close"], series[0]["close"]) if len(series) >= 2 else 0
    max_runup = pct(max(r["high"] for r in series), series[0]["close"]) if series else 0
    return {
        "symbol": symbol,
        "bars": len(series),
        "week_return_pct": total_return,
        "max_runup_pct": max_runup,
        "signals": signals,
    }


def summarize(results: list[dict]) -> dict:
    all_signals = [s for r in results for s in r["signals"]]
    by_type = defaultdict(list)
    for sig in all_signals:
        by_type[sig["signal_type"]].append(sig)
    summary = {
        "symbols": len(results),
        "signals": len(all_signals),
        "hit_4h": sum(s["hit_4h"].endswith("hit") if isinstance(s["hit_4h"], str) else False for s in all_signals),
        "hit_24h": sum(s["hit_24h"].endswith("hit") if isinstance(s["hit_24h"], str) else False for s in all_signals),
        "avg_max_return_pct": sum(s["max_return_pct"] for s in all_signals) / len(all_signals) if all_signals else 0,
        "avg_min_return_pct": sum(s["min_return_pct"] for s in all_signals) / len(all_signals) if all_signals else 0,
        "by_type": {},
    }
    for signal_type, rows in by_type.items():
        summary["by_type"][signal_type] = {
            "signals": len(rows),
            "hit_4h": sum(s["hit_4h"].endswith("hit") if isinstance(s["hit_4h"], str) else False for s in rows),
            "hit_24h": sum(s["hit_24h"].endswith("hit") if isinstance(s["hit_24h"], str) else False for s in rows),
            "avg_max_return_pct": sum(s["max_return_pct"] for s in rows) / len(rows),
            "avg_min_return_pct": sum(s["min_return_pct"] for s in rows) / len(rows),
        }
    return summary


def write_report(path: Path, title: str, symbols: list[str], results: list[dict], summary: dict):
    lines = [f"# {title}", "", f"Symbols: {', '.join(symbols)}", ""]
    lines += [
        "## Summary",
        "",
        f"- Symbols tested: {summary['symbols']}",
        f"- Signals: {summary['signals']}",
        f"- 4h hits: {summary['hit_4h']}",
        f"- 24h hits: {summary['hit_24h']}",
        f"- Avg max return after signal: {summary['avg_max_return_pct']:.2f}%",
        f"- Avg min return after signal: {summary['avg_min_return_pct']:.2f}%",
        "",
        "## By Type",
        "",
    ]
    for typ, data in summary["by_type"].items():
        lines.append(
            f"- {typ}: signals={data['signals']}, 4h_hits={data['hit_4h']}, "
            f"24h_hits={data['hit_24h']}, avg_max={data['avg_max_return_pct']:.2f}%, "
            f"avg_min={data['avg_min_return_pct']:.2f}%"
        )
    lines += [
        "",
        "## Largest Runups",
        "",
    ]
    for r in sorted(results, key=lambda x: x["max_runup_pct"], reverse=True)[:10]:
        lines.append(
            f"- {r['symbol']}: week_return={r['week_return_pct']:.2f}%, "
            f"max_runup={r['max_runup_pct']:.2f}%, signals={len(r['signals'])}"
        )
    lines += [
        "",
        "## Backtest Limits",
        "",
        "- Historical Binance 50-level order book snapshots are not available from the REST API.",
        "- This run uses real 5m klines and real open-interest history, but neutral liquidity placeholders.",
        "- Control-risk and slippage labels should be treated as unavailable in this report.",
        "- Funding is set to neutral for 5m ticks; funding-trend labels are not validated here.",
    ]
    path.write_text("\n".join(lines) + "\n")


async def run(args):
    cfg = load_config(args.config)
    timeout = httpx.Timeout(30.0)
    limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)
    async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:
        small, gainers, tickers = await choose_symbols(client, cfg, args.small, args.gainers)
        selected = small if args.mode == "small" else gainers
        if args.mode == "combined":
            selected = list(dict.fromkeys(small + gainers))
        server = await request(client, "/fapi/v1/time")
        end_ms = (int(server["serverTime"]) // INTERVAL_MS) * INTERVAL_MS
        start_ms = end_ms - args.days * 24 * 60 * 60 * 1000
        sem = asyncio.Semaphore(args.concurrency)

        async def fetch_one(symbol: str):
            async with sem:
                klines, oi_rows = await asyncio.gather(
                    fetch_klines(client, symbol, start_ms, end_ms),
                    fetch_oi(client, symbol, start_ms, end_ms),
                )
                series = parse_series(klines, oi_rows)
                return run_symbol_backtest(symbol, series, cfg)

        results = await asyncio.gather(*(fetch_one(s) for s in selected))

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    payload = {
        "mode": args.mode,
        "days": args.days,
        "small_symbols": small,
        "gainer_symbols": gainers,
        "ticker_snapshot": {s: tickers[s] for s in set(small + gainers) if s in tickers},
        "results": results,
        "summary": summarize(results),
    }
    json_path = out_dir / f"backtest-{args.mode}-{stamp}.json"
    md_path = out_dir / f"backtest-{args.mode}-{stamp}.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    write_report(md_path, f"OI Radar Research Backtest ({args.mode})", selected, results, payload["summary"])
    print(json.dumps({
        "json": str(json_path),
        "report": str(md_path),
        "symbols": selected,
        "summary": payload["summary"],
    }, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--mode", choices=["small", "gainers", "combined"], default="small")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--small", type=int, default=30)
    parser.add_argument("--gainers", type=int, default=10)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--output-dir", default="reports")
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
