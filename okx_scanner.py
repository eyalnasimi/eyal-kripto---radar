import json
import os
import time
import urllib.request
import urllib.parse
import urllib.error
import concurrent.futures
import threading

OKX_BASE = "https://www.okx.com"
BINANCE_SPOT_BASE = "https://data-api.binance.vision"
TIMEFRAME = "15m"
MAX_COINS = 40
STATE_FILE = "okx_state.json"
COOLDOWN_SECONDS = 3600
BINANCE_REQUESTS = threading.BoundedSemaphore(2)
TOKEN = "".join(os.getenv("TELEGRAM_TOKEN", "").split())
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def request_json(url):
    """Fetch JSON with bounded retries for transient exchange rate limits."""
    for attempt in range(4):
        req = urllib.request.Request(url, headers={"User-Agent": "EyalCryptoRadar/3.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code < 600
            if not retryable or attempt == 3:
                raise
            retry_after = error.headers.get("Retry-After") if error.headers else None
            try:
                delay = min(10.0, max(1.0, float(retry_after)))
            except (TypeError, ValueError):
                delay = min(8.0, 2.0 ** (attempt + 1))
            print(f"Exchange HTTP {error.code}; retry {attempt + 1}/3 in {delay:.1f}s")
            time.sleep(delay)
    raise RuntimeError("Exchange request failed after retries")


def okx(path):
    data = request_json(OKX_BASE + path)
    if data.get("code") != "0":
        raise RuntimeError("OKX API error: " + str(data.get("msg")))
    return data.get("data", [])


def binance_spot_candles(symbol, interval):
    query = urllib.parse.urlencode({"symbol": symbol, "interval": interval, "limit": 100})
    # Limit concurrent Binance context requests to reduce HTTP 429 responses.
    with BINANCE_REQUESTS:
        data = request_json(BINANCE_SPOT_BASE + "/api/v3/klines?" + query)
    if not isinstance(data, list) or len(data) < 55:
        raise RuntimeError("Insufficient Binance Spot candles")
    return data[:-1]  # נרות סגורים בלבד


def okx_candles(inst_id, bar):
    query = urllib.parse.urlencode({"instId": inst_id, "bar": bar, "limit": 100})
    data = okx("/api/v5/market/candles?" + query)
    candles = [c for c in reversed(data) if len(c) > 8 and c[8] == "1"]
    if len(candles) < 55:
        raise RuntimeError("Insufficient closed OKX candles: " + bar)
    return candles


def ema(values, period):
    if len(values) < period:
        return None
    value = sum(values[:period]) / period
    alpha = 2 / (period + 1)
    for item in values[period:]:
        value += alpha * (item - value)
    return value


def trend_direction(candles):
    closes = [float(c[4]) for c in candles]
    e20, e50 = ema(closes[-60:], 20), ema(closes[-60:], 50)
    if e20 is None or e50 is None:
        return "NEUTRAL"
    if e20 > e50 and closes[-1] > e20:
        return "LONG"
    if e20 < e50 and closes[-1] < e20:
        return "SHORT"
    return "NEUTRAL"


def rsi(values, period=14):
    changes = [values[i] - values[i-1] for i in range(len(values)-period, len(values))]
    gains = sum(max(x, 0) for x in changes) / period
    losses = sum(max(-x, 0) for x in changes) / period
    return 100.0 if losses == 0 else 100 - 100 / (1 + gains / losses)


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def send_telegram(message):
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets are missing")
    payload = urllib.parse.urlencode({"chat_id": CHAT_ID, "text": message}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot" + TOKEN + "/sendMessage", data=payload)
    with urllib.request.urlopen(req, timeout=20) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError("Telegram send failed: " + str(result))


def classify_binance_trend(trend_15m, trend_1h, direction):
    """Classify Binance as context only; it never blocks an OKX signal."""
    if trend_15m is None or trend_1h is None:
        return "UNAVAILABLE"
    if "NEUTRAL" in (trend_15m, trend_1h):
        return "NEUTRAL"
    if trend_15m == direction and trend_1h == direction:
        return "CONFIRMS"
    return "CONFLICTS"


def binance_confirmation(base_asset, direction):
    # Binance Spot is secondary context only; missing data must not block OKX.
    symbol = base_asset + "USDT"
    try:
        trend_15m = trend_direction(binance_spot_candles(symbol, "15m"))
        trend_1h = trend_direction(binance_spot_candles(symbol, "1h"))
        status = classify_binance_trend(trend_15m, trend_1h, direction)
        print("Binance context:", symbol, "15m=", trend_15m, "1h=", trend_1h,
              "wanted=", direction, "status=", status)
        return status
    except Exception as error:
        print("Binance context unavailable for", symbol, "=> OKX signal retained:", error)
        return "UNAVAILABLE"


def analyze(inst_id):
    try:
        # OKX contract direction must agree on both 5m and 15m.
        candles = okx_candles(inst_id, TIMEFRAME)
        trend_5m = trend_direction(okx_candles(inst_id, "5m"))
        trend_15m = trend_direction(candles)
        if trend_5m != trend_15m or trend_5m == "NEUTRAL":
            return None

        closes = [float(c[4]) for c in candles]
        highs = [float(c[2]) for c in candles]
        lows = [float(c[3]) for c in candles]
        volumes = [float(c[5]) for c in candles]
        price = closes[-1]
        candle_time = candles[-1][0]

        middle = sum(closes[-20:]) / 20
        variance = sum((v-middle)**2 for v in closes[-20:]) / 20
        deviation = variance ** 0.5
        upper, lower = middle + 2*deviation, middle - 2*deviation
        strength = rsi(closes)
        macd_now = ema(closes[-35:], 12) - ema(closes[-35:], 26)
        macd_prev = ema(closes[-36:-1], 12) - ema(closes[-36:-1], 26)
        avg_volume = sum(volumes[-21:-1]) / 20
        volume_ratio = volumes[-1] / avg_volume if avg_volume > 0 else 0

        true_ranges = []
        for i in range(len(candles)-14, len(candles)):
            prev_close = closes[i-1]
            true_ranges.append(max(highs[i]-lows[i], abs(highs[i]-prev_close), abs(lows[i]-prev_close)))
        atr_value = sum(true_ranges) / len(true_ranges)
        if atr_value <= 0:
            return None

        direction = trend_15m
        if direction == "LONG":
            setup = price > middle and price < upper and price >= middle + 0.65*(upper-middle)
            score = 40 + (20 if 50 <= strength <= 70 else 0) + (20 if macd_now > macd_prev else 0) + (20 if volume_ratio >= 1.2 else 0)
            if not setup or score < 80:
                return None
            stop, target1, target2 = price-1.5*atr_value, price+1.5*atr_value, price+3*atr_value
        else:
            setup = price < middle and price > lower and price <= middle - 0.65*(middle-lower)
            score = 40 + (20 if 30 <= strength <= 50 else 0) + (20 if macd_now < macd_prev else 0) + (20 if volume_ratio >= 1.2 else 0)
            if not setup or score < 80:
                return None
            stop, target1, target2 = price+1.5*atr_value, price-1.5*atr_value, price-3*atr_value

        base_asset = inst_id.split("-")[0]
        binance_status = binance_confirmation(base_asset, direction)

        return {
            "coin": inst_id, "direction": direction, "price": price,
            "binance_status": binance_status,
            "stop": stop, "target1": target1, "target2": target2,
            "rsi": strength, "volume": volume_ratio, "score": score,
            "time": candle_time, "okx_5m": trend_5m, "okx_15m": trend_15m
        }
    except Exception as error:
        print("Analysis error:", inst_id, error)
        return None


def fmt(value):
    return f"{value:.8g}"


def main():
    print("EYAL CRYPTO RADAR - OKX SWAP + BINANCE SPOT TREND FILTER")
    state = load_state()
    tickers = [x for x in okx("/api/v5/market/tickers?instType=SWAP")
               if x.get("instId", "").endswith("-USDT-SWAP")]
    tickers.sort(key=lambda x: float(x.get("volCcy24h") or 0), reverse=True)
    selected = tickers[:MAX_COINS]
    print("OKX USDT swaps selected:", len(selected))

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        signals = [x for x in pool.map(analyze, [t["instId"] for t in selected]) if x]

    sent = 0
    for signal in signals:
        key = signal["coin"] + "|" + signal["direction"]
        last_sent = float(state.get(key, 0))
        if time.time() - last_sent < COOLDOWN_SECONDS:
            continue
        message = (
            "🚨 EYAL CRYPTO RADAR – OKX SWAP\n"
            "━━━━━━━━━━━━━━\n"
            f"🪙 חוזה: {signal['coin']}\n"
            f"📊 כיוון: {signal['direction']}\n"
            f"💰 מחיר סגירת נר האיתות: {fmt(signal['price'])}\n"
            f"🛑 סטופ לוס: {fmt(signal['stop'])}\n"
            f"🎯 יעד 1: {fmt(signal['target1'])}\n"
            f"🎯 יעד 2: {fmt(signal['target2'])}\n"
            f"💪 ציון טכני: {signal['score']}/100 | RSI: {signal['rsi']:.1f}\n"
            f"📊 מחזור: פי {signal['volume']:.2f} מהממוצע\n"
            f"🔎 Binance Spot: {signal['binance_status']} (מידע משלים בלבד)\n"
            "ℹ️ המחיר הוא סגירת הנר האחרון שהושלם, ולא מחיר ביצוע מובטח.\n"
            "✅ מגמת האיתות נקבעת לפי OKX 5m + 15m.\n"
            "⚖️ Binance Spot אינו חוסם איתותי OKX.\n"
            "⚠️ איתות טכני בלבד – אין פתיחת עסקאות אוטומטית."
        )
        send_telegram(message)
        state[key] = time.time()
        save_state(state)
        sent += 1
        print("Telegram signal sent:", key)

    print("OKX scan complete | signals:", len(signals), "| sent:", sent)


if __name__ == "__main__":
    main()
