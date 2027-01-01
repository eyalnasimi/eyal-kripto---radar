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
from pathlib import Path

from apex_data_downloader import load_csv if False else None
from apex_live_signals import spot_signal, okx_signal


def _close_time(candle, duration_ms):
    return int(candle["timestamp"]) + duration_ms


def _validate(rows, label):
    if len(rows) < 60:
        raise ValueError(f"{label}: at least 60 candles are required")
    previous = None
    for row in rows:
        ts = int(row["timestamp"])
        if previous is not None and ts <= previous:
            raise ValueError(f"{label}: timestamps must be strictly increasing")
        previous = ts
        o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        if min(o, h, l, c) <= 0 or h < max(o, c, l) or l > min(o, c):
            raise ValueError(f"{label}: invalid OHLC values at {ts}")


def _simulate(execution_candles, signal_events, duration_ms, fee_bps, slippage_bps, target_key):
    """signal_events: sorted tuples (signal_close_ms, signal dict)."""
    fee, slip = fee_bps / 10000.0, slippage_bps / 10000.0
    events = {int(t): s for t, s in signal_events}
    trades, active, event_index = [], None, 0

    for i, bar in enumerate(execution_candles):
        ts = int(bar["timestamp"])
        bar_close = ts + duration_ms
        o, h, l, c = (float(bar[k]) for k in ("open", "high", "low", "close"))

        if active is not None:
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
            elif i == len(execution_candles) - 1:
                raw_exit = c
                exit_price = raw_exit * (1 - slip if direction == "LONG" else 1 + slip)
                gross = ((exit_price - active["entry"]) / active["entry"] if direction == "LONG"
                         else (active["entry"] - exit_price) / active["entry"])
                net = gross - 2 * fee
                risk = abs(active["entry"] - active["stop"]) / active["entry"]
                trades.append({
                    **active, "exit_index": i, "exit": exit_price,
                    "exit_reason": "END_OF_DATA", "net_return_pct": net * 100,
                    "net_r": net / risk if risk else 0.0,
                })
                active = None

        # Entry at this candle open only for signals confirmed at previous candle close.
        signal = events.get(ts)
        if active is None and signal is not None:
            direction = signal["direction"]
            raw_entry = o
            entry = raw_entry * (1 + slip if direction == "LONG" else 1 - slip)
            stop, target = float(signal["stop"]), float(signal[target_key])
            valid = stop < entry < target if direction == "LONG" else target < entry < stop
            if valid:
                active = {
                    "signal_timestamp": signal.get("signal_timestamp"),
                    "signal_index": signal.get("signal_index"),
                    "entry_index": i, "direction": direction,
                    "stage": signal.get("stage", "CONFIRMED"),
                    "entry": entry, "stop": stop, "target": target,
                    "score": signal.get("score"),
                }
    return trades


def _summary(trades):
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
        "early_count": sum(t["stage"] == "EARLY" for t in trades),
        "confirmed_count": sum(t["stage"] == "CONFIRMED" for t in trades),
    }


def backtest_spot(candles_5m, candles_15m, fee_bps=5.0, slippage_bps=5.0, target_key="target1"):
    _validate(candles_5m, "Binance 5m")
    _validate(candles_15m, "Binance 15m")
    if target_key not in ("target1", "target2"):
        raise ValueError("target_key must be target1 or target2")
    events, j = [], 0
    for i, c5 in enumerate(candles_5m[:-1]):
        close_ms = _close_time(c5, 5 * 60_000)
        while j + 1 < len(candles_15m) and _close_time(candles_15m[j + 1], 15 * 60_000) <= close_ms:
            j += 1
        if _close_time(candles_15m[j], 15 * 60_000) > close_ms:
            continue
        signal = spot_signal(candles_5m[:i + 1], candles_15m[:j + 1])
        if signal:
            signal["signal_index"] = i
            events.append((close_ms, signal))
    trades = _simulate(candles_5m, events, 5 * 60_000, fee_bps, slippage_bps, target_key)
    return {"market": "BINANCE_SPOT", "target_used": target_key, "trades": trades, "summary": _summary(trades)}


def backtest_okx(candles_5m, candles_15m, fee_bps=5.0, slippage_bps=5.0, target_key="target1"):
    _validate(candles_5m, "OKX 5m")
    _validate(candles_15m, "OKX 15m")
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
    trades = _simulate(candles_15m, events, 15 * 60_000, fee_bps, slippage_bps, target_key)
    return {"market": "OKX_SWAP", "target_used": target_key, "funding_cost_included": False,
            "funding_note": "Funding not included: reliable historical funding series not supplied.",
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
    parser.add_argument("--output", default="apex_live_backtest.json")
    args = parser.parse_args()
    if args.fee_bps < 0 or args.slippage_bps < 0:
        parser.error("fees and slippage must be non-negative")
    five, fifteen = load_candles(args.five), load_candles(args.fifteen)
    result = (backtest_spot if args.market == "spot" else backtest_okx)(
        five, fifteen, args.fee_bps, args.slippage_bps, args.target)
    Path(args.output).write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False),
                                 encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False, allow_nan=False))
    print("Saved:", args.output)


if __name__ == "__main__":
    main()
