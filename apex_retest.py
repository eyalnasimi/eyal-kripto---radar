"""Experimental Binance Spot LONG retest strategy for NASIMI APEX.

Research only. Uses closed candles and the existing APEX backtest execution
model. No credentials, live orders, account access, or Telegram calls.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from apex_live_backtest import (
    _apply_signal_cooldown,
    _atr_simple,
    _ema,
    _rsi_simple,
    _simulate,
    _summary,
    _validate,
    load_candles,
)


def _bullish_15m_trend(candles):
    closes = [float(row["close"]) for row in candles]
    ema20 = _ema(closes[-60:], 20)
    ema50 = _ema(closes[-60:], 50)
    return ema20 is not None and ema50 is not None and ema20 > ema50 and closes[-1] > ema20


def generate_retest_events(
    candles_5m,
    candles_15m,
    *,
    lookback=20,
    max_wait_bars=6,
    touch_tolerance=0.0015,
    max_retest_depth=0.004,
    min_breakout_volume=1.5,
    max_stop_pct=3.0,
):
    """Generate retest signals at the live scanner's 15-minute evaluation cadence.

    A setup starts only after a closed 5m candle closes above the previous
    lookback highs with sufficient relative volume. Within max_wait_bars, a
    later evaluated candle must touch the level, stay within the allowed
    downside depth, close above the level, and close bullish above the prior
    candle. The signal is emitted only after that candle closes.
    """
    _validate(candles_5m, "Binance 5m")
    _validate(candles_15m, "Binance 15m")
    if lookback < 5 or max_wait_bars < 1:
        raise ValueError("lookback must be >=5 and max_wait_bars must be >=1")
    if touch_tolerance < 0 or max_retest_depth < 0 or min_breakout_volume <= 0:
        raise ValueError("retest tolerances must be non-negative and volume threshold positive")
    if max_stop_pct <= 0:
        raise ValueError("max_stop_pct must be positive")

    events = []
    pending = None
    j = 0

    for i, bar in enumerate(candles_5m[:-1]):
        close_ms = int(bar["timestamp"]) + 5 * 60_000
        if close_ms % (15 * 60_000) != 0:
            continue

        while (
            j + 1 < len(candles_15m)
            and int(candles_15m[j + 1]["timestamp"]) + 15 * 60_000 <= close_ms
        ):
            j += 1

        if (
            int(candles_15m[j]["timestamp"]) + 15 * 60_000 > close_ms
            or not _bullish_15m_trend(candles_15m[: j + 1])
        ):
            pending = None
            continue

        history = candles_5m[max(0, i - lookback) : i]
        if len(history) < lookback:
            continue

        resistance = max(float(row["high"]) for row in history)
        average_volume = sum(float(row["volume"]) for row in history) / lookback
        volume_ratio = float(bar["volume"]) / average_volume if average_volume else 0.0
        open_price = float(bar["open"])
        high = float(bar["high"])
        low = float(bar["low"])
        close = float(bar["close"])

        if pending is not None:
            age = i - pending["breakout_index"]
            level = pending["level"]
            invalidated = (
                age > max_wait_bars
                or close < level * (1 - max_retest_depth)
            )
            if invalidated:
                pending = None
            elif age >= 1:
                touched = (
                    low <= level * (1 + touch_tolerance)
                    and low >= level * (1 - max_retest_depth)
                )
                bullish_reclaim = (
                    close >= level
                    and close > open_price
                    and close > float(candles_5m[i - 1]["close"])
                )
                if touched and bullish_reclaim:
                    atr = _atr_simple(candles_5m[: i + 1])
                    if atr is not None and atr > 0:
                        stop = min(low, level) - 0.25 * atr
                        risk = close - stop
                        risk_pct = risk / close * 100
                        if 0 < stop < close and risk_pct <= max_stop_pct:
                            events.append(
                                (
                                    close_ms,
                                    {
                                        "direction": "LONG",
                                        "stage": "RETEST",
                                        "signal_timestamp": int(bar["timestamp"]),
                                        "signal_index": i,
                                        "breakout_timestamp": pending["breakout_timestamp"],
                                        "breakout_level": level,
                                        "signal_close": close,
                                        "stop": stop,
                                        "target1": close + 2 * risk,
                                        "target2": close + 3 * risk,
                                        "risk_pct": risk_pct,
                                        "score": None,
                                        "volume_ratio": volume_ratio,
                                        "breakout_volume_ratio": pending["volume_ratio"],
                                        "rsi": _rsi_simple(
                                            [float(row["close"]) for row in candles_5m[: i + 1]]
                                        ),
                                    },
                                )
                            )
                    pending = None
                    continue

        # A new confirmed breakout establishes a pending retest setup.
        if close > resistance and volume_ratio >= min_breakout_volume and close <= resistance * 1.01:
            pending = {
                "level": resistance,
                "breakout_index": i,
                "breakout_timestamp": int(bar["timestamp"]),
                "volume_ratio": volume_ratio,
            }

    return events


def backtest_retest(
    candles_5m,
    candles_15m,
    fee_bps=5.0,
    slippage_bps=5.0,
    target_key="target2",
    target_anchor="signal",
):
    if target_key not in ("target1", "target2"):
        raise ValueError("target_key must be target1 or target2")
    events = generate_retest_events(candles_5m, candles_15m)
    accepted, cooldown_skipped = _apply_signal_cooldown(events, key_mode="spot")
    trades = _simulate(
        candles_5m,
        accepted,
        5 * 60_000,
        fee_bps,
        slippage_bps,
        target_key,
        target_anchor,
    )
    return {
        "market": "BINANCE_SPOT_RETEST",
        "target_used": target_key,
        "target_anchor": target_anchor,
        "signals_generated": len(events),
        "signals_after_cooldown": len(accepted),
        "signals_skipped_cooldown": cooldown_skipped,
        "trades": trades,
        "summary": _summary(trades),
    }


def main():
    parser = argparse.ArgumentParser(description="Backtest experimental APEX retest strategy")
    parser.add_argument("--5m", dest="five", required=True)
    parser.add_argument("--15m", dest="fifteen", required=True)
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--target", choices=("target1", "target2"), default="target2")
    parser.add_argument("--target-anchor", choices=("signal", "fill"), default="signal")
    parser.add_argument("--output", default="apex_retest.json")
    args = parser.parse_args()

    result = backtest_retest(
        load_candles(args.five),
        load_candles(args.fifteen),
        args.fee_bps,
        args.slippage_bps,
        args.target,
        args.target_anchor,
    )
    Path(args.output).write_text(
        json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )
    print(json.dumps(result["summary"], ensure_ascii=False, allow_nan=False))
    print("Saved:", args.output)


if __name__ == "__main__":
    main()
