"""Event-level audit for EARLY pre-breakout notifications, not simulated trades.

Measures whether a watch actually precedes a volume-confirmed breakout and a
subsequent close above a fixed ATR follow-through threshold, within four hours.
The notification itself is never treated as an entry or investment advice.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
from statistics import median

from apex_live_backtest import _validate, load_candles
from apex_live_signals import _atr_simple, _ema
from apex_quality_report import iso
from apex_select import hourly_trend_index, bullish_as_of
from apex_vcp_rs import generate_vcp_rs_events

BAR = 900_000
DAY = 86_400_000
HORIZON = 16  # 4 hours; labels require every future candle in this horizon
WARMUP = 240  # same 60h of history for all models
WATCH_MODELS = ("NEAR_LEVEL_TREND", "VCP_RS_WATCH", "APEX_WATCH_SELECT")


def baseline_watches(asset):
    """Common broad comparator: bullish EMA trend and close within 1% of level."""
    out = []
    for i in range(60, len(asset)):
        bar = asset[i]
        close = float(bar["close"])
        history = asset[max(0, i-79):i+1]
        closes = [float(b["close"]) for b in history]
        e20, e50 = _ema(closes, 20), _ema(closes, 50)
        level = max(float(b["high"]) for b in asset[i-20:i])
        if e20 > e50 and close > e20 and close <= level and (level-close)/level <= .01:
            out.append({"timestamp": int(bar["timestamp"]), "close": close, "resistance": level})
    return out


def dedupe_watch_episodes(watches, start, end, *, horizon=HORIZON):
    """Keep first watch in each non-overlapping 4h cooldown per asset.

    Cooldown is independent of subsequent outcome, not shortened on success.
    Drop observations lacking the complete future label window.
    """
    selected, next_allowed, incomplete = [], start, 0
    for watch in sorted(watches, key=lambda w: int(w["timestamp"])):
        t = int(watch["timestamp"]) + BAR
        if not start <= t < end:
            continue
        if t + horizon * BAR > end:
            incomplete += 1
            continue
        if t < next_allowed:
            continue
        selected.append(watch)
        next_allowed = t + horizon * BAR
    return selected, incomplete


def label_watch(asset, i, watch, *, horizon=HORIZON, min_vol_ratio=1.5):
    """Classify future sequence using levels and ATR frozen at watch close.

    Invalidation: close below watch close minus 1 ATR.
    Breakout: close strictly above prior resistance, and volume >= 1.5 times
    the preceding twenty bars. Follow-through: close >= level plus 1 ATR
    at/after confirmed breakout, before invalidation. A single close cannot
    simultaneously be above the level and below the invalidation boundary.
    No intrabar order or fills are inferred.
    """
    if i < 20 or i + horizon >= len(asset):
        raise ValueError("Missing watch warmup or complete label horizon")
    if int(asset[i]["timestamp"]) != int(watch["timestamp"]):
        raise ValueError("Watch timestamp mismatch")
    atr = _atr_simple(asset[i-14:i+1])
    if atr is None or not math.isfinite(atr) or atr <= 0:
        return {"outcome": "UNSCORABLE", "breakout_bars": None}
    level, close = float(watch["resistance"]), float(watch["close"])
    invalidation, follow = close - atr, level + atr
    breakout = None
    for j in range(i+1, i+horizon+1):
        price = float(asset[j]["close"])
        if price <= invalidation:
            return {"outcome": "BREAKOUT_NO_FOLLOWTHROUGH" if breakout is not None else "INVALIDATED",
                    "breakout_bars": breakout}
        volume = float(asset[j]["volume"])
        previous = sum(float(b["volume"]) for b in asset[j-20:j]) / 20
        if breakout is None and price > level and previous > 0 and volume/previous >= min_vol_ratio:
            breakout = j-i
        if breakout is not None and price >= follow:
            return {"outcome": "FOLLOWTHROUGH", "breakout_bars": breakout}
    return {"outcome": "BREAKOUT_NO_FOLLOWTHROUGH" if breakout is not None else "EXPIRED",
            "breakout_bars": breakout}


def metrics(labels):
    counts = Counter(r["outcome"] for r in labels)
    scored = len(labels) - counts["UNSCORABLE"]
    breakout = counts["FOLLOWTHROUGH"] + counts["BREAKOUT_NO_FOLLOWTHROUGH"]
    leads = [r["breakout_bars"] * 15 for r in labels if r["breakout_bars"] is not None]
    return {
        "scored_episodes": scored, "confirmed_breakouts": breakout,
        "followthrough": counts["FOLLOWTHROUGH"], "invalidated": counts["INVALIDATED"],
        "expired": counts["EXPIRED"], "breakout_no_followthrough": counts["BREAKOUT_NO_FOLLOWTHROUGH"],
        "unscorable": counts["UNSCORABLE"],
        "breakout_precision_pct": 100*breakout/scored if scored else None,
        "followthrough_precision_pct": 100*counts["FOLLOWTHROUGH"]/scored if scored else None,
        "median_minutes_to_breakout": median(leads) if leads else None,
    }


def evaluate(data, watches, start, end):
    all_labels, by_asset = [], {}
    for symbol, asset in sorted(data.items()):
        idx = {int(row["timestamp"]): i for i, row in enumerate(asset)}
        selected, incomplete = dedupe_watch_episodes(watches[symbol], start, end)
        labels = [label_watch(asset, idx[int(w["timestamp"])], w) for w in selected]
        all_labels.extend(labels)
        by_asset[symbol] = {**metrics(labels), "raw_watches": sum(start <= int(w["timestamp"])+BAR < end for w in watches[symbol]),
                            "incomplete_future_excluded": incomplete}
    return {"pooled": metrics(all_labels), "assets": by_asset}


def build_report(root):
    root = Path(root)
    all_data, hashes = {}, {}
    for p in sorted(root.glob("*/15m.csv")):
        symbol = p.parent.name
        all_data[symbol] = load_candles(p)
        _validate(all_data[symbol], symbol, duration_ms=BAR)
        hashes[symbol] = hashlib.sha256(p.read_bytes()).hexdigest()
    if "BTCUSDT" not in all_data or len(all_data)<2:
        raise ValueError("BTC benchmark and asset candles required")
    start = max(int(a[0]["timestamp"]) for a in all_data.values()) + WARMUP*BAR
    end = min(int(a[-1]["timestamp"])+BAR for a in all_data.values())
    if end-start < 180*DAY:
        raise ValueError("At least 180 aligned days required")
    btc = all_data.pop("BTCUSDT")
    btc_regime = hourly_trend_index(btc)
    models = {m: {} for m in WATCH_MODELS}
    for symbol, asset in sorted(all_data.items()):
        models["NEAR_LEVEL_TREND"][symbol] = baseline_watches(asset)
        _, watches = generate_vcp_rs_events(asset, btc)
        models["VCP_RS_WATCH"][symbol] = watches
        regime = hourly_trend_index(asset)
        models["APEX_WATCH_SELECT"][symbol] = [w for w in watches if
            bullish_as_of(btc_regime, int(w["timestamp"])+BAR) and
            bullish_as_of(regime, int(w["timestamp"])+BAR)]
        print(symbol, {m: len(models[m][symbol]) for m in WATCH_MODELS}, flush=True)
    periods = {"full": (start,end), "prior_90d": (end-180*DAY,end-90*DAY), "recent_90d": (end-90*DAY,end)}
    results = {model: {period: evaluate(all_data, watches, a,b) for period,(a,b) in periods.items()}
               for model,watches in models.items()}
    return {"market": "BINANCE_SPOT_LONG_WATCH_ONLY", "research_only": True, "untouched_holdout": False,
            "start_utc": iso(start), "end_utc_exclusive": iso(end), "days": (end-start)/DAY,
            "symbols": sorted(all_data), "input_sha256": hashes,
            "horizon_minutes": HORIZON*15, "results": results,
            "definitions": ["WATCH is not an entry. First alert per asset per fixed four-hour cooldown.",
                "Success = close above fixed resistance, volume 1.5x prior 20-bar mean, before invalidation.",
                "Followthrough = close >= resistance + 1 ATR after breakout within same four-hour horizon.",
                "Invalidation = close <= watch-close minus 1 ATR; ATR and level are frozen at notification.",
                "End-of-window incomplete outcomes excluded. Correlated assets are not independent samples.",
                "Comparator/model notifications occur at different points in time; precision is descriptive, not causal.",
                "No unseen future validation; no automated deployment."],
            "deployment_authorized": False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir", required=True)
    p.add_argument("--output", default="watch_quality.json")
    args = p.parse_args()
    result = build_report(args.data_dir)
    for name, periods in result["results"].items():
        print(name, {p: r["pooled"] for p,r in periods.items()}, flush=True)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)+"\n")


if __name__ == "__main__":
    main()
