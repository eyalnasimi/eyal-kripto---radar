import os
import json
import time
import math
import urllib.request
import urllib.parse
import urllib.error
from decimal import Decimal, ROUND_DOWN, ROUND_UP

# ============================================================
# Eyal Crypto Radar - Binance USD-M Futures (signals only)
# No API key is used. The scanner does NOT open or close trades.
# ============================================================

BINANCE_FUTURES = "https://fapi.binance.com"

TELEGRAM_TOKEN = "".join(os.getenv("TELEGRAM_TOKEN", "").split())
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

STATE_FILE = "state.json"

# Account and risk assumptions (USDT)
ACCOUNT_EQUITY_USDT = 2000.0
RISK_PERCENT = 1.0
PLANNED_LEVERAGE = 10.0
MAX_NOTIONAL_USDT = ACCOUNT_EQUITY_USDT * PLANNED_LEVERAGE

# Market filters
MIN_QUOTE_VOLUME = 1_000_000
INTERVAL = "5m"
KLINE_LIMIT = 80
ALERT_COOLDOWN = 3600

# Signal thresholds
EARLY_MAX_DISTANCE_PERCENT = 0.60
EARLY_MIN_VOLUME_RATIO = 1.15
CONFIRMED_MIN_VOLUME_RATIO = 1.50
MAX_STOP_DISTANCE_PERCENT = 3.0

# Avoid scanning stablecoins and leveraged tokens where identifiable
STABLECOINS = {
    "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USDP",
    "DAI", "USDE", "USD1", "USDS", "UST", "USTC", "EUR"
}
LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR")


def api(url):
    for attempt in range(3):
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "EyalCryptoRadar/4.1"}
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))

        except urllib.error.HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            print(f"Binance HTTP error {error.code}: {details}")

            if error.code == 429 or error.code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            raise

        except Exception as error:
            print(f"Binance connection error: {error}")
            if attempt == 2:
                raise
            time.sleep(2)

    raise Exception("Binance Futures API unavailable")
def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print("Missing Telegram settings")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": CHAT_ID,
        "text": message
    }).encode("utf-8")

    request = urllib.request.Request(url, data=data)

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))

        if result.get("ok"):
            print("Telegram message sent")
            return True

        print("Telegram rejected message:", result)
        return False

    except Exception as error:
        print("Telegram error:", error)
        return False


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(state, file)


def ema(values, period):
    if len(values) < period:
        return None

    multiplier = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period

    for value in values[period:]:
        result = (value - result) * multiplier + result

    return result


def rsi(values, period=14):
    if len(values) < period + 1:
        return None

    changes = [
        values[index] - values[index - 1]
        for index in range(len(values) - period, len(values))
    ]

    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]

    average_gain = sum(gains) / period
    average_loss = sum(losses) / period

    if average_loss == 0:
        return 100.0

    relative_strength = average_gain / average_loss
    return 100.0 - (100.0 / (1.0 + relative_strength))


def atr(candles, period=14):
    if len(candles) < period + 1:
        return None

    ranges = []
    for index in range(len(candles) - period, len(candles)):
        high = float(candles[index][2])
        low = float(candles[index][3])
        previous_close = float(candles[index - 1][4])

        true_range = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close)
        )
        ranges.append(true_range)

    return sum(ranges) / len(ranges)


def bollinger(values, period=20):
    recent = values[-period:]
    middle = sum(recent) / period
    variance = sum((value - middle) ** 2 for value in recent) / period
    deviation = math.sqrt(variance)
    return middle, middle + 2 * deviation, middle - 2 * deviation


def floor_to_step(value, step):
    if not step or step <= 0:
        return value
    value_decimal = Decimal(str(value))
    step_decimal = Decimal(str(step))
    return float(
        (value_decimal / step_decimal).to_integral_value(
            rounding=ROUND_DOWN
        ) * step_decimal
    )


def round_price(value, tick_size, direction):
    if not tick_size or tick_size <= 0:
        return value

    value_decimal = Decimal(str(value))
    tick_decimal = Decimal(str(tick_size))
    rounding = ROUND_DOWN if direction == "down" else ROUND_UP

    return float(
        (value_decimal / tick_decimal).to_integral_value(
            rounding=rounding
        ) * tick_decimal
    )


