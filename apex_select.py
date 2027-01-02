"""Experimental APEX Select eligibility filters, research only.

Start from VCP-RS confirmed signals; require aligned closed hourly trends
in both BTC and the asset, and reject plans whose estimated round-trip
friction is large compared with the signal's price risk. These are fixed,
interpretable hypotheses, not probabilities or fitted/trained parameters.
"""
from __future__ import annotations

from bisect import bisect_right
import math

from apex_live_backtest import _validate
from apex_live_signals import _ema
from apex_vcp_rs import generate_vcp_rs_events

QUARTER_MS = 900_000
HOUR_MS = 4 * QUARTER_MS
FEE_BPS = 5.0
SLIPPAGE_BPS = 5.0
MAX_COST_R = 0.25


def hourly_trend_index(rows):
    """Return close timestamps and bullish states for fully closed UTC hours."""
    _validate(rows, "15m candles for hourly regime", duration_ms=QUARTER_MS)
    times, closes, trends = [], [], []
    for i in range(3, len(rows)):
        end = int(rows[i]["timestamp"]) + QUARTER_MS
        if end % HOUR_MS:
            continue
        closes.append(float(rows[i]["close"]))
        times.append(end)
        window = closes[-60:]
        e20, e50 = _ema(window, 20), _ema(window, 50)
        trends.append(e20 is not None and e50 is not None and window[-1] > e20 > e50)
    return times, trends


def bullish_as_of(index, signal_close_ms):
    times, states = index
    i = bisect_right(times, int(signal_close_ms)) - 1
    # Missing/stale hourly data is not a positive regime.
    return i >= 0 and signal_close_ms - times[i] < HOUR_MS and states[i]


def filter_select_events(asset, benchmark, events=None, *, fee_bps=FEE_BPS,
                         slippage_bps=SLIPPAGE_BPS, max_cost_r=MAX_COST_R):
    if (not all(math.isfinite(x) for x in (fee_bps, slippage_bps, max_cost_r))
            or min(fee_bps, slippage_bps) < 0 or not 0 < max_cost_r <= 1):
        raise ValueError("Invalid APEX Select cost configuration")
    if events is None:
        events, _ = generate_vcp_rs_events(asset, benchmark)
    asset_trend = hourly_trend_index(asset)
    btc_trend = hourly_trend_index(benchmark)
    counts = {"input": len(events), "regime_rejected": 0, "cost_rejected": 0, "accepted": 0}
    accepted = []
    for close_ms, signal in events:
        if not (bullish_as_of(asset_trend, close_ms) and bullish_as_of(btc_trend, close_ms)):
            counts["regime_rejected"] += 1
            continue
        risk_pct = float(signal["risk_pct"])
        # bps / 100 gives percentage points. Dividing by risk % gives units of R.
        if not math.isfinite(risk_pct) or risk_pct <= 0:
            counts["cost_rejected"] += 1
            continue
        cost_r = (2 * (fee_bps + slippage_bps) / 100) / risk_pct
        if cost_r > max_cost_r:
            counts["cost_rejected"] += 1
            continue
        accepted.append((close_ms, {**signal, "stage": "APEX_SELECT_CONFIRMED",
                                    "estimated_friction_r": cost_r}))
        counts["accepted"] += 1
    return accepted, counts
