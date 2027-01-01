import unittest

from apex_backtest import atr, backtest, _max_drawdown


def flat_candles(n=40):
    return [
        {"open": 100.0, "high": 101.0, "low": 99.0,
         "close": 100.0, "volume": 100.0}
        for _ in range(n)
    ]


class BacktestTests(unittest.TestCase):
    def test_atr_uses_previous_close(self):
        data = flat_candles(16)
        self.assertAlmostEqual(atr(data, 14), 2.0)

    def test_no_future_signal_without_next_bar(self):
        self.assertEqual(backtest(flat_candles(25))["summary"]["trade_count"], 0)

    def test_empty_summary_is_defined(self):
        summary = backtest(flat_candles(40))["summary"]
        self.assertEqual(summary["trade_count"], 0)
        self.assertEqual(summary["win_rate_pct"], 0.0)

    def test_drawdown(self):
        self.assertAlmostEqual(_max_drawdown([0.10, -0.10]), 10.0)

    def test_invalid_direction(self):
        with self.assertRaises(ValueError):
            backtest(flat_candles(40), "SIDEWAYS")

    def test_rejects_negative_costs(self):
        with self.assertRaises(ValueError):
            backtest(flat_candles(40), fee_bps=-1)


if __name__ == "__main__":
    unittest.main()
