"""Backtest the actual APEX live signal rules on aligned closed candles.

CSV inputs are produced by apex_data_downloader.py. Timestamps are candle OPEN
times in milliseconds. Signals are evaluated only when the relevant timeframe
candle has closed; simulated entry is the next execution candle open.
One position at a time. Stops win same-candle stop/target ambiguity.
No live orders, Telegram, account credentials, or network access.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from apex_live_signals import spot_signal, okx_signal


def _close_time(candle, duration_ms):
    return int(candle["timestamp"]) + duration_ms


def _validate(rows, label, duration_ms=None):
    if len(rows) < 60:
        raise ValueError(f"{label}: at least 60 candles are required")
    previous = None
    for row in rows:
        ts = int(row["timestamp"])
        if previous is not None and ts <= previous:
            raise ValueError(f"{label}: timestamps must be strictly increasing")
        if duration_ms is not None and (ts % duration_ms or
                (previous is not None and ts - previous != duration_ms)):
            raise ValueError(f"{label}: missing or misaligned candle at {ts}")
        previous = ts
        o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        volume = float(row["volume"])
        if (not all(math.isfinite(x) for x in (o, h, l, c, volume)) or volume < 0
                or min(o, h, l, c) <= 0 or h < max(o, c, l) or l > min(o, c)):
            raise ValueError(f"{label}: invalid OHLC values at {ts}")



def _apply_signal_cooldown(signal_events, cooldown_ms=60 * 60_000, key_mode="spot"):
    """Apply the live scanner's one-hour notification cooldown to signal events.

    Spot keys are symbol/direction/stage; this single-symbol backtest therefore
    uses direction/stage. OKX keys are contract/direction; this uses direction.
    Events suppressed by an active simulated position still consume cooldown,
    matching the live scanner, which sends alerts independently of open positions.
    """
    if cooldown_ms < 0:
        raise ValueError("cooldown_ms must be non-negative")
    if key_mode not in ("spot", "okx"):
        raise ValueError("key_mode must be spot or okx")
    last_seen = {}
    accepted, skipped = [], 0
    for timestamp, signal in sorted(signal_events, key=lambda item: int(item[0])):
        direction = signal["direction"]
        key = (direction, signal.get("stage", "CONFIRMED")) if key_mode == "spot" else direction
        previous = last_seen.get(key)
        if previous is not None and int(timestamp) - previous < cooldown_ms:
            skipped += 1
            continue
        accepted.append((timestamp, signal))
        last_seen[key] = int(timestamp)
    return accepted, skipped


def _metric_block(trades):
    if not trades:
        return {"trade_count": 0, "win_rate_pct": 0.0, "net_return_pct": 0.0,
                "expectancy_r": 0.0, "profit_factor": 0.0, "max_drawdown_pct": 0.0}
    rs = [float(t["net_r"]) for t in trades]
    wins, losses = [r for r in rs if r > 0], [r for r in rs if r < 0]
    factor = sum(wins) / abs(sum(losses)) if losses else (None if wins else 0.0)
    equity = peak = 1.0
    drawdown = 0.0
    for trade in trades:
        equity *= 1 + float(trade["net_return_pct"]) / 100
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak if peak else 0.0)
    return {
        "trade_count": len(trades),
        "win_rate_pct": len(wins) / len(trades) * 100,
        "net_return_pct": (equity - 1) * 100,
        "expectancy_r": sum(rs) / len(rs),
        "profit_factor": factor,
        "max_drawdown_pct": drawdown * 100,
    }


def _group_metrics(trades, key_fn):
    groups = {}
    for trade in trades:
        key = key_fn(trade)
        if key is not None:
            groups.setdefault(str(key), []).append(trade)
    return {key: _metric_block(items) for key, items in sorted(groups.items())}


def _simulate(execution_candles, signal_events, duration_ms, fee_bps, slippage_bps, target_key, target_anchor="signal", *, diagnostics=None):
    """Enter at the next candle open, then evaluate that candle's full range."""
    if (not math.isfinite(fee_bps) or not math.isfinite(slippage_bps)
            or min(fee_bps, slippage_bps) < 0 or max(fee_bps, slippage_bps) >= 10_000):
        raise ValueError("fees and slippage must be finite and between 0 and 10,000 bps")
    if target_key not in ("target1", "target2"):
        raise ValueError("invalid target key")
    if target_anchor not in ("signal", "fill"):
        raise ValueError("target_anchor must be signal or fill")
    fee, slip = fee_bps / 10000.0, slippage_bps / 10000.0
    event_times = [int(t) for t, _ in signal_events]
    if len(event_times) != len(set(event_times)):
        raise ValueError("Only one signal event is allowed per execution candle")
    events = {int(t): s for t, s in signal_events}
    trades, active = [], None
    if diagnostics is None:
        diagnostics = {}
    diagnostics.update({"invalid_entry": 0, "occupied": 0, "no_execution_bar": len(set(events) - {int(b["timestamp"]) for b in execution_candles})})

    for i, bar in enumerate(execution_candles):
        ts = int(bar["timestamp"])
        o, h, l, c = (float(bar[k]) for k in ("open", "high", "low", "close"))

        # A signal timestamp equals the opening timestamp of its next execution bar.
        signal = events.get(ts)
        if active is not None and signal is not None:
            diagnostics["occupied"] += 1
        if active is None and signal is not None:
            direction = signal["direction"]
            if direction not in ("LONG", "SHORT"):
                raise ValueError("invalid signal direction")
            entry = o * (1 + slip if direction == "LONG" else 1 - slip)
            stop = float(signal["stop"])
            valid = 0 < stop < min(o, entry) if direction == "LONG" else stop > max(o, entry) > 0
            if not valid or not math.isfinite(stop):
                diagnostics["invalid_entry"] += 1
            else:
                if target_anchor == "fill":
                    # Preserve the selected R multiple from the simulated fill.
                    risk = abs(entry - stop)
                    reward_multiple = 2.0 if target_key == "target1" else 3.0
                    target = (entry + reward_multiple * risk if direction == "LONG"
                              else entry - reward_multiple * risk)
                else:
                    # Match the live alert: stop and target remain fixed from signal close.
                    target = float(signal[target_key])
                # Reject stale signals whose fixed target is already crossed at entry,
                # or an impossible/non-positive target. Never claim a target fill
                # at a price that was already behind the actual entry.
                target_valid = (target > entry if direction == "LONG" else 0 < target < entry)
                if not math.isfinite(target) or not target_valid:
                    diagnostics["invalid_entry"] += 1
                    continue
                active = {
                    "signal_timestamp": signal.get("signal_timestamp"),
                    "signal_index": signal.get("signal_index"),
                    "entry_index": i, "direction": direction,
                    "stage": signal.get("stage", "CONFIRMED"),
                    "entry": entry, "stop": stop, "target": target,
                    "score": signal.get("score"),
                    "volume_ratio": signal.get("volume_ratio"),
                    "rsi": signal.get("rsi"),
                }

        # The newly opened position is exposed to the full entry candle range.
        if active is None:
            continue
        direction = active["direction"]
        if direction == "LONG":
            gap = o <= active["stop"]
            hit_stop, hit_target = l <= active["stop"], h >= active["target"]
        else:
            gap = o >= active["stop"]
            hit_stop, hit_target = h >= active["stop"], l <= active["target"]

        if gap or hit_stop or hit_target:
            if gap:
                raw_exit, reason = o, "STOP_GAP"
            elif hit_stop:
                raw_exit, reason = active["stop"], "STOP"
            else:
                raw_exit, reason = active["target"], "TARGET"
        elif i == len(execution_candles) - 1:
            raw_exit, reason = c, "END_OF_DATA"
        else:
            continue

        exit_price = raw_exit * (1 - slip if direction == "LONG" else 1 + slip)
        gross = ((exit_price - active["entry"]) / active["entry"] if direction == "LONG"
                 else (active["entry"] - exit_price) / active["entry"])
        net = gross - 2 * fee
        risk = abs(active["entry"] - active["stop"]) / active["entry"]
        trades.append({
            **active, "exit_index": i, "exit": exit_price,
            "exit_reason": reason, "net_return_pct": net * 100,
            "net_r": net / risk if risk else 0.0,
        })
        active = None

    return trades

