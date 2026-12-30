import os
import json
import time
import math
import urllib.request
import urllib.parse
import urllib.error

BINANCE = "https://data-api.binance.vision"

TELEGRAM_TOKEN = "".join(
    os.getenv("TELEGRAM_TOKEN", "").split()
)
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

STATE_FILE = "state.json"

MIN_QUOTE_VOLUME = 1_000_000
MIN_VOLUME_RATIO = 1.5
ALERT_COOLDOWN = 3600

MAX_RISK_PERCENT = 3.0
MIN_RISK_PERCENT = 0.25

STABLECOINS = {
    "USDT", "USDC", "BUSD", "FDUSD", "TUSD",
    "USDP", "DAI", "USDE", "USD1", "USDS",
    "RWUSD", "UST", "USTC", "EUR"
}

LEVERAGED_SUFFIXES = (
    "UP", "DOWN", "BULL", "BEAR"
)


def api(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "EyalCryptoRadar/3.0"}
            )
            with urllib.request.urlopen(req, timeout=20) as response:
                return json.loads(response.read().decode())

        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            raise

        except Exception:
            if attempt == 2:
                raise
            time.sleep(2)

    raise Exception("Binance API unavailable")


def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print("Missing Telegram settings")
        return False

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_TOKEN}/sendMessage"
    )

    data = urllib.parse.urlencode({
        "chat_id": CHAT_ID,
        "text": message
    }).encode()

    req = urllib.request.Request(url, data=data)

    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            result = json.loads(response.read().decode())

            if result.get("ok"):
                print("Telegram message sent")
                return True

            print("Telegram rejected message:", result)
            return False

    except Exception as e:
        print("Telegram error:", e)
        return False


def load_state():
    try:
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def ema(values, period):
    if len(values) < period:
        return None

    multiplier = 2 / (period + 1)
    result = sum(values[:period]) / period

    for value in values[period:]:
        result = (
            (value - result) * multiplier + result
        )

    return result


def rsi(values, period=14):
    changes = [
        values[i] - values[i - 1]
        for i in range(len(values) - period, len(values))
    ]

    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    if avg_loss == 0:
        return 100

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def atr(candles, period=14):
    ranges = []

    for i in range(-period, 0):
        high = float(candles[i][2])
        low = float(candles[i][3])
        previous_close = float(candles[i - 1][4])

        tr = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close)
        )

        ranges.append(tr)

    return sum(ranges) / period


def bollinger(values, period=20):
    recent = values[-period:]
    middle = sum(recent) / period

    variance = sum(
        (x - middle) ** 2 for x in recent
    ) / period

    deviation = math.sqrt(variance)

    return middle + 2 * deviation


def price_text(value):
    return f"{value:.8g}"


def get_symbols(tickers):
    exchange = api(
        BINANCE + "/api/v3/exchangeInfo"
    )

    allowed = {
        item["symbol"]: item["baseAsset"]
        for item in exchange["symbols"]
        if item["quoteAsset"] == "USDT"
        and item["status"] == "TRADING"
        and item.get("isSpotTradingAllowed", True)
    }

    candidates = []

    for ticker in tickers:
        symbol = ticker["symbol"]

        if symbol not in allowed:
            continue

        base_asset = allowed[symbol]

        # סינון מטבעות יציבים
        if base_asset in STABLECOINS:
            continue

        # סינון מטבעות ממונפים
        if base_asset.endswith(LEVERAGED_SUFFIXES):
            continue

        quote_volume = float(ticker["quoteVolume"])

        if quote_volume >= MIN_QUOTE_VOLUME:
            candidates.append(ticker)

    candidates.sort(
        key=lambda x: float(x["quoteVolume"]),
        reverse=True
    )

    return candidates


