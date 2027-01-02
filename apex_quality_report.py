"""Reproducible, research-only multi-asset quality audit of fixed VCP-RS rules.

Run against an extracted NASIMI APEX VCP-RS research artifact:
    python apex_quality_report.py --data-dir vcp-rs-research --output quality.json

Calendar-aligned windows, unchanged strategy across periods, baseline and
stress costs. No model fitting, network requests, credentials, alerts or orders.
Previously inspected history is retrospective, not an untouched holdout.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
from statistics import mean

from apex_live_backtest import _apply_signal_cooldown, _metric_block, _simulate, _validate, load_candles
from apex_vcp_rs import generate_vcp_rs_events
from apex_select import filter_select_events

BAR_MS = 900_000
DAY_MS = 86_400_000
# Fixed costs per side, illustrative assumptions and not venue/account quotes.
COSTS = {"base": (5.0, 5.0), "stress": (10.0, 10.0)}
TARGET = "target2"  # preserve the originally researched fixed 3R target
# Research screening thresholds proposed before running corrected results.
# Passing them only makes a model eligible for additional prospective evidence.
GATES = {"min_trades": 100, "min_expectancy_r": 0.10, "min_profit_factor_r": 1.20,
         "min_recent_90d_trades": 25}


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def pooled_metrics(trades):
    """Equal-weight trade-level R, NOT a portfolio return (assets may overlap)."""
    rs = [float(t["net_r"]) for t in trades]
    exits = Counter(t["exit_reason"] for t in trades)
    closed = exits["TARGET"] + exits["STOP"] + exits["STOP_GAP"]
    losses = -sum(r for r in rs if r < 0)
    wins = sum(r for r in rs if r > 0)
    return {
        "trades": len(rs),
        "net_positive_pct": 100 * sum(r > 0 for r in rs) / len(rs) if rs else None,
        "target_first_pct": 100 * exits["TARGET"] / closed if closed else None,
        "target_hits": exits["TARGET"],
        "stop_hits": exits["STOP"] + exits["STOP_GAP"],
        "marked_at_window_end": exits["END_OF_DATA"],
        "expectancy_r": mean(rs) if rs else None,
        "profit_factor_r": wins / losses if losses else None,
    }


def evaluate_window(data, events, start, end, fee, slip):
    all_trades, per_asset = [], {}
    for symbol, bars in sorted(data.items()):
        timestamps = [int(b["timestamp"]) for b in bars]
        execution = bars[bisect_left(timestamps, start):bisect_left(timestamps, end)]
        selected = [(t, signal) for t, signal in events[symbol] if start <= t < end]
        accepted, cooldown_skipped = _apply_signal_cooldown(selected, key_mode="spot")
        diagnostics = {}
        trades = _simulate(execution, accepted, BAR_MS, fee, slip, TARGET, "signal",
                           diagnostics=diagnostics)
        all_trades.extend(trades)
        per_asset[symbol] = {
            **pooled_metrics(trades),
            "signals": len(selected), "cooldown_skipped": cooldown_skipped,
            "execution": diagnostics,
            "single_asset_compounded_return_pct": _metric_block(trades)["net_return_pct"],
            "single_asset_closed_trade_drawdown_pct": _metric_block(trades)["max_drawdown_pct"],
        }
    return {
        "start_utc": iso(start), "end_utc_exclusive": iso(end),
        "days": (end - start) / DAY_MS,
        "fee_bps_per_side": fee, "slippage_bps_per_side": slip,
        "pooled": pooled_metrics(all_trades),
        "signals": sum(a["signals"] for a in per_asset.values()),
        "assets": per_asset,
    }


def screening_gate(windows):
    base, stress = windows["full"]["base"]["pooled"], windows["full"]["stress"]["pooled"]
    recent = windows["recent_90d"]["base"]["pooled"]
    prior = windows["prior_90d"]["base"]["pooled"]
    checks = {
        "sample_size": base["trades"] >= GATES["min_trades"],
        "positive_material_expectancy": base["expectancy_r"] is not None and base["expectancy_r"] >= GATES["min_expectancy_r"],
        "profit_factor": base["profit_factor_r"] is not None and base["profit_factor_r"] >= GATES["min_profit_factor_r"],
        "stress_positive": stress["expectancy_r"] is not None and stress["expectancy_r"] > 0,
        "recent_sample": recent["trades"] >= GATES["min_recent_90d_trades"],
        "recent_positive": recent["expectancy_r"] is not None and recent["expectancy_r"] > 0,
        "prior_positive": prior["expectancy_r"] is not None and prior["expectancy_r"] > 0,
    }
    return {
        "thresholds": GATES, "checks": checks,
        "status": "PROSPECTIVE_RESEARCH_ONLY" if all(checks.values()) else "REJECT_FOR_DEPLOYMENT",
        "deployment_authorized": False,
    }


def build_report(root):
    root = Path(root)
    paths = sorted(root.glob("*/15m.csv"))
    if len(paths) < 2 or not (root / "BTCUSDT" / "15m.csv").is_file():
        raise ValueError("Expected BTCUSDT/15m.csv and at least one asset CSV")
    data, hashes = {}, {}
    for path in paths:
        symbol = path.parent.name
        data[symbol] = load_candles(path)
        _validate(data[symbol], symbol, duration_ms=BAR_MS)
        hashes[symbol] = hashlib.sha256(path.read_bytes()).hexdigest()
    benchmark = data.pop("BTCUSDT")
    series = [benchmark, *data.values()]
    # Require 80 common prior bars as indicator warmup before the first scored
    # signal and a genuinely aligned analysis window across all assets.
    start = max(int(rows[0]["timestamp"]) for rows in series) + 80 * BAR_MS
    end = min(int(rows[-1]["timestamp"]) + BAR_MS for rows in series)
    if end - start <= 180 * DAY_MS:
        raise ValueError("At least 180 days plus indicator warmup required for segmented audit")
    events, watches, select_events, select_counts = {}, {}, {}, {}
    for symbol, rows in data.items():
        events[symbol], watches[symbol] = generate_vcp_rs_events(rows, benchmark)
        select_events[symbol], select_counts[symbol] = filter_select_events(rows, benchmark, events[symbol])
        print(f"{symbol}: {len(events[symbol])} VCP, {len(select_events[symbol])} APEX Select signals", flush=True)
    periods = {
        "full": (start, end),
        "early": (start, end - 180 * DAY_MS),
        "prior_90d": (end - 180 * DAY_MS, end - 90 * DAY_MS),
        "recent_90d": (end - 90 * DAY_MS, end),
    }
    windows = {
        name: {cost: evaluate_window(data, events, a, b, *fees)
               for cost, fees in COSTS.items()}
        for name, (a, b) in periods.items()
    }
    select_windows = {
        name: {cost: evaluate_window(data, select_events, a, b, *fees)
               for cost, fees in COSTS.items()}
        for name, (a, b) in periods.items()
    }
    return {
        "strategy": "VCP_RS_RESEARCH_FIXED_V2",
        "market": "Binance Spot LONG only",
        "research_only": True,
        "historical_windows_are_not_untouched": True,
        "asset_count": len(data),
        "target": "fixed 3R from signal close",
        "data_sha256": hashes,
        "watch_counts": {s: sum(start <= w["timestamp"] + BAR_MS < end for w in rows) for s, rows in watches.items()},
        "windows": windows,
        "quality_gate": screening_gate(windows),
        "apex_select": {
            "description": "Exploratory VCP-RS + closed hourly bullish regimes + friction <= 0.25R",
            "filter_counts": select_counts,
            "windows": select_windows,
            "quality_gate": screening_gate(select_windows),
        },
        "limitations": [
            "Retrospective selected-symbol sample; not a point-in-time universe.",
            "No account or actual fills; fixed assumed fee and slippage.",
            "Assets can trade concurrently; pooled R is not portfolio return.",
            "No bid/ask or intrabar sequence; ambiguous bars use stop first.",
            "Windows start without positions; remaining positions marked at last close.",
            "Exact candle-open execution assumes no scheduler delay.",
            "This is not prospective validation and cannot establish future profitability.",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--output", default="quality.json")
    args = parser.parse_args()
    result = build_report(args.data_dir)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    for period, costs in result["windows"].items():
        print(period, {cost: window["pooled"] for cost, window in costs.items()})
    print("VCP quality gate:", result["quality_gate"]["status"])
    for period, costs in result["apex_select"]["windows"].items():
        print("APEX Select", period, {cost: window["pooled"] for cost, window in costs.items()})
    print("APEX Select quality gate:", result["apex_select"]["quality_gate"]["status"])


if __name__ == "__main__":
    main()
