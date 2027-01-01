"""Download public, closed OHLCV candles for NASIMI APEX research.

No API keys, trading endpoints, account access, or Telegram calls.
Binance: Spot klines. OKX: public swap history-candles.
CSV output is chronological and contains timestamp,open,high,low,close,volume.
"""
from __future__ import annotations

import argparse
import csv
import json
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone


BINANCE = "https://data-api.binance.vision"
OKX = "https://www.okx.com"


def _get_json(url, opener=None, pause=0.15, max_attempts=4):
    """Fetch public market data with bounded retries for transient API/network errors."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    open_url = opener or urllib.request.urlopen
    request = urllib.request.Request(url, headers={"User-Agent": "NASIMI-APEX-Research/1.0"})
    for attempt in range(max_attempts):
        try:
            with open_url(request, timeout=25) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code < 600
            if not retryable or attempt == max_attempts - 1:
                raise
            retry_after = error.headers.get("Retry-After") if error.headers else None
            try:
                delay = min(10.0, max(1.0, float(retry_after)))
            except (TypeError, ValueError):
                delay = min(8.0, 2.0 ** (attempt + 1))
            print(f"Research API HTTP {error.code}; retry {attempt + 1}/{max_attempts - 1} in {delay:.1f}s")
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == max_attempts - 1:
                raise
            delay = min(8.0, 2.0 ** (attempt + 1))
            print(f"Research API network error; retry {attempt + 1}/{max_attempts - 1} in {delay:.1f}s")
            time.sleep(delay)
        else:
            if pause:
                time.sleep(pause)
            return payload
    raise RuntimeError("Research API request failed after retries")


def _utc_ms_days(days, now_ms=None):
    if days <= 0:
        raise ValueError("days must be positive")
    current = int(now_ms if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000)
    return current - int(days * 86400000), current


def download_binance(symbol, interval, days, opener=None, now_ms=None):
    start_ms, end_ms = _utc_ms_days(days, now_ms)
    rows, cursor = [], start_ms
    while cursor < end_ms:
        query = urllib.parse.urlencode({
            "symbol": symbol.upper(), "interval": interval,
            "startTime": cursor, "endTime": end_ms, "limit": 1000,
        })
        data = _get_json(BINANCE + "/api/v3/klines?" + query, opener=opener)
        if not isinstance(data, list) or not data:
            break
        for candle in data:
            # Binance kline: open time, OHLC, base volume, ..., close time.
            if int(candle[6]) < end_ms:
                rows.append({
                    "timestamp": int(candle[0]), "open": float(candle[1]),
                    "high": float(candle[2]), "low": float(candle[3]),
                    "close": float(candle[4]), "volume": float(candle[7]),
                })
        next_cursor = int(data[-1][0]) + 1
        if next_cursor <= cursor:
            raise RuntimeError("Binance pagination did not advance")
        cursor = next_cursor
        if len(data) < 1000:
            break
    return _dedupe_sort(rows)


def download_okx(inst_id, bar, days, opener=None, now_ms=None):
    start_ms, end_ms = _utc_ms_days(days, now_ms)
    rows, after = [], None
    while True:
        params = {"instId": inst_id.upper(), "bar": bar, "limit": "300"}
        if after is not None:
            params["after"] = str(after)
        url = OKX + "/api/v5/market/history-candles?" + urllib.parse.urlencode(params)
        payload = _get_json(url, opener=opener)
        if payload.get("code") != "0":
            raise RuntimeError("OKX API error: " + str(payload.get("msg")))
        data = payload.get("data") or []
        if not data:
            break
        oldest = min(int(c[0]) for c in data)
        for candle in data:
            ts = int(candle[0])
            # OKX: confirm flag at index 8; only completed candles are admitted.
            if start_ms <= ts < end_ms and len(candle) > 8 and candle[8] == "1":
                rows.append({
                    "timestamp": ts, "open": float(candle[1]),
                    "high": float(candle[2]), "low": float(candle[3]),
                    "close": float(candle[4]), "volume": float(candle[5]),
                })
        if oldest <= start_ms or len(data) < 300:
            break
        if after == oldest:
            raise RuntimeError("OKX pagination did not advance")
        after = oldest
    return _dedupe_sort(rows)


def _dedupe_sort(rows):
    unique = {int(row["timestamp"]): row for row in rows}
    return [unique[key] for key in sorted(unique)]


def write_csv(rows, path):
    if not rows:
        raise ValueError("No closed candles were downloaded")
    fields = ["timestamp", "open", "high", "low", "close", "volume"]
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Download public historical OHLCV candles")
    parser.add_argument("--exchange", choices=("binance", "okx"), required=True)
    parser.add_argument("--symbol", required=True, help="e.g. BTCUSDT or BTC-USDT-SWAP")
    parser.add_argument("--timeframe", required=True, help="e.g. 5m, 15m, 1H")
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    if args.exchange == "binance":
        rows = download_binance(args.symbol, args.timeframe, args.days)
    else:
        rows = download_okx(args.symbol, args.timeframe, args.days)
    write_csv(rows, args.output)
    print(json.dumps({
        "exchange": args.exchange, "symbol": args.symbol,
        "timeframe": args.timeframe, "days_requested": args.days,
        "candles": len(rows), "first_timestamp": rows[0]["timestamp"] if rows else None,
        "last_timestamp": rows[-1]["timestamp"] if rows else None,
        "output": args.output,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