def price_text(value):
    return f"{value:.8g}"


def get_futures_symbols(tickers):
    exchange = api(BINANCE_FUTURES + "/fapi/v1/exchangeInfo")

    rules = {}
    for item in exchange.get("symbols", []):
        if (
            item.get("quoteAsset") != "USDT"
            or item.get("status") != "TRADING"
            or item.get("contractType") != "PERPETUAL"
        ):
            continue

        base_asset = item.get("baseAsset", "")
        if base_asset in STABLECOINS or base_asset.endswith(LEVERAGED_SUFFIXES):
            continue

        lot_step = 0.0
        min_qty = 0.0
        tick_size = 0.0

        for rule in item.get("filters", []):
            if rule.get("filterType") == "LOT_SIZE":
                lot_step = float(rule.get("stepSize", 0))
                min_qty = float(rule.get("minQty", 0))
            elif rule.get("filterType") == "PRICE_FILTER":
                tick_size = float(rule.get("tickSize", 0))

        rules[item["symbol"]] = {
            "quantity_precision": int(item.get("quantityPrecision", 3)),
            "price_precision": int(item.get("pricePrecision", 2)),
            "step_size": lot_step,
            "min_qty": min_qty,
            "tick_size": tick_size
        }

    candidates = []
    for ticker in tickers:
        symbol = ticker.get("symbol")
        if symbol not in rules:
            continue

        quote_volume = float(ticker.get("quoteVolume", 0))
        if quote_volume >= MIN_QUOTE_VOLUME:
            ticker["_quote_volume"] = quote_volume
            candidates.append(ticker)

    candidates.sort(
        key=lambda item: item["_quote_volume"],
        reverse=True
    )

    return candidates, rules


def build_trade_plan(direction, entry, stop, rules):
    if entry <= 0 or stop <= 0:
        return None

    if direction == "LONG" and stop >= entry:
        return None
    if direction == "SHORT" and stop <= entry:
        return None

    risk_per_unit = abs(entry - stop)
    if risk_per_unit <= 0:
        return None

    stop_distance_percent = (risk_per_unit / entry) * 100.0
    if stop_distance_percent > MAX_STOP_DISTANCE_PERCENT:
        return None

    risk_budget = ACCOUNT_EQUITY_USDT * (RISK_PERCENT / 100.0)

    # Quantity is calculated from the planned loss at the stop.
    quantity_by_risk = risk_budget / risk_per_unit

    # Cap notional exposure at account equity x planned leverage.
    quantity_by_notional = MAX_NOTIONAL_USDT / entry
    quantity = min(quantity_by_risk, quantity_by_notional)

    quantity = floor_to_step(quantity, rules.get("step_size", 0))
    if quantity <= 0 or quantity < rules.get("min_qty", 0):
        return None

    notional = quantity * entry
    margin_estimate = notional / PLANNED_LEVERAGE
    actual_risk = quantity * risk_per_unit

    if direction == "LONG":
        target1 = entry + (risk_per_unit * 2)
        target2 = entry + (risk_per_unit * 3)
        stop = round_price(stop, rules.get("tick_size", 0), "down")
        target1 = round_price(target1, rules.get("tick_size", 0), "down")
        target2 = round_price(target2, rules.get("tick_size", 0), "down")
    else:
        target1 = entry - (risk_per_unit * 2)
        target2 = entry - (risk_per_unit * 3)
        stop = round_price(stop, rules.get("tick_size", 0), "up")
        target1 = round_price(target1, rules.get("tick_size", 0), "up")
        target2 = round_price(target2, rules.get("tick_size", 0), "up")

    return {
        "entry": entry,
        "stop": stop,
        "target1": target1,
        "target2": target2,
        "quantity": quantity,
        "notional": notional,
        "margin": margin_estimate,
        "actual_risk": actual_risk,
        "stop_distance_percent": stop_distance_percent
    }


