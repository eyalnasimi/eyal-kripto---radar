"""Research-only apples-to-apples Spot comparison with timing/friction stress.

Inputs: an extracted Binance multi-asset artifact with SYMBOL/5m.csv and 15m.csv.
All models share exact assets, dates, execution candles, fixed signal targets,
cooldown, fees, and a planned-risk denominator. No alerts, orders or credentials.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
from statistics import mean

from apex_live_backtest import _apply_signal_cooldown, _simulate, _validate, load_candles
from apex_live_signals import spot_signal
from apex_quality_report import iso, pooled_metrics
from apex_retest import generate_retest_events
from apex_select import filter_select_events
from apex_vcp_rs import generate_vcp_rs_events

FIVE = 300_000
QUARTER = 900_000
DAY = 86_400_000
MODELS = ("SPOT_BASELINE", "RETEST", "VCP_RS", "APEX_SELECT")
TARGET = "target2"
BASE = (5.0, 5.0)
STRESS = (10.0, 10.0)
WARMUP = 60 * 60 * 60_000  # 60 completed hours; same warmup for every strategy


def check_aggregation(five, fifteen):
    """Check every complete overlapping 15m bar against its three 5m bars."""
    _validate(five, "5m source", duration_ms=FIVE)
    _validate(fifteen, "15m source", duration_ms=QUARTER)
    index = {int(r["timestamp"]): r for r in five}
    checked = 0
    for r in fifteen:
        t = int(r["timestamp"])
        if t < int(five[0]["timestamp"]) or t + 2 * FIVE > int(five[-1]["timestamp"]):
            continue
        bars = [index[t + j * FIVE] for j in range(3)]
        expected = {"open": bars[0]["open"], "close": bars[-1]["close"],
                    "high": max(b["high"] for b in bars),
                    "low": min(b["low"] for b in bars),
                    "volume": sum(b["volume"] for b in bars)}
        for key, value in expected.items():
            if not math.isclose(float(value), float(r[key]), rel_tol=1e-6 if key == "volume" else 1e-9,
                                abs_tol=1e-9):
                raise ValueError(f"Cross-timeframe mismatch at {t}: {key}")
        checked += 1
    if not checked:
        raise ValueError("No overlapping complete 15m bars")
    return checked


def baseline_events(five, fifteen):
    """Current Spot rule replica at ideal aligned 15m observation slots."""
    by_open = {int(b["timestamp"]): i for i, b in enumerate(fifteen)}
    out = []
    for i, bar in enumerate(five[:-1]):
        close_ms = int(bar["timestamp"]) + FIVE
        if close_ms % QUARTER:
            continue
        j = by_open.get(close_ms - QUARTER)
        if j is None:
            continue
        signal = spot_signal(five[max(0, i - 59):i+1], fifteen[max(0, j - 59):j+1])
        if signal:
            out.append((close_ms, {**signal, "signal_index": i}))
    return out


def filter_observation_slots(events, every_minutes, phase):
    """Thin available alerts, not a literal replay of the stateful scheduler.

    Every phase (15m increments) is tested separately. Never pool phases as
    independent trades; they are alternative observations of the same history.
    """
    if every_minutes < 15 or every_minutes % 15 or not 0 <= phase < every_minutes // 15:
        raise ValueError("Invalid sparse observation scenario")
    return [(ts, s) for ts, s in events if (ts // QUARTER) % (every_minutes // 15) == phase]


def prepare_delayed_events(bars, events, delay_minutes, target_key=TARGET):
    """A delayed order is canceled if stop/target has already been touched.

    Uses only completed waiting-period candles available at the delayed entry.
    Fixed stop and target never move to make a stale entry look better.
    """
    if delay_minutes < 0 or delay_minutes % 5:
        raise ValueError("delay must be a non-negative multiple of 5 minutes")
    index = {int(row["timestamp"]): i for i, row in enumerate(bars)}
    out, diag = [], {"stale_before_entry": 0, "outside_window": 0}
    for close_ms, signal in events:
        entry_time = int(close_ms) + delay_minutes * 60_000
        first, last = index.get(int(close_ms)), index.get(entry_time)
        if first is None or last is None:
            diag["outside_window"] += 1
            continue
        stop, target = float(signal["stop"]), float(signal[target_key])
        direction = signal["direction"]
        if direction not in ("LONG", "SHORT"):
            raise ValueError("Invalid direction")
        if direction == "LONG":
            stale = any(float(b["low"]) <= stop or float(b["high"]) >= target
                        for b in bars[first:last])
        else:
            stale = any(float(b["high"]) >= stop or float(b["low"]) <= target
                        for b in bars[first:last])
        if stale:
            diag["stale_before_entry"] += 1
            continue
        out.append((entry_time, signal))
    return out, diag


def normalize_to_planned_r(trades, bars, entries):
    """Use original signal price risk, not a changed denominator due to delay."""
    signals = dict(entries)
    out = []
    for trade in trades:
        entry_time = int(bars[int(trade["entry_index"])]["timestamp"])
        signal = signals[entry_time]
        planned_risk = abs(float(signal["signal_close"]) - float(signal["stop"]))
        if not math.isfinite(planned_risk) or planned_risk <= 0:
            raise ValueError("Invalid planned risk")
        net_price = float(trade["entry"]) * float(trade["net_return_pct"]) / 100
        out.append({**trade, "actual_entry_r": trade["net_r"], "net_r": net_price / planned_risk,
                    "planned_risk": planned_risk})
    return out


def evaluate(data, events, start, end, *, fee=5.0, slip=5.0, delay=0, cadence=15, phase=0,
             target_key=TARGET, key_mode="spot", trade_adjuster=None):
    all_trades, asset_metrics = [], {}
    for symbol, entire in sorted(data.items()):
        stamps = [int(r["timestamp"]) for r in entire]
        bars = entire[bisect_left(stamps, start):bisect_left(stamps, end)]
        raw = [(t, s) for t, s in events[symbol] if start <= t < end]
        observed = filter_observation_slots(raw, cadence, phase)
        accepted, cooldown = _apply_signal_cooldown(observed, key_mode=key_mode)
        ready, waiting = prepare_delayed_events(bars, accepted, delay, target_key)
        exec_diag = {}
        trades = _simulate(bars, ready, FIVE, fee, slip, target_key, "signal", diagnostics=exec_diag)
        if trade_adjuster is not None:
            trades = trade_adjuster(symbol, bars, trades)
        normalized = normalize_to_planned_r(trades, bars, ready)
        all_trades.extend(normalized)
        asset_metrics[symbol] = {**pooled_metrics(normalized),
                                 "eligible_signals": len(raw), "observed": len(observed),
                                 "cooldown_skipped": cooldown, **waiting, **exec_diag}
    keys = ("eligible_signals", "observed", "cooldown_skipped", "stale_before_entry",
            "outside_window", "invalid_entry", "occupied", "no_execution_bar")
    return {"pooled": pooled_metrics(all_trades),
            "by_direction": {d: pooled_metrics([t for t in all_trades if t["direction"]==d])
                             for d in sorted({t["direction"] for t in all_trades})},
            "funding": {"settlements_applied": sum(t.get("funding_events",0) for t in all_trades),
                        "mean_trade_funding_pct": mean(t.get("funding_estimated_pct",0) for t in all_trades)
                        if trade_adjuster is not None and all_trades else None},
            "diagnostics": {k: sum(a[k] for a in asset_metrics.values()) for k in keys},
            "assets": asset_metrics}


def phase_summary(phases):
    counts = [p["pooled"]["trades"] for p in phases]
    vals = [p["pooled"]["expectancy_r"] for p in phases if p["pooled"]["expectancy_r"] is not None]
    observed = [p["diagnostics"]["observed"] for p in phases]
    return {"phase_count": len(phases), "min_trades": min(counts), "max_trades": max(counts),
            "min_observed": min(observed), "max_observed": max(observed),
            "min_expectancy_r": min(vals) if vals else None, "max_expectancy_r": max(vals) if vals else None,
            "all_phases_positive": len(vals) == len(phases) and all(v > 0 for v in vals),
            "phases": phases}


def run_model(data, events, start, end, key_mode="spot", trade_adjuster=None):
    def run(a=start, b=end, **kw):
        return evaluate(data, events, a, b, key_mode=key_mode, trade_adjuster=trade_adjuster, **kw)
    mid = ((start + end) // 2 // QUARTER) * QUARTER
    return {
        "ideal": run(),
        "cost_stress": run(fee=STRESS[0], slip=STRESS[1]),
        "delay_5m": run(delay=5),
        "delay_15m": run(delay=15),
        "combined_stress": run(fee=STRESS[0], slip=STRESS[1], delay=15),
        "target_2R_sensitivity": run(target_key="target1"),
        "early_half": run(start, mid),
        "recent_half": run(mid, end),
        "sparse_45m": phase_summary([run(cadence=45, phase=p) for p in range(3)]),
        "sparse_60m": phase_summary([run(cadence=60, phase=p) for p in range(4)]),
    }


def screen(result):
    ideal = result["ideal"]["pooled"]
    checks = {
        "minimum_100_simulations": ideal["trades"] >= 100,
        "mean_at_least_0_10_planned_R": ideal["expectancy_r"] is not None and ideal["expectancy_r"] >= .10,
        "profit_factor_at_least_1_20": ideal["profit_factor_r"] is not None and ideal["profit_factor_r"] >= 1.20,
        "cost_and_timing_stress_positive": all(result[name]["pooled"]["expectancy_r"] is not None
            and result[name]["pooled"]["expectancy_r"] > 0 for name in
            ("cost_stress", "delay_5m", "delay_15m", "combined_stress", "early_half", "recent_half")),
        "sparse_phases_positive": result["sparse_45m"]["all_phases_positive"] and result["sparse_60m"]["all_phases_positive"],
    }
    return {"checks": checks, "status": "ELIGIBLE_FOR_PROSPECTIVE_RESEARCH_ONLY" if all(checks.values()) else "REJECT_FOR_DEPLOYMENT",
            "deployment_authorized": False}


def build_report(root):
    root = Path(root)
    five, fifteen, hashes, integrity = {}, {}, {}, {}
    for p in sorted(root.glob("*/5m.csv")):
        symbol, q = p.parent.name, p.parent / "15m.csv"
        if not q.is_file():
            raise ValueError(f"Missing 15m series for {symbol}")
        five[symbol], fifteen[symbol] = load_candles(p), load_candles(q)
        integrity[symbol] = check_aggregation(five[symbol], fifteen[symbol])
        hashes[symbol] = {r.name: hashlib.sha256(r.read_bytes()).hexdigest() for r in (p, q)}
    if "BTCUSDT" not in five or len(five) < 2:
        raise ValueError("BTC benchmark and at least one alt asset are required")
    all_series = list(five.values()) + list(fifteen.values())
    latest_start = max(int(rows[0]["timestamp"]) for rows in all_series)
    start = ((latest_start + WARMUP + QUARTER - 1) // QUARTER) * QUARTER
    end = min([int(rows[-1]["timestamp"]) + FIVE for rows in five.values()] +
              [int(rows[-1]["timestamp"]) + QUARTER for rows in fifteen.values()])
    end = end // QUARTER * QUARTER
    if end - start < 30 * DAY:
        raise ValueError("At least 30 common days after warmup required")
    benchmark = fifteen.pop("BTCUSDT")
    five.pop("BTCUSDT")
    events = {name: {} for name in MODELS}
    for symbol in sorted(five):
        f, q = five[symbol], fifteen[symbol]
        events["SPOT_BASELINE"][symbol] = baseline_events(f, q)
        vcp, _ = generate_vcp_rs_events(q, benchmark)
        events["VCP_RS"][symbol] = vcp
        events["APEX_SELECT"][symbol], _ = filter_select_events(q, benchmark, vcp)
        events["RETEST"][symbol] = generate_retest_events(f, q)
        print(symbol, {n: len(events[n][symbol]) for n in MODELS}, flush=True)
    results = {}
    for model in MODELS:
        results[model] = run_model(five, events[model], start, end)
        results[model]["gate"] = screen(results[model])
        print(model, results[model]["ideal"]["pooled"], results[model]["gate"]["status"], flush=True)
    return {
        "market": "BINANCE_SPOT_LONG", "research_only": True, "untouched_holdout": False,
        "start_utc": iso(start), "end_utc_exclusive": iso(end), "days": (end-start)/DAY,
        "symbols": sorted(five), "benchmark": "BTCUSDT", "aligned_15m_bars_checked": integrity,
        "input_sha256": hashes, "primary_target": "fixed 3R from original signal",
        "risk_normalization": "net price profit/loss over original signal stop distance; not portfolio returns",
        "results": results,
        "assumptions": ["5m execution for all four models; ambiguous stop and target => stop first.",
                        "5+5 bps per side base costs, 10+10 bps stress, fixed approximations.",
                        "Sparse phases thin precomputed signals; not exact replay of stateful scans or GitHub scheduling.",
                        "Delayed fills canceled if stop or target was touched during waiting; no repositioned target.",
                        "Previously inspected history and selected assets; no out-of-sample proof.",
                        "Baseline is a candle-close replica, not exact ticker/orderbook-based alerts from production.",
                        "No positions carried across independently evaluated halves."],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir", required=True)
    p.add_argument("--output", default="comparison.json")
    args = p.parse_args()
    result = build_report(args.data_dir)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
