"""Rule-based breakout detector for NASIMI APEX CRYPTO.

Input candles must be chronological and already closed. Each candle is a mapping
with numeric keys: high, low, close, volume. This module has no exchange or
Telegram side effects and is not wired into the live scanners.
"""
from __future__ import annotations

from math import isfinite
from typing import Mapping, Sequence


def detect_breakout(
    candles: Sequence[Mapping[str, float]],
    direction: str,
    lookback: int = 20,
    volume_period: int = 20,
    early_distance_pct: float = 0.60,
    early_volume_ratio: float = 1.15,
    confirmed_volume_ratio: float = 1.50,
    max_extension_pct: float = 1.00,
) -> dict | None:
    """Return EARLY/CONFIRMED setup using the prior range and current closed bar.

    The current candle is deliberately excluded from resistance/support and
    average-volume calculations. This avoids comparing a breakout candle with
    a level that it has itself moved.
    """
    direction = direction.upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    if lookback < 2 or volume_period < 2:
        raise ValueError("lookback and volume_period must be >= 2")
    if len(candles) < max(lookback, volume_period) + 1:
        return None

    previous = candles[-max(lookback, volume_period)-1:-1]
    range_candles = previous[-lookback:]
    volume_candles = previous[-volume_period:]
    current = candles[-1]

    try:
        close = float(current["close"])
        volume = float(current["volume"])
        highs = [float(c["high"]) for c in range_candles]
        lows = [float(c["low"]) for c in range_candles]
        prior_volumes = [float(c["volume"]) for c in volume_candles]
    except (KeyError, TypeError, ValueError):
        raise ValueError("candles must contain numeric high, low, close, volume")

    values = [close, volume, *highs, *lows, *prior_volumes]
    if not all(isfinite(value) for value in values):
        raise ValueError("candle values must be finite")
    if close <= 0 or volume < 0 or any(v <= 0 for v in highs + lows):
        raise ValueError("prices must be positive and volume non-negative")

    average_volume = sum(prior_volumes) / len(prior_volumes)
    if average_volume <= 0:
        return None
    volume_ratio = volume / average_volume

    resistance = max(highs)
    support = min(lows)

    if direction == "LONG":
        distance_pct = max(0.0, (resistance - close) / resistance * 100.0)
        confirmed = (
            close > resistance
            and volume_ratio >= confirmed_volume_ratio
            and close <= resistance * (1.0 + max_extension_pct / 100.0)
        )
        early = (
            close <= resistance
            and distance_pct <= early_distance_pct
            and volume_ratio >= early_volume_ratio
        )
        level = resistance
    else:
        distance_pct = max(0.0, (close - support) / support * 100.0)
        confirmed = (
            close < support
            and volume_ratio >= confirmed_volume_ratio
            and close >= support * (1.0 - max_extension_pct / 100.0)
        )
        early = (
            close >= support
            and distance_pct <= early_distance_pct
            and volume_ratio >= early_volume_ratio
        )
        level = support

    if not confirmed and not early:
        return None

    return {
        "stage": "CONFIRMED" if confirmed else "EARLY",
        "direction": direction,
        "level": level,
        "close": close,
        "volume_ratio": volume_ratio,
        "distance_pct": distance_pct,
    }