def _summary(trades):
    result = _metric_block(trades)
    result.update({
        "by_stage": _group_metrics(trades, lambda t: t.get("stage", "UNKNOWN")),
        "by_direction": _group_metrics(trades, lambda t: t.get("direction", "UNKNOWN")),
        "by_score": _group_metrics(
            trades,
            lambda t: ("<60" if t.get("score") is not None and t["score"] < 60 else
                       "60-79" if t.get("score") is not None and t["score"] < 80 else
                       "80-89" if t.get("score") is not None and t["score"] < 90 else
                       "90-100" if t.get("score") is not None else None)),
        "by_volume_ratio": _group_metrics(
            trades,
            lambda t: ("<1.2" if t.get("volume_ratio") is not None and t["volume_ratio"] < 1.2 else
                       "1.2-1.49" if t.get("volume_ratio") is not None and t["volume_ratio"] < 1.5 else
                       "1.5-1.99" if t.get("volume_ratio") is not None and t["volume_ratio"] < 2.0 else
                       "2.0+" if t.get("volume_ratio") is not None else None)),
    })
    return result


def backtest_spot(candles_5m, candles_15m, fee_bps=5.0, slippage_bps=5.0, target_key="target1", target_anchor="signal"):
    _validate(candles_5m, "Binance 5m", duration_ms=300_000)
    _validate(candles_15m, "Binance 15m", duration_ms=900_000)
    if target_key not in ("target1", "target2"):
        raise ValueError("target_key must be target1 or target2")
    events, j = [], 0
    for i, c5 in enumerate(candles_5m[:-1]):
        close_ms = _close_time(c5, 5 * 60_000)
        # The live workflow runs every 15 minutes; do not create extra 5m-only signals.
        if close_ms % (15 * 60_000) != 0:
            continue
        while j + 1 < len(candles_15m) and _close_time(candles_15m[j + 1], 15 * 60_000) <= close_ms:
            j += 1
        if _close_time(candles_15m[j], 15 * 60_000) != close_ms:
            continue
        signal = spot_signal(candles_5m[:i + 1], candles_15m[:j + 1])
        if signal:
            signal["signal_index"] = i
            events.append((close_ms, signal))
    filtered_events, cooldown_skipped = _apply_signal_cooldown(events, key_mode="spot")
    trades = _simulate(candles_5m, filtered_events, 5 * 60_000, fee_bps, slippage_bps, target_key, target_anchor)
    return {"market": "BINANCE_SPOT", "target_used": target_key, "target_anchor": target_anchor, "trades": trades,
            "signals_generated": len(events), "signals_after_cooldown": len(filtered_events),
            "signals_skipped_cooldown": cooldown_skipped, "summary": _summary(trades)}


