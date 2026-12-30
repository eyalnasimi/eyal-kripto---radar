import os
import json
import time
import urllib.request
import urllib.parse

BINANCE = "https://data-api.binance.vision"
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "426609601")

STATE_FILE = "state.json"
MAX_COINS = 80

def api(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "EyalCryptoRadar/1.0"}
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.loads(response.read().decode())

def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print("חסר חיבור לטלגרם")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": CHAT_ID,
        "text": message
    }).encode()

    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=15) as response:
        print("הודעה נשלחה לטלגרם")

def load_state():
    try:
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    except:
        return {}

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)

def ema(values, period=20):
    multiplier = 2 / (period + 1)
    result = values[0]
    for value in values[1:]:
        result = (value - result) * multiplier + result
    return result

def scan():
    state = load_state()
    new_state = {}

    tickers = api(BINANCE + "/api/v3/ticker/24hr")

    # בחירת 80 המטבעות בעלי מחזור המסחר הגבוה ביותר מול USDT
    candidates = [
        t for t in tickers
        if t["symbol"].endswith("USDT")
        and float(t["quoteVolume"]) > 1000000
    ]

    candidates.sort(
        key=lambda x: float(x["quoteVolume"]),
        reverse=True
    )

    symbols = [t["symbol"] for t in candidates[:MAX_COINS]]

    for symbol in symbols:
        try:
            url = (
                BINANCE + "/api/v3/klines?"
                + urllib.parse.urlencode({
                    "symbol": symbol,
                    "interval": "5m",
                    "limit": 50
                })
            )

            candles = api(url)

            # שימוש בנרות סגורים בלבד
            closed = candles[:-1]

            if len(closed) < 22:
                continue

            previous = closed[-21:-1]
            last = closed[-1]

            close = float(last[4])
            volume = float(last[5])
            candle_time = last[0]

            highs = [float(c[2]) for c in previous]
            resistance = max(highs)

            average_volume = sum(
                float(c[5]) for c in previous
            ) / len(previous)

            closes = [float(c[4]) for c in closed]
            ema20 = ema(closes[-21:])
            ema20_previous = ema(closes[-22:-1])

            breakout = (
                close > resistance
                and volume > average_volume * 1.5
                and close > ema20
            )

            distance = (resistance - close) / resistance * 100

            pre_breakout = (
                not breakout
                and 0 <= distance <= 1.0
                and volume > average_volume * 1.2
                and close > ema20
                and ema20 > ema20_previous
            )

            signal = None

            if breakout:
                signal = "BREAKOUT"
            elif pre_breakout:
                signal = "PRE"

            if signal:
                key = f"{symbol}_{signal}"

                # לא לשלוח שוב את אותו סוג איתות ברצף
                if state.get(symbol) != signal:
                    if signal == "BREAKOUT":
                        message = (
                            f"🚀 פריצה למעלה!\n"
                            f"מטבע: {symbol}\n"
                            f"מחיר: {close}\n"
                            f"מחזור: פי {volume / average_volume:.1f} מהממוצע\n"
                            f"מסגרת זמן: 5 דקות\n"
                            f"מסחר: Binance Spot"
                        )
                    else:
                        message = (
                            f"👀 מטבע מתקרב לפריצה!\n"
                            f"מטבע: {symbol}\n"
                            f"מחיר: {close}\n"
                            f"מרחק מההתנגדות: {distance:.2f}%\n"
                            f"מחזור: פי {volume / average_volume:.1f} מהממוצע\n"
                            f"מסגרת זמן: 5 דקות\n"
                            f"מסחר: Binance Spot"
                        )

                    send_telegram(message)

                new_state[symbol] = signal

            time.sleep(0.05)

        except Exception as e:
            print(f"שגיאה במטבע {symbol}: {e}")

    save_state(new_state)
    print(f"הסריקה הסתיימה. נבדקו {len(symbols)} מטבעות.")

if __name__ == "__main__":
    scan()