def analyze(symbol, ticker, rules):
    query = urllib.parse.urlencode({
        "symbol": symbol,
        "interval": INTERVAL,
        "limit": KLINE_LIMIT
    })
    candles = api(BINANCE_FUTURES + "/fapi/v1/klines?" + query)

    # Use closed candles only; ignore the currently forming candle.
    closed = candles[:-1]

    # Higher-timeframe confirmation: 15m trend must agree with the SHORT.
    trend_query = urllib.parse.urlencode({
        "symbol": symbol,
        "interval": "15m",
        "limit": 80
    })
    trend_candles = api(BINANCE_FUTURES + "/fapi/v1/klines?" + trend_query)[:-1]
    if len(trend_candles) < 55:
        return []
    trend_closes = [float(candle[4]) for candle in trend_candles]
    trend_ema20 = ema(trend_closes[-60:], 20)
    trend_ema50 = ema(trend_closes[-60:], 50)
    trend_close = trend_closes[-1]
    if trend_ema20 is None or trend_ema50 is None:
        return []
    if len(closed) < 55:
        return []

    closes = [float(candle[4]) for candle in closed]
    last = closed[-1]
    close = float(last[4])
    high = float(last[2])
    low = float(last[3])

    previous = closed[-21:-1]
    resistance = max(float(candle[2]) for candle in previous)
    support = min(float(candle[3]) for candle in previous)

    average_volume = sum(float(candle[5]) for candle in previous) / len(previous)
    current_volume = float(last[5])
    if average_volume <= 0:
        return []

    volume_ratio = current_volume / average_volume

    ema20 = ema(closes[-60:], 20)
    ema50 = ema(closes[-60:], 50)
    current_rsi = rsi(closes, 14)
    current_atr = atr(closed, 14)

    if (
        ema20 is None or ema50 is None
        or current_rsi is None or current_atr is None
        or current_atr <= 0
    ):
        return []

    bb_middle, bb_upper, bb_lower = bollinger(closes, 20)
    current_price = float(ticker["lastPrice"])

    signals = []
    symbol_rules = rules[symbol]

    # ---------------- LONG ----------------
    long_trend = ema20 > ema50 and close > ema20
    long_momentum = 50 <= current_rsi <= 72

    if False and long_trend and long_momentum:  # LONG alerts are handled by Binance Spot to avoid duplicates.
        long_breakout = (
            close > resistance
            and volume_ratio >= CONFIRMED_MIN_VOLUME_RATIO
            and close <= resistance * 1.01
        )

        distance_to_resistance = (
            max(0.0, (resistance - close) / resistance * 100.0)
        )
        long_early = (
            close <= resistance
            and distance_to_resistance <= EARLY_MAX_DISTANCE_PERCENT
            and volume_ratio >= EARLY_MIN_VOLUME_RATIO
            and current_price <= resistance * 1.01
        )

        if long_breakout or long_early:
            entry = current_price
            stop = max(
                support - (0.25 * current_atr),
                entry - (1.5 * current_atr)
            )

            plan = build_trade_plan("LONG", entry, stop, symbol_rules)
            if plan:
                signals.append({
                    "direction": "LONG",
                    "stage": "CONFIRMED" if long_breakout else "EARLY",
                    "volume_ratio": volume_ratio,
                    "rsi": current_rsi,
                    "level": resistance,
                    "bb_upper": bb_upper,
                    "bb_middle": bb_middle,
                    **plan
                })

    # ---------------- SHORT ----------------
    short_trend = ema20 < ema50 and close < ema20
    short_momentum = 28 <= current_rsi <= 50

    if short_trend and short_momentum and trend_ema20 < trend_ema50 and trend_close < trend_ema20:
        short_breakdown = (
            close < support
            and volume_ratio >= CONFIRMED_MIN_VOLUME_RATIO
            and close >= support * 0.99
        )

        distance_to_support = (
            max(0.0, (close - support) / support * 100.0)
        )
        short_early = (
            close >= support
            and distance_to_support <= EARLY_MAX_DISTANCE_PERCENT
            and volume_ratio >= EARLY_MIN_VOLUME_RATIO
            and current_price >= support * 0.99
        )

        if short_breakdown or short_early:
            entry = current_price
            stop = min(
                resistance + (0.25 * current_atr),
                entry + (1.5 * current_atr)
            )

            plan = build_trade_plan("SHORT", entry, stop, symbol_rules)
            if plan:
                signals.append({
                    "direction": "SHORT",
                    "stage": "CONFIRMED" if short_breakdown else "EARLY",
                    "volume_ratio": volume_ratio,
                    "rsi": current_rsi,
                    "level": support,
                    "bb_lower": bb_lower,
                    "bb_middle": bb_middle,
                    **plan
                })

    return signals


