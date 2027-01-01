"""Historical, candle-close-only backtest for NASIMI APEX CRYPTO.

CSV columns: timestamp,open,high,low,close,volume (oldest first).
Signals use only a fully closed candle; entry is the next candle's open.
If stop and target are both touched in one candle, stop is assumed first.
No exchange, Telegram, or live-trading side effects.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Mapping, Sequence

from apex_breakout import detect_breakout


def atr(candles: Sequence[Mapping[str, float]], period: int = 14) -> float | None:
    if period <= 0:
        raise ValueError("period must be positive")
    if len(candles) < period + 1:
        return None
    ranges = []
    for i in range(len(candles) - period, len(candles)):
        high = float(candles[i]["high"])
        low = float(candles[i]["low"])
        previous_close = float(candles[i - 1]["close"])
        ranges.append(max(high - low, abs(high - previous_close),
                          abs(low - previous_close)))
    return sum(ranges) / period


def _max_drawdown(returns: Sequence[float]) -> float:
    equity = peak = 1.0
    worst = 0.0
    for value in returns:
        equity *= 1.0 + value
        peak = max(peak, equity)
        if peak:
            worst = max(worst, (peak - equity) / peak)
    return worst * 100.0


def backtest(
    candles: Sequence[Mapping[str, float]],
    direction: str = "LONG",
    lookback: int = 20,
    volume_period: int = 20,
    atr_period: int = 14,
    stop_atr: float = 1.5,
    target_r: float = 2.0,
    fee_bps: float = 5.0,
    slippage_bps: float = 5.0,
    max_holding_bars: int = 48,
) -> dict:
    """Run one-position-at-a-time simulation and return auditable metrics."""
    direction = direction.upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    if min(lookback, volume_period, atr_period, max_holding_bars) <= 0:
        raise ValueError("periods and max_holding_bars must be positive")
    if stop_atr <= 0 or target_r <= 0 or fee_bps < 0 or slippage_bps < 0:
        raise ValueError("risk, target, fees and slippage must be non-negative")
    if len(candles) < max(lookback, volume_period, atr_period) + 2:
        return {"trades": [], "summary": _summary([])}

    slip = slippage_bps / 10000.0
    fee = fee_bps / 10000.0
    trades = []
    i = max(lookback, volume_period, atr_period)

    while i < len(candles) - 1:
        history = candles[:i + 1]
        signal = detect_breakout(history, direction, lookback, volume_period)
        current_atr = atr(history, atr_period)
        if signal is None or current_atr is None or current_atr <= 0:
            i += 1
            continue

        entry_bar = candles[i + 1]
        raw_entry = float(entry_bar["open"])
        entry = raw_entry * (1.0 + slip if direction == "LONG" else 1.0 - slip)
        risk = current_atr * stop_atr
        stop = entry - risk if direction == "LONG" else entry + risk
        target = entry + risk * target_r if direction == "LONG" else entry - risk * target_r
        exit_price = None
        exit_reason = "TIME"
        exit_index = min(i + max_holding_bars, len(candles) - 1)

        for j in range(i + 1, exit_index + 1):
            bar = candles[j]
            high, low = float(bar["high"]), float(bar["low"])
            open_price = float(bar["open"])
            if direction == "LONG":
                gap_stop = open_price <= stop
                hit_stop, hit_target = low <= stop, high >= target
            else:
                gap_stop = open_price >= stop
                hit_stop, hit_target = high >= stop, low <= target

            # Stops fill at the open when price gaps through them. If both levels
            # trade intrabar, assume stop first (conservative OHLC convention).
            if gap_stop:
                exit_price, exit_reason, exit_index = open_price, "STOP_GAP", j
                break
            if hit_stop:
                exit_price, exit_reason, exit_index = stop, "STOP", j
                break
            if hit_target:
                exit_price, exit_reason, exit_index = target, "TARGET", j
                break

        if exit_price is None:
            exit_price = float(candles[exit_index]["close"])
        adjusted_exit = exit_price * (1.0 - slip if direction == "LONG" else 1.0 + slip)
        gross_return = ((adjusted_exit - entry) / entry if direction == "LONG"
                        else (entry - adjusted_exit) / entry)
        net_return = gross_return - 2.0 * fee
        risk_fraction = risk / entry
        trades.append({
            "signal_index": i,
            "entry_index": i + 1,
            "exit_index": exit_index,
            "stage": signal["stage"],
            "direction": direction,
            "entry": entry,
            "exit": adjusted_exit,
            "stop": stop,
            "target": target,
            "exit_reason": exit_reason,
            "gross_return_pct": gross_return * 100.0,
            "net_return_pct": net_return * 100.0,
            "net_r": net_return / risk_fraction,
        })
        i = exit_index + 1

    return {"trades": trades, "summary": _summary(trades)}


def _summary(trades: Sequence[Mapping[str, float]]) -> dict:
    if not trades:
        return {
            "trade_count": 0, "win_rate_pct": 0.0, "net_return_pct": 0.0,
            "expectancy_r": 0.0, "profit_factor": 0.0, "max_drawdown_pct": 0.0,
            "early_count": 0, "confirmed_count": 0,
        }
    rs = [float(t["net_r"]) for t in trades]
    wins = [x for x in rs if x > 0]
    losses = [x for x in rs if x < 0]
    gross_wins, gross_losses = sum(wins), abs(sum(losses))
    factor = gross_wins / gross_losses if gross_losses else (None if wins else 0.0)
    compounded = 1.0
    for t in trades:
        compounded *= 1.0 + float(t["net_return_pct"]) / 100.0
    return {
        "trade_count": len(trades),
        "win_rate_pct": len(wins) / len(trades) * 100.0,
        "net_return_pct": (compounded - 1.0) * 100.0,
        "expectancy_r": sum(rs) / len(rs),
        "profit_factor": factor,
        "max_drawdown_pct": _max_drawdown(
            [float(t["net_return_pct"]) / 100.0 for t in trades]),
        "early_count": sum(t["stage"] == "EARLY" for t in trades),
        "confirmed_count": sum(t["stage"] == "CONFIRMED" for t in trades),
    }


def load_csv(path: str) -> list[dict]:
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        required = {"open", "high", "low", "close", "volume"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("CSV must include open, high, low, close, volume columns")
        for row in reader:
            candle = {key: float(row[key]) for key in required}
            candle["timestamp"] = row.get("timestamp", "")
            if not all(value == value and abs(value) != float("inf")
                       for key, value in candle.items() if key != "timestamp"):
                raise ValueError("CSV contains non-finite candle values")
            rows.append(candle)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="NASIMI APEX historical backtest")
    parser.add_argument("csv", help="OHLCV CSV file")
    parser.add_argument("--direction", choices=("LONG", "SHORT", "BOTH"), default="BOTH")
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--target-r", type=float, default=2.0)
    parser.add_argument("--output", default="apex_backtest_results.json")
    args = parser.parse_args()

    candles = load_csv(args.csv)
    directions = ("LONG", "SHORT") if args.direction == "BOTH" else (args.direction,)
    results = {
        direction: backtest(candles, direction, fee_bps=args.fee_bps,
                            slippage_bps=args.slippage_bps, target_r=args.target_r)
        for direction in directions
    }
    Path(args.output).write_text(json.dumps(results, indent=2, ensure_ascii=False,
                                            allow_nan=False), encoding="utf-8")
    for direction, result in results.items():
        print(direction, json.dumps(result["summary"], ensure_ascii=False, allow_nan=False))
    print("Saved:", args.output)


if __name__ == "__main__":
    main()