def analyze(symbol, ticker):
    url = (
        BINANCE + "/api/v3/klines?"
        + urllib.parse.urlencode({
            "symbol": symbol,
            "interval": "5m",
            "limit": 80
        })
    )

    candles = api(url)

    # נרות סגורים בלבד
    closed = candles[:-1]

    if len(closed) < 51:
        return None

    closes = [float(c[4]) for c in closed]

    last = closed[-1]
    close = float(last[4])

    previous = closed[-21:-1]

    resistance = max(
        float(c[2]) for c in previous
    )

    average_volume = sum(
        float(c[5]) for c in previous
    ) / len(previous)

    current_volume = float(last[5])

    if average_volume <= 0:
        return None

    volume_ratio = current_volume / average_volume

    ema20 = ema(closes[-50:], 20)
    ema50 = ema(closes[-50:], 50)

    current_rsi = rsi(closes)

    bb_now = bollinger(closes[-20:])
    bb_previous = bollinger(closes[-21:-1])

    current_atr = atr(closed)

    current_price = float(ticker["lastPrice"])

    # תנאי פריצה מאושרת
    if close <= resistance:
        return None

    if volume_ratio < MIN_VOLUME_RATIO:
        return None

    if ema20 is None or ema50 is None:
        return None

    if ema20 <= ema50 or close <= ema20:
        return None

    if not 50 <= current_rsi <= 70:
        return None

    if bb_now <= bb_previous:
        return None

    # לא לרדוף אחרי מחיר שכבר התרחק
    if current_price < resistance:
        return None

    if current_price > close * 1.005:
        return None

    entry = current_price

    # סטופ מתחת להתנגדות, עם מרחק מינימלי
    stop_distance = max(
        0.5 * current_atr,
        entry * (MIN_RISK_PERCENT / 100)
    )

    stop = min(
        resistance - (0.5 * current_atr),
        entry - stop_distance
    )

    if stop <= 0 or stop >= entry:
        return None

    risk = entry - stop
    risk_percent = (risk / entry) * 100

    if risk_percent < MIN_RISK_PERCENT:
        return None

    if risk_percent > MAX_RISK_PERCENT:
        return None

    target1 = entry + (risk * 2)
    target2 = entry + (risk * 3)

    return {
        "entry": entry,
        "stop": stop,
        "target1": target1,
        "target2": target2,
        "rsi": current_rsi,
        "volume_ratio": volume_ratio,
        "resistance": resistance,
        "risk_percent": risk_percent
    }


def make_message(symbol, signal):
    return (
        f"🚀 איתות קנייה – פריצה מאושרת\n\n"
        f"מטבע: {symbol}\n"
        f"מסחר: Binance Spot\n"
        f"מסגרת זמן: 5 דקות\n\n"
        f"🟢 מחיר כניסה: {price_text(signal['entry'])}\n"
        f"🔴 סטופ לוס: {price_text(signal['stop'])}\n"
        f"🎯 יעד רווח 1: {price_text(signal['target1'])}\n"
        f"🎯 יעד רווח 2: {price_text(signal['target2'])}\n\n"
        f"מחזור מסחר: פי {signal['volume_ratio']:.2f}\n"
        f"RSI: {signal['rsi']:.1f}\n"
        f"רמת התנגדות: {price_text(signal['resistance'])}\n"
        f"סיכון למחיר הסטופ: {signal['risk_percent']:.2f}%\n\n"
        f"יחס סיכון/סיכוי: 1:2 ו-1:3\n"
        f"⚠️ איתות לבדיקה, לא הוראת קנייה אוטומטית."
    )


def scan():
    state = load_state()

    tickers = api(
        BINANCE + "/api/v3/ticker/24hr"
    )

    candidates = get_symbols(tickers)

    sent = 0
    checked = 0

    print(
        f"Found {len(candidates)} liquid USDT pairs"
    )

    for ticker in candidates:
        symbol = ticker["symbol"]

        try:
            checked += 1

            signal = analyze(symbol, ticker)

            if signal is not None:
                last_alert = float(state.get(symbol, 0))
                now = time.time()

                if now - last_alert >= ALERT_COOLDOWN:
                    message = make_message(symbol, signal)

                    if send_telegram(message):
                        state[symbol] = now
                        save_state(state)
                        sent += 1

        except Exception as e:
            print(f"Error {symbol}: {e}")

        # השהיה לצמצום עומס על שרת Binance
        time.sleep(0.12)

    save_state(state)

    print(
        f"Scan finished. "
        f"Checked: {checked}, "
        f"Alerts sent: {sent}"
    )


if __name__ == "__main__":
    scan()
