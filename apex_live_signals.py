"""Signal-rule replicas for the live NASIMI APEX scanners.

Input candles are chronological, fully closed OHLCV mappings with keys:
open, high, low, close, volume, timestamp (timestamp optional).
This module evaluates signals only; it does not simulate fills or place orders.
"""
from __future__ import annotations


def _ema(values, period):
    if len(values) < period:
        return None
    value = sum(values[:period]) / period
    alpha = 2.0 / (period + 1)
    for item in values[period:]:
        value += alpha * (item - value)
    return value


def _rsi_simple(values, period=14):
    if len(values) < period + 1:
        return None
    changes = [values[i] - values[i - 1]
               for i in range(len(values) - period, len(values))]
    gains = sum(max(x, 0.0) for x in changes) / period
    losses = sum(max(-x, 0.0) for x in changes) / period
    return 100.0 if losses == 0 else 100.0 - 100.0 / (1.0 + gains / losses)


def _atr_simple(candles, period=14):
    if len(candles) < period + 1:
        return None
    ranges = []
    for i in range(len(candles) - period, len(candles)):
        high, low = float(candles[i]["high"]), float(candles[i]["low"])
        previous = float(candles[i - 1]["close"])
        ranges.append(max(high - low, abs(high - previous), abs(low - previous)))
    return sum(ranges) / period


def _values(candles, key):
    return [float(c[key]) for c in candles]


def _trend(candles):
    closes = _values(candles, "close")
    e20, e50 = _ema(closes[-60:], 20), _ema(closes[-60:], 50)
    if e20 is None or e50 is None:
        return "NEUTRAL"
    if e20 > e50 and closes[-1] > e20:
        return "LONG"
    if e20 < e50 and closes[-1] < e20:
        return "SHORT"
    return "NEUTRAL"


def spot_signal(candles_5m, candles_15m):
    """Replicate spot_scanner.analyze: LONG-only, closed 5m + 15m trend."""
    if len(candles_5m) < 55 or len(candles_15m) < 55:
        return None
    closes = _values(candles_5m, "close")
    higher = _values(candles_15m, "close")
    e20h, e50h = _ema(higher[-60:], 20), _ema(higher[-60:], 50)
    if e20h is None or e50h is None or not (e20h > e50h and higher[-1] > e20h):
        return None

    close = closes[-1]
    current = candles_5m[-1]
    previous = candles_5m[-21:-1]
    resistance = max(float(c["high"]) for c in previous)
    support = min(float(c["low"]) for c in previous)
    average_volume = sum(float(c["volume"]) for c in previous) / 20.0
    volume_ratio = float(current["volume"]) / average_volume if average_volume else 0.0
    e20, e50 = _ema(closes[-60:], 20), _ema(closes[-60:], 50)
    strength, volatility = _rsi_simple(closes), _atr_simple(candles_5m)
    if e20 is None or e50 is None or strength is None or volatility is None or volatility <= 0:
        return None
    if not (e20 > e50 and close > e20 and 50 <= strength <= 72):
        return None

    confirmed = close > resistance and volume_ratio >= 1.5 and close <= resistance * 1.01
    distance = max(0.0, (resistance - close) / resistance * 100.0)
    early = close <= resistance and distance <= 0.60 and volume_ratio >= 1.15
    if not (confirmed or early):
        return None
    stop = max(support - 0.25 * volatility, close - 1.5 * volatility)
    if stop <= 0 or stop >= close or (close - stop) / close * 100.0 > 3.0:
        return None
    risk = close - stop
    score = (40 + (20 if 50 <= strength <= 68 else 0)
             + (20 if volume_ratio >= 1.5 else 10)
             + (20 if confirmed else 10))
    return {
        "market": "BINANCE_SPOT", "direction": "LONG",
        "stage": "CONFIRMED" if confirmed else "EARLY",
        "signal_close": close, "stop": stop, "target1": close + 2 * risk,
        "target2": close + 3 * risk, "rsi": strength,
        "volume_ratio": volume_ratio, "score": min(score, 100),
        "signal_timestamp": current.get("timestamp"),
    }


def okx_signal(candles_5m, candles_15m):
    """Replicate OKX scanner signal rules; Binance is deliberately not a gate."""
    if len(candles_5m) < 55 or len(candles_15m) < 55:
        return None
    direction = _trend(candles_5m)
    if direction != _trend(candles_15m) or direction == "NEUTRAL":
        return None

    closes = _values(candles_15m, "close")
    highs = _values(candles_15m, "high")
    lows = _values(candles_15m, "low")
    volumes = _values(candles_15m, "volume")
    price = closes[-1]
    middle = sum(closes[-20:]) / 20.0
    variance = sum((value - middle) ** 2 for value in closes[-20:]) / 20.0
    deviation = variance ** 0.5
    upper, lower = middle + 2 * deviation, middle - 2 * deviation
    strength = _rsi_simple(closes)
    macd_now = _ema(closes[-35:], 12) - _ema(closes[-35:], 26)
    macd_prev = _ema(closes[-36:-1], 12) - _ema(closes[-36:-1], 26)
    average_volume = sum(volumes[-21:-1]) / 20.0
    volume_ratio = volumes[-1] / average_volume if average_volume else 0.0
    volatility = _atr_simple(candles_15m)
    if strength is None or volatility is None or volatility <= 0:
        return None

    if direction == "LONG":
        setup = price > middle and price < upper and price >= middle + 0.65 * (upper - middle)
        score = (40 + (20 if 50 <= strength <= 70 else 0)
                 + (20 if macd_now > macd_prev else 0)
                 + (20 if volume_ratio >= 1.2 else 0))
        if not setup or score < 80:
            return None
        stop, target1, target2 = price - 1.5 * volatility, price + 1.5 * volatility, price + 3 * volatility
    else:
        setup = price < middle and price > lower and price <= middle - 0.65 * (middle - lower)
        score = (40 + (20 if 30 <= strength <= 50 else 0)
                 + (20 if macd_now < macd_prev else 0)
                 + (20 if volume_ratio >= 1.2 else 0))
        if not setup or score < 80:
            return None
        stop, target1, target2 = price + 1.5 * volatility, price - 1.5 * volatility, price - 3 * volatility

    return {
        "market": "OKX_SWAP", "direction": direction, "stage": "CONFIRMED",
        "signal_close": price, "stop": stop, "target1": target1,
        "target2": target2, "rsi": strength, "volume_ratio": volume_ratio,
        "score": score, "signal_timestamp": candles_15m[-1].get("timestamp"),
    }
