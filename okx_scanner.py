import json
import os
import urllib.request
import urllib.parse
import concurrent.futures

BASE_URL = "https://www.okx.com"
TIMEFRAME = "15m"
MAX_COINS = 40
STATE_FILE = "scanner_state.json"


def get_data(path):
    request = urllib.request.Request(
        BASE_URL + path,
        headers={"User-Agent": "EyalCryptoRadar/2.0"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def ema(values, period):
    if len(values) < period:
        return None

    result = sum(values[:period]) / period
    multiplier = 2 / (period + 1)

    for value in values[period:]:
        result = (value - result) * multiplier + result

    return result


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, indent=2)


def send_telegram(message):
    token = os.environ.get("TELEGRAM_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        raise RuntimeError("Telegram secrets are missing")

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    payload = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML"
    }).encode("utf-8")

    request = urllib.request.Request(url, data=payload)

    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.loads(response.read().decode("utf-8"))

    if not result.get("ok"):
        raise RuntimeError("Telegram message failed")


def analyze(inst_id):
    try:
        result = get_data(
            f"/api/v5/market/candles?instId={inst_id}&bar={TIMEFRAME}&limit=100"
        )

        raw_candles = result.get("data", [])

        # שימוש בנרות סגורים בלבד
        candles = [
            candle for candle in reversed(raw_candles)
            if len(candle) > 8 and candle[8] == "1"
        ]

        if len(candles) < 50:
            return None

        closes = [float(c[4]) for c in candles]
        highs = [float(c[2]) for c in candles]
        lows = [float(c[3]) for c in candles]
        volumes = [float(c[5]) for c in candles]

        price = closes[-1]
        candle_time = candles[-1][0]

        # Bollinger Bands
        middle = sum(closes[-20:]) / 20

        variance = sum(
            (value - middle) ** 2 for value in closes[-20:]
        ) / 20

        deviation = variance ** 0.5
        upper = middle + 2 * deviation
        lower = middle - 2 * deviation

        if upper <= middle or middle <= lower:
            return None

        # RSI
        changes = [
            closes[i] - closes[i - 1]
            for i in range(len(closes) - 14, len(closes))
        ]

        gains = [max(change, 0) for change in changes]
        losses = [max(-change, 0) for change in changes]

        avg_gain = sum(gains) / 14
        avg_loss = sum(losses) / 14

        rsi = (
            100 if avg_loss == 0
            else 100 - (100 / (1 + avg_gain / avg_loss))
        )

        # MACD momentum
        macd_now = (
            ema(closes[-35:], 12) - ema(closes[-35:], 26)
        )

        macd_previous = (
            ema(closes[-36:-1], 12) -
            ema(closes[-36:-1], 26)
        )

        # Volume comparison
        average_volume = sum(volumes[-21:-1]) / 20

        volume_ratio = (
            volumes[-1] / average_volume
            if average_volume > 0 else 0
        )

        # ATR volatility calculation
        true_ranges = []

        for i in range(-14, 0):
            previous_close = closes[i - 1]

            true_ranges.append(max(
                highs[i] - lows[i],
                abs(highs[i] - previous_close),
                abs(lows[i] - previous_close)
            ))

        atr = sum(true_ranges) / len(true_ranges)

        if atr <= 0:
            return None

        # LONG setup: approaching upper Bollinger Band
        long_setup = (
            price > middle
            and price < upper
            and price >= middle + 0.65 * (upper - middle)
        )

        # SHORT setup: approaching lower Bollinger Band
        short_setup = (
            price < middle
            and price > lower
            and price <= middle - 0.65 * (middle - lower)
        )

        if long_setup:
            score = 40
            score += 20 if 50 <= rsi <= 70 else 0
            score += 20 if macd_now > macd_previous else 0
            score += 20 if volume_ratio >= 1.2 else 0

            if score >= 80:
                return {
                    "coin": inst_id,
                    "direction": "LONG",
                    "price": price,
                    "stop": price - 1.5 * atr,
                    "target1": price + 1.5 * atr,
                    "target2": price + 3 * atr,
                    "rsi": rsi,
                    "volume": volume_ratio,
                    "score": score,
                    "time": candle_time
                }

        if short_setup:
            score = 40
            score += 20 if 30 <= rsi <= 50 else 0
            score += 20 if macd_now < macd_previous else 0
            score += 20 if volume_ratio >= 1.2 else 0

            if score >= 80:
                return {
                    "coin": inst_id,
                    "direction": "SHORT",
                    "price": price,
                    "stop": price + 1.5 * atr,
                    "target1": price - 1.5 * atr,
                    "target2": price - 3 * atr,
                    "rsi": rsi,
                    "volume": volume_ratio,
                    "score": score,
                    "time": candle_time
                }

    except Exception as error:
        print("Error:", inst_id, error)

    return None


def format_price(price):
    return f"{price:.8g}"


def main():
    print("EYAL CRYPTO RADAR - STARTING")

    state = load_state()

    result = get_data(
        "/api/v5/market/tickers?instType=SWAP"
    )

    tickers = [
        item for item in result.get("data", [])
        if item.get("instId", "").endswith("-USDT-SWAP")
    ]

    tickers.sort(
        key=lambda item: float(item.get("volCcy24h") or 0),
        reverse=True
    )

    selected = tickers[:MAX_COINS]

    print("Coins selected:", len(selected))

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        results = executor.map(
            analyze,
            [item["instId"] for item in selected]
        )

    signals = [signal for signal in results if signal]

    sent_count = 0

    for signal in signals:
        key = signal["coin"] + "|" + signal["direction"]

        if state.get(key) == signal["time"]:
            print("Already sent:", key)
            continue

        message = (
            "🚨 <b>EYAL CRYPTO RADAR</b>\n"
            "━━━━━━━━━━━━━━\n"
            f"🪙 מטבע: <b>{signal['coin']}</b>\n"
            f"📊 כיוון: <b>{signal['direction']}</b>\n"
            f"💰 מחיר כניסה משוער: {format_price(signal['price'])}\n"
            f"🛑 סטופ לוס: {format_price(signal['stop'])}\n"
            f"🎯 יעד רווח 1: {format_price(signal['target1'])}\n"
            f"🎯 יעד רווח 2: {format_price(signal['target2'])}\n"
            f"💪 עוצמת איתות: {signal['score']}%\n"
            f"📈 RSI: {signal['rsi']:.1f}\n"
            f"📊 מחזור מסחר: {signal['volume']:.2f}x\n"
            "⚖️ מינוף: לא נקבע אוטומטית\n"
            "━━━━━━━━━━━━━━\n"
            "⚠️ איתות טכני בלבד – אינו מבטיח פריצה."
        )

        send_telegram(message)

        state[key] = signal["time"]
        save_state(state)

        sent_count += 1

        print("Telegram signal sent:", key)

    print("SCAN FINISHED")
    print("Signals found:", len(signals))
    print("New alerts sent:", sent_count)


if __name__ == "__main__":
    main()
