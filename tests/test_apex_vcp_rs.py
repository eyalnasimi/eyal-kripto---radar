import unittest

from apex_vcp_rs import generate_vcp_rs_events, backtest_vcp_rs


def candle(ts, o=100.0, h=101.0, l=99.0, c=100.0, v=1000.0):
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}


class VcpRelativeStrengthTests(unittest.TestCase):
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