def backtest_okx(candles_5m, candles_15m, fee_bps=5.0, slippage_bps=5.0, target_key="target1", target_anchor="signal"):
    _validate(candles_5m, "OKX 5m", duration_ms=300_000)
    _validate(candles_15m, "OKX 15m", duration_ms=900_000)
    if target_key not in ("target1", "target2"):
        raise ValueError("target_key must be target1 or target2")
    events, i = [], 0
    for j, c15 in enumerate(candles_15m[:-1]):
        close_ms = _close_time(c15, 15 * 60_000)
        while i + 1 < len(candles_5m) and _close_time(candles_5m[i + 1], 5 * 60_000) <= close_ms:
            i += 1
        if _close_time(candles_5m[i], 5 * 60_000) != close_ms:
            continue
        signal = okx_signal(candles_5m[:i + 1], candles_15m[:j + 1])
        if signal:
            signal["signal_index"] = j
            events.append((close_ms, signal))
    filtered_events, cooldown_skipped = _apply_signal_cooldown(events, key_mode="okx")
    trades = _simulate(candles_15m, filtered_events, 15 * 60_000, fee_bps, slippage_bps, target_key, target_anchor)
    return {"market": "OKX_SWAP", "target_used": target_key, "target_anchor": target_anchor, "funding_cost_included": False,
            "funding_note": "Funding not included: reliable historical funding series not supplied.",
            "signals_generated": len(events), "signals_after_cooldown": len(filtered_events),
            "signals_skipped_cooldown": cooldown_skipped,
            "trades": trades, "summary": _summary(trades)}


def load_candles(path):
    import csv
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            item = {"timestamp": int(row["timestamp"])}
            item.update({k: float(row[k]) for k in ("open", "high", "low", "close", "volume")})
            rows.append(item)
    return rows


def main():
    parser = argparse.ArgumentParser(description="Backtest APEX live scanner rules")
    parser.add_argument("--market", choices=("spot", "okx"), required=True)
    parser.add_argument("--5m", dest="five", required=True)
    parser.add_argument("--15m", dest="fifteen", required=True)
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--target", choices=("target1", "target2"), default="target1")
    parser.add_argument("--target-anchor", choices=("signal", "fill"), default="signal",
                        help="signal matches fixed live-alert levels; fill recalculates target from actual simulated entry")
    parser.add_argument("--output", default="apex_live_backtest.json")
    args = parser.parse_args()
    if args.fee_bps < 0 or args.slippage_bps < 0:
        parser.error("fees and slippage must be non-negative")
    five, fifteen = load_candles(args.five), load_candles(args.fifteen)
    result = (backtest_spot if args.market == "spot" else backtest_okx)(
        five, fifteen, args.fee_bps, args.slippage_bps, args.target, args.target_anchor)
    Path(args.output).write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False),
                                 encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False, allow_nan=False))
    print("Saved:", args.output)


if __name__ == "__main__":
    main()

