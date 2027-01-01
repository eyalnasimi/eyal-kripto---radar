import unittest

from apex_retest import generate_retest_events, backtest_retest


def candle(ts, o=100.0, h=101.0, l=99.0, c=100.0, v=1000.0):
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}


class RetestEngineTests(unittest.TestCase):
    def test_requires_valid_configuration(self):
        bars5 = [candle(i * 300000) for i in range(70)]
        bars15 = [candle(i * 900000) for i in range(70)]
        with self.assertRaises(ValueError):
            generate_retest_events(bars5, bars15, lookback=4)
        with self.assertRaises(ValueError):
            generate_retest_events(bars5, bars15, max_wait_bars=0)
        with self.assertRaises(ValueError):
            generate_retest_events(bars5, bars15, min_breakout_volume=0)

    def test_flat_market_does_not_create_breakout_or_retest(self):
        bars5 = [candle(i * 300000) for i in range(100)]
        bars15 = [candle(i * 900000) for i in range(100)]
        self.assertEqual(generate_retest_events(bars5, bars15), [])

    def test_backtest_returns_research_only_result_shape(self):
        bars5 = [candle(i * 300000) for i in range(100)]
        bars15 = [candle(i * 900000) for i in range(100)]
        result = backtest_retest(bars5, bars15)
        self.assertEqual(result["market"], "BINANCE_SPOT_RETEST")
        self.assertEqual(result["target_used"], "target2")
        self.assertEqual(result["summary"]["trade_count"], 0)

    def test_invalid_target_is_rejected(self):
        bars5 = [candle(i * 300000) for i in range(100)]
        bars15 = [candle(i * 900000) for i in range(100)]
        with self.assertRaises(ValueError):
            backtest_retest(bars5, bars15, target_key="target3")


if __name__ == "__main__":
    unittest.main()
