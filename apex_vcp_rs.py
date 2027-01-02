"""Research-only VCP-inspired compression + relative-strength strategy.

Binance Spot LONG only. Signals use closed 15m candles and a BTC benchmark
matched by timestamp. WATCH states are diagnostics, not trades. No orders,
credentials, account access, or Telegram integration.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from apex_live_backtest import _apply_signal_cooldown, _simulate, _summary, _validate, load_candles
from apex_live_signals import _atr_simple, _ema


def _range(rows):
    return max(float(x["high"]) for x in rows) - min(float(x["low"]) for x in rows)


def _mean(values):
    return sum(values) / len(values) if values else 0.0


def generate_vcp_rs_events(asset, benchmark, *, lookback=20, min_volume_ratio=1.5,
                           max_breakout_extension=0.01, max_risk_pct=3.0):
    """Return (close timestamp, signal) events; all features exclude future bars."""
    _validate(asset, "Asset 15m", duration_ms=900_000)
    _validate(benchmark, "BTC benchmark 15m", duration_ms=900_000)
    if (lookback < 10 or not all(math.isfinite(x) for x in (min_volume_ratio, max_breakout_extension, max_risk_pct))
            or min_volume_ratio <= 0 or max_breakout_extension < 0 or max_risk_pct <= 0):
        raise ValueError("Invalid VCP-RS configuration")

    benchmark_by_ts = {int(row["timestamp"]): float(row["close"]) for row in benchmark}
    events, watch_events = [], []
    closes = [float(x["close"]) for x in asset]
    volumes = [float(x["volume"]) for x in asset]
    for i in range(max(60, lookback), len(asset) - 1):
        bar = asset[i]
        ts = int(bar["timestamp"])
        btc_close = benchmark_by_ts.get(ts)
        if btc_close is None or btc_close <= 0:
            continue
        close_window = closes[max(0, i - 79):i + 1]
        e20, e50 = _ema(close_window, 20), _ema(close_window, 50)
        # Measure compression strictly before the current signal candle.
        setup_history = asset[i - 51:i]
        atr14 = _atr_simple(setup_history, 14)
        atr50 = _atr_simple(setup_history, 50)
        if e20 is None or e50 is None or atr14 is None or atr50 is None or atr50 <= 0:
            continue
        trend_ok = e20 > e50 and closes[i] > e20

        # Relative strength: asset/BTC ratio above its 20-bar-old value and
        # above its own trailing 20-bar average. Benchmark is timestamp-aligned.
        aligned = []
        for row in asset[i - 20:i + 1]:
            btc = benchmark_by_ts.get(int(row["timestamp"]))
            if btc is None or btc <= 0:
                aligned = []
                break
            aligned.append(float(row["close"]) / btc)
        if len(aligned) != 21:
            continue
        rs_ok = aligned[-1] > aligned[0] and aligned[-1] >= _mean(aligned[:-1])

        prior = asset[i - lookback:i]
        resistance = max(float(x["high"]) for x in prior)
        recent10, previous10 = asset[i - 10:i], asset[i - 20:i - 10]
        recent_volume = _mean(volumes[i - 10:i])
        previous_volume = _mean(volumes[i - 30:i - 10])
        volume_dryup = recent_volume / previous_volume if previous_volume > 0 else None
        compression_ok = (
            _range(recent10) <= 0.85 * _range(previous10)
            and atr14 / atr50 <= 0.85
            and volume_dryup is not None and volume_dryup <= 0.90
        )
        close = float(bar["close"])
        avg_volume = _mean(volumes[i - 20:i])
        volume_ratio = float(bar["volume"]) / avg_volume if avg_volume else 0.0
        near_level = close <= resistance and (resistance - close) / resistance <= 0.01

        if trend_ok and rs_ok and compression_ok and near_level:
            watch_events.append({
                "timestamp": ts, "close": close, "resistance": resistance,
                "relative_strength": aligned[-1] / aligned[0] - 1,
                "atr_compression": atr14 / atr50,
                "range_contraction": _range(recent10) / max(_range(previous10), 1e-12),
                "volume_dryup": volume_dryup,
            })

        # Confirmed breakout: resistance is calculated from the 20 prior bars,
        # while current candle volume is compared with the 20 prior bars.
        breakout = close > resistance and volume_ratio >= min_volume_ratio
        not_chasing = close <= resistance * (1 + max_breakout_extension)
        if not (trend_ok and rs_ok and compression_ok and breakout and not_chasing):
            continue

        stop = min(float(x["low"]) for x in asset[i - 9:i + 1]) - 0.25 * atr14
        risk = close - stop
        risk_pct = risk / close * 100 if close else 999
        if stop <= 0 or risk <= 0 or risk_pct > max_risk_pct:
            continue
        close_ms = ts + 15 * 60_000
        events.append((close_ms, {
            "direction": "LONG", "stage": "VCP_CONFIRMED",
            "signal_timestamp": ts, "signal_index": i,
            "signal_close": close, "breakout_level": resistance,
            "stop": stop, "target1": close + 2 * risk,
            "target2": close + 3 * risk, "risk_pct": risk_pct,
            "score": 100, "volume_ratio": volume_ratio,
            "relative_strength": aligned[-1] / aligned[0] - 1,
            "atr_compression": atr14 / atr50,
            "volume_dryup": volume_dryup,
        }))
    return events, watch_events


def backtest_vcp_rs(asset, benchmark, fee_bps=5.0, slippage_bps=5.0,
                    target_key="target2", target_anchor="signal"):
    if target_key not in ("target1", "target2"):
        raise ValueError("target_key must be target1 or target2")
    events, watch = generate_vcp_rs_events(asset, benchmark)
    accepted, cooldown_skipped = _apply_signal_cooldown(events, key_mode="spot")
    diagnostics = {}
    trades = _simulate(asset, accepted, 15 * 60_000, fee_bps, slippage_bps,
                       target_key, target_anchor, diagnostics=diagnostics)
    return {
        "market": "BINANCE_SPOT_VCP_RS_RESEARCH",
        "target_used": target_key, "target_anchor": target_anchor,
        "signals_generated": len(events), "watch_setups": len(watch),
        "signals_after_cooldown": len(accepted),
        "signals_skipped_cooldown": cooldown_skipped,
        "trades": trades, "watch_events": watch, "summary": _summary(trades),
        "execution_diagnostics": diagnostics,
    }


def main():
    parser = argparse.ArgumentParser(description="Research VCP-inspired compression + BTC relative strength")
    parser.add_argument("--asset-15m", required=True)
    parser.add_argument("--btc-15m", required=True)
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--target", choices=("target1", "target2"), default="target2")
    parser.add_argument("--target-anchor", choices=("signal", "fill"), default="signal")
    parser.add_argument("--output", default="vcp_rs.json")
    args = parser.parse_args()
    result = backtest_vcp_rs(load_candles(args.asset_15m), load_candles(args.btc_15m),
                             args.fee_bps, args.slippage_bps, args.target, args.target_anchor)
    Path(args.output).write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False),
                                 encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k not in ("trades", "watch_events")},
                     ensure_ascii=False, allow_nan=False))
    print("Saved:", args.output)


if __name__ == "__main__":
    main()

