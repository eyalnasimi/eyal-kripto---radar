import unittest

from apex_vcp_rs import generate_vcp_rs_events, backtest_vcp_rs


def candle(ts, o=100.0, h=101.0, l=99.0, c=100.0, v=1000.0):
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}


def compression_fixture():
    def bar(i, close, spread, volume):
        return candle(i * 900_000, close, close + spread, close - spread, close, volume)
    asset = [bar(i, 100 + i * .16, .6, 100) for i in range(50)]
    asset += [bar(i, 108 + (i - 50) * .2, .5, 100) for i in range(50, 60)]
    asset += [bar(i, 110 + (i - 60) * .015, .06, 30) for i in range(60, 70)]
    asset += [bar(70, 110.5, .1, 1000), bar(71, 110.6, .1, 100)]
    btc = [bar(i, 100, .1, 100) for i in range(len(asset))]
    return asset, btc


class VcpRelativeStrengthTests(unittest.TestCase):
    def test_breakout_volume_does_not_pollute_prior_dryup(self):
        asset, btc = compression_fixture()
        events, _ = generate_vcp_rs_events(asset, btc)
        self.assertEqual(len(events), 1)
        timestamp, signal = events[0]
        self.assertEqual(timestamp, 71 * 900_000)
        self.assertAlmostEqual(signal["volume_dryup"], 0.3)
        self.assertGreater(signal["volume_ratio"], 10)

    def test_weak_breakout_still_rejected(self):
        asset, btc = compression_fixture()
        asset[70]["volume"] = 40
        events, _ = generate_vcp_rs_events(asset, btc)
        self.assertEqual(events, [])

    def test_no_future_price_leakage(self):
        asset, btc = compression_fixture()
        before = generate_vcp_rs_events(asset, btc)
        asset[71].update(open=500, high=550, low=450, close=500, volume=9000)
        btc[71].update(open=600, high=650, low=550, close=600, volume=7000)
        self.assertEqual(before, generate_vcp_rs_events(asset, btc))

    def test_missing_or_misaligned_candle_is_rejected(self):
        asset, btc = compression_fixture()
        for broken in (asset[:31] + asset[32:], [dict(x) for x in asset]):
            if len(broken) == len(asset):
                broken[0]["timestamp"] += 1
            with self.assertRaises(ValueError):
                generate_vcp_rs_events(broken, btc)

    def test_invalid_numeric_market_data_is_rejected(self):
        for field, value in (("close", float("nan")), ("volume", -1), ("volume", float("inf"))):
            asset, btc = compression_fixture()
            asset[20][field] = value
            with self.assertRaises(ValueError):
                generate_vcp_rs_events(asset, btc)

    def test_flat_asset_and_benchmark_produce_no_setups(self):
        asset = [candle(i * 900000) for i in range(100)]
        btc = [candle(i * 900000) for i in range(100)]
        events, watch = generate_vcp_rs_events(asset, btc)
        self.assertEqual(events, [])
        self.assertEqual(watch, [])

    def test_requires_valid_configuration(self):
        asset = [candle(i * 900000) for i in range(100)]
        btc = [candle(i * 900000) for i in range(100)]
        with self.assertRaises(ValueError):
            generate_vcp_rs_events(asset, btc, lookback=5)
        with self.assertRaises(ValueError):
            generate_vcp_rs_events(asset, btc, min_volume_ratio=0)

    def test_missing_benchmark_timestamps_are_not_filled_with_future_data(self):
        asset = [candle(i * 900000) for i in range(100)]
        btc = [candle(i * 900000) for i in range(99)]
        events, watch = generate_vcp_rs_events(asset, btc)
        self.assertEqual(events, [])
        self.assertEqual(watch, [])

    def test_backtest_output_is_research_only(self):
        asset = [candle(i * 900000) for i in range(100)]
        btc = [candle(i * 900000) for i in range(100)]
        result = backtest_vcp_rs(asset, btc)
        self.assertEqual(result["market"], "BINANCE_SPOT_VCP_RS_RESEARCH")
        self.assertEqual(result["summary"]["trade_count"], 0)


if __name__ == "__main__":
    unittest.main()

