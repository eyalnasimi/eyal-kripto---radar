import json
import urllib.request
import concurrent.futures
import time

BASE_URL = "https://www.okx.com"
TIMEFRAME = "15m"
MAX_COINS = 40

def get_data(path):
    request = urllib.request.Request(
        BASE_URL + path,
        headers={"User-Agent": "EyalCryptoRadar/1.0"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))

def ema(values, period):
    result = sum(values[:period]) / period
    multiplier = 2 / (period + 1)
    for value in values[period:]:
        result = (value - result) * multiplier + result
    return result

def analyze(inst_id):
    try:
        result = get_data(
            f"/api/v5/market/candles?instId={inst_id}&bar={TIMEFRAME}&limit=100"
        )

        candles = result.get("data", [])
        if len(candles) < 50:
            return None

        candles = list(reversed(candles))
        closes = [float(c[4]) for c in candles]
        volumes = [float(c[5]) for c in candles]

        price = closes[-1]
        previous = closes[-2]

        middle = sum(closes[-20:]) / 20
        variance = sum((x - middle) ** 2 for x in closes[-20:]) / 20
        deviation = variance ** 0.5
        upper = middle + 2 * deviation
        lower = middle - 2 * deviation

        gains = []
        losses = []
        for i in range(-14, 0):
            change = closes[i] - closes[i - 1]
            gains.append(max(change, 0))
            losses.append(max(-change, 0))

        avg_gain = sum(gains) / 14
        avg_loss = sum(losses) / 14
        rsi = 100 if avg_loss == 0 else 100 - (
            100 / (1 + avg_gain / avg_loss)
        )

        macd_now = ema(closes[-35:], 12) - ema(closes[-35:], 26)
        macd_previous = (
            ema(closes[-36:-1], 12) - ema(closes[-36:-1], 26)
        )

        average_volume = sum(volumes[-21:-1]) / 20
        volume_ratio = volumes[-1] / average_volume if average_volume else 0

        long_signal = (
            price > middle
            and price < upper
            and rsi >= 50
            and rsi < 70
            and macd_now > macd_previous
            and volume_ratio >= 1.3
        )

        short_signal = (
            price < middle
            and price > lower
            and rsi <= 50
            and rsi > 30
            and macd_now < macd_previous
            and volume_ratio >= 1.3
        )

        if long_signal:
            return (inst_id, "LONG", price, rsi, volume_ratio)

        if short_signal:
            return (inst_id, "SHORT", price, rsi, volume_ratio)

    except Exception as error:
        print("Error:", inst_id, error)

    return None

def main():
    print("EYAL CRYPTO RADAR - STARTING")

    result = get_data("/api/v5/market/tickers?instType=SWAP")
    tickers = [
        item for item in result.get("data", [])
        if item.get("instId", "").endswith("-USDT-SWAP")
    ]

    tickers.sort(
        key=lambda x: float(x.get("volCcy24h") or 0),
        reverse=True
    )

    selected = tickers[:MAX_COINS]
    print("Coins selected:", len(selected))

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        results = executor.map(analyze, [x["instId"] for x in selected])

    signals = [x for x in results if x]

    print("SCAN FINISHED")
    print("Signals found:", len(signals))

    for coin, direction, price, rsi, volume in signals:
        print(
            f"{direction} | {coin} | Price: {price} | "
            f"RSI: {rsi:.1f} | Volume: {volume:.2f}x"
        )

if __name__ == "__main__":
    main()
