"""Independent, dependency-free indicators for NASIMI APEX CRYPTO.

This module is intentionally not imported by the live scanners yet.
All inputs must be chronological (oldest candle first).
"""
from __future__ import annotations

from typing import Iterable, Sequence


def ema(values: Sequence[float], period: int) -> float | None:
    """EMA seeded with the SMA of the first period observations."""
    if period <= 0:
        raise ValueError("period must be positive")
    if len(values) < period:
        return None
    seed = [float(value) for value in values[:period]]
    result = sum(seed) / period
    alpha = 2.0 / (period + 1.0)
    for raw in values[period:]:
        value = float(raw)
        result += alpha * (value - result)
    return result


def rsi_wilder(values: Sequence[float], period: int = 14) -> float | None:
    """Wilder RSI, initialized with the first period price changes."""
    if period <= 0:
        raise ValueError("period must be positive")
    if len(values) < period + 1:
        return None

    changes = [float(values[i]) - float(values[i - 1])
               for i in range(1, len(values))]
    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((period - 1) * avg_gain + gain) / period
        avg_loss = ((period - 1) * avg_loss + loss) / period

    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    if avg_gain == 0:
        return 0.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def true_ranges(candles: Sequence[Sequence[object]]) -> list[float]:
    """Return true ranges for OHLC candles [.., high, low, close, ..]."""
    if len(candles) < 2:
        return []
    ranges = []
    for index in range(1, len(candles)):
        high = float(candles[index][2])
        low = float(candles[index][3])
        previous_close = float(candles[index - 1][4])
        ranges.append(max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close),
        ))
    return ranges


def atr_wilder(candles: Sequence[Sequence[object]], period: int = 14) -> float | None:
    """Wilder ATR using true ranges; requires period + 1 candles."""
    if period <= 0:
        raise ValueError("period must be positive")
    ranges = true_ranges(candles)
    if len(ranges) < period:
        return None
    result = sum(ranges[:period]) / period
    for current in ranges[period:]:
        result = ((period - 1) * result + current) / period
    return result
