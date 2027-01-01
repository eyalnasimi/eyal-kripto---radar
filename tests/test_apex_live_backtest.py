import unittest

from apex_live_backtest import _simulate, _summary, backtest_spot, backtest_okx


def candle(ts, o=100, h=101, l=99, c=100, v=1000):
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}


class ExecutionBacktestTests(unittest.TestCase):
    def test_next_bar_open_entry_and_target_exit(self):
        bars = [candle(0), candle(300000, o=100, h=106, l=99, c=104)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105,
                  "stage": "EARLY", "signal_timestamp": 299999}
        trades = _simulate(bars, [(300000, signal)], 300000, 0, 0, "target1")
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["entry"], 100)
        self.assertEqual(trades[0]["exit"], 105)
        self.assertEqual(trades[0]["exit_reason"], "TARGET")

    def test_stop_wins_when_stop_and_target_hit_same_bar(self):
        bars = [candle(0), candle(300000, o=100, h=106, l=94, c=102)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105}
        trades = _simulate(bars, [(300000, signal)], 300000, 0, 0, "target1")
        self.assertEqual(trades[0]["exit_reason"], "STOP")

    def test_short_direction_and_costs_are_applied(self):
        bars = [candle(0), candle(300000, o=100, h=101, l=94, c=96)]
        signal = {"direction": "SHORT", "stop": 105, "target1": 95}
        trades = _simulate(bars, [(300000, signal)], 300000, 5, 5, "target1")
        self.assertEqual(trades[0]["exit_reason"], "TARGET")
        self.assertLess(trades[0]["net_return_pct"], 5.0)


    def test_negative_costs_are_rejected(self):
        bars = [candle(0), candle(300000)]
        with self.assertRaises(ValueError):
            _simulate(bars, [], 300000, -1, 0, "target1")
        with self.assertRaises(ValueError):
            _simulate(bars, [], 300000, 0, -1, "target1")

    def test_duplicate_signal_execution_timestamp_is_rejected(self):
        bars = [candle(0), candle(300000)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105}
        with self.assertRaises(ValueError):
            _simulate(bars, [(300000, signal), (300000, signal)],
                      300000, 0, 0, "target1")

    def test_empty_metrics_are_safe(self):
        self.assertEqual(_summary([])["trade_count"], 0)

    def test_bad_target_is_rejected(self):
        with self.assertRaises(ValueError):
            backtest_spot([], [], target_key="target3")


if __name__ == "__main__":
    unittest.main()