def make_message(symbol, signal):
    direction = signal["direction"]
    stage = signal["stage"]

    if direction == "LONG":
        direction_title = "🟢 LONG – תוכנית לפתיחת עסקת קנייה"
        level_title = "התנגדות למעקב"
    else:
        direction_title = "🔴 SHORT – תוכנית לפתיחת עסקת מכירה"
        level_title = "תמיכה למעקב"

    if stage == "EARLY":
        stage_title = "⏳ איתות מוקדם – לפני אישור פריצה/שבירה"
    else:
        stage_title = "🚀 איתות מאושר – פריצה/שבירה בנר סגור"

    return (
        f"{direction_title}\n"
        f"{stage_title}\n\n"
        f"צמד: {symbol}\n"
        f"בורסה: Binance USD-M Futures\n"
        f"מסגרת זמן: {INTERVAL} | מגמה מאשרת: 15 דקות\n"
        f"מינוף מתוכנן: x{PLANNED_LEVERAGE:g} | מצב: Isolated\n\n"
        f"מחיר כניסה משוער: {price_text(signal['entry'])}\n"
        f"סטופ לוס: {price_text(signal['stop'])}\n"
        f"יעד 1 (1:2): {price_text(signal['target1'])}\n"
        f"יעד 2 (1:3): {price_text(signal['target2'])}\n\n"
        f"סיכון מתוכנן: {RISK_PERCENT:.2f}% מהתיק "
        f"(כ-${ACCOUNT_EQUITY_USDT * RISK_PERCENT / 100:.2f})\n"
        f"כמות משוערת: {signal['quantity']:.8g}\n"
        f"שווי פוזיציה משוער: ${signal['notional']:.2f}\n"
        f"ביטחונות משוערים ב-x10: ${signal['margin']:.2f}\n"
        f"הפסד משוער בסטופ: ${signal['actual_risk']:.2f}\n"
        f"מרחק לסטופ: {signal['stop_distance_percent']:.2f}%\n\n"
        f"מחזור מסחר: פי {signal['volume_ratio']:.2f} מהממוצע\n"
        f"RSI: {signal['rsi']:.1f}\n"
        f"{level_title}: {price_text(signal['level'])}\n\n"
        f"⚠️ איתות ותוכנית חישוב בלבד – לא נפתחת עסקה אוטומטית.\n"
        f"יש לוודא מחיר, כמות, מינוף x10 ו-Isolated בבורסה לפני פעולה.\n"
        f"הסיכון בפועל עלול להיות גבוה מהחישוב בגלל עמלות, החלקה ופערי ביצוע."
    )


def scan():
    state = load_state()

    tickers = api(BINANCE_FUTURES + "/fapi/v1/ticker/24hr")
    candidates, rules = get_futures_symbols(tickers)

    sent = 0
    checked = 0
    errors = 0

    print(f"Found {len(candidates)} liquid USDT perpetual Futures pairs | SHORT alerts only; LONG from Spot")
    print(
        f"Account: ${ACCOUNT_EQUITY_USDT:.2f}, "
        f"risk: {RISK_PERCENT:.2f}%, "
        f"planned leverage: x{PLANNED_LEVERAGE:g}"
    )

    for ticker in candidates:
        symbol = ticker["symbol"]

        try:
            checked += 1
            signals = analyze(symbol, ticker, rules)

            for signal in signals:
                state_key = f"{symbol}_{signal['direction']}_{signal['stage']}"
                last_alert = float(state.get(state_key, 0))
                now = time.time()

                if now - last_alert >= ALERT_COOLDOWN:
                    message = make_message(symbol, signal)

                    if send_telegram(message):
                        state[state_key] = now
                        save_state(state)
                        sent += 1

        except Exception as error:
            errors += 1
            print(f"Error {symbol}: {error}")

        # Small pause to reduce API pressure.
        time.sleep(0.12)

    save_state(state)

    print(
        f"Scan finished. Checked: {checked}, "
        f"Alerts sent: {sent}, Errors: {errors}"
    )


if __name__ == "__main__":
    scan()
