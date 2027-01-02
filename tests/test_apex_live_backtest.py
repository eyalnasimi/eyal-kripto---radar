import unittest

from apex_live_backtest import (_simulate, _summary, _apply_signal_cooldown,
                                backtest_spot, backtest_okx)


def candle(ts, o=100, h=101, l=99, c=100, v=1000):
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}


class ExecutionBacktestTests(unittest.TestCase):
    def test_entry_past_fixed_target_is_not_filled(self):
        for direction, opening, stop, target in (("LONG", 110, 95, 105), ("SHORT", 90, 105, 95)):
            bars = [candle(0), candle(300000, o=opening, h=opening+1, l=opening-1, c=opening)]
            signal = {"direction": direction, "stop": stop, "target1": target}
            diagnostics = {}
            trades = _simulate(bars, [(300000, signal)], 300000, 0, 0, "target1", diagnostics=diagnostics)
            self.assertEqual(trades, [])
            self.assertEqual(diagnostics["invalid_entry"], 1)

    def test_price_opened_past_stop_is_not_rescued_by_slippage(self):
        bars = [candle(0), candle(300000, o=95, h=105, l=94, c=101)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105}
        self.assertEqual(_simulate(bars, [(300000, signal)], 300000, 0, 10, "target1"), [])

    def test_invalid_cost_and_direction_raise(self):
        bars = [candle(0), candle(300000)]
        for fee, slip in ((float("nan"), 0), (0, float("inf")), (0, 10000)):
            with self.assertRaises(ValueError):
                _simulate(bars, [], 300000, fee, slip, "target1")
        with self.assertRaises(ValueError):
            _simulate(bars, [(300000, {"direction": "INVALID", "stop": 95, "target1": 105})], 300000, 0, 0, "target1")

    def test_diagnostics_track_signals_without_fill(self):
        bars = [candle(0), candle(300000), candle(600000)]
        signal = {"direction": "LONG", "stop": 90, "target1": 110}
        diagnostics = {}
        trades = _simulate(bars, [(300000, signal), (600000, signal), (900000, signal)], 300000, 0, 0, "target1", diagnostics=diagnostics)
        self.assertEqual(len(trades), 1)
        self.assertEqual(diagnostics, {"invalid_entry": 0, "occupied": 1, "no_execution_bar": 1})

    def test_next_bar_open_entry_and_target_exit(self):
        bars = [candle(0), candle(300000, o=100, h=111, l=99, c=108)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105,
                  "stage": "EARLY", "signal_timestamp": 299999}
        trades = _simulate(bars, [(300000, signal)], 300000, 0, 0, "target1",
                           target_anchor="fill")
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["entry"], 100)
        self.assertEqual(trades[0]["target"], 110)
        self.assertEqual(trades[0]["exit"], 110)
        self.assertEqual(trades[0]["exit_reason"], "TARGET")

    def test_target_is_reanchored_to_actual_fill_after_slippage(self):
        bars = [candle(0), candle(300000, o=101, h=120, l=100, c=115)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105, "target2": 110}
        trades = _simulate(bars, [(300000, signal)], 300000, 0, 10, "target2",
                           target_anchor="fill")
        self.assertAlmostEqual(trades[0]["entry"], 101.101)
        expected_risk = trades[0]["entry"] - 95
        self.assertAlmostEqual(trades[0]["target"], trades[0]["entry"] + 3 * expected_risk)
        self.assertEqual(trades[0]["exit_reason"], "TARGET")

    def test_fixed_signal_target_is_preserved(self):
        bars = [candle(0), candle(300000, o=101, h=106, l=100, c=104)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105}
        trades = _simulate(bars, [(300000, signal)], 300000, 0, 0, "target1",
                           target_anchor="signal")
        self.assertEqual(trades[0]["entry"], 101)
        self.assertEqual(trades[0]["target"], 105)
        self.assertEqual(trades[0]["exit_reason"], "TARGET")

    def test_invalid_target_anchor_is_rejected(self):
        bars = [candle(0), candle(300000)]
        with self.assertRaises(ValueError):
            _simulate(bars, [], 300000, 0, 0, "target1", target_anchor="unknown")

    def test_stop_wins_when_stop_and_target_hit_same_bar(self):
        bars = [candle(0), candle(300000, o=100, h=106, l=94, c=102)]
        signal = {"direction": "LONG", "stop": 95, "target1": 105}
        trades = _simulate(bars, [(300000, signal)], 300000, 0, 0, "target1")
        self.assertEqual(trades[0]["exit_reason"], "STOP")

    def test_short_direction_and_costs_are_applied(self):
        bars = [candle(0), candle(300000, o=100, h=101, l=89, c=92)]
        signal = {"direction": "SHORT", "stop": 105, "target1": 95}
        trades = _simulate(bars, [(300000, signal)], 300000, 5, 5, "target1",
                           target_anchor="fill")
        self.assertAlmostEqual(trades[0]["target"], 89.85)
        self.assertEqual(trades[0]["exit_reason"], "TARGET")
        self.assertLess(trades[0]["net_return_pct"], 10.0)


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


    def test_spot_cooldown_is_per_direction_and_stage(self):
        early = {"direction": "LONG", "stage": "EARLY"}
        confirmed = {"direction": "LONG", "stage": "CONFIRMED"}
        short = {"direction": "SHORT", "stage": "EARLY"}
        events = [(0, early), (30 * 60_000, early), (30 * 60_000, confirmed),
                  (30 * 60_000, short), (61 * 60_000, early)]
        accepted, skipped = _apply_signal_cooldown(events, key_mode="spot")
        self.assertEqual([ts for ts, _ in accepted], [0, 30 * 60_000, 30 * 60_000, 61 * 60_000])
        self.assertEqual(skipped, 1)

    def test_okx_cooldown_is_per_direction(self):
        long1 = {"direction": "LONG", "stage": "EARLY"}
        long2 = {"direction": "LONG", "stage": "CONFIRMED"}
        short = {"direction": "SHORT", "stage": "EARLY"}
        accepted, skipped = _apply_signal_cooldown(
            [(0, long1), (30 * 60_000, long2), (30 * 60_000, short)],
            key_mode="okx")
        self.assertEqual(len(accepted), 2)
        self.assertEqual(skipped, 1)

    def test_cooldown_invalid_arguments_are_rejected(self):
        with self.assertRaises(ValueError):
            _apply_signal_cooldown([], cooldown_ms=-1)
        with self.assertRaises(ValueError):
            _apply_signal_cooldown([], key_mode="unknown")

    def test_summary_has_stage_and_direction_breakdowns(self):
        trades = [
            {"net_r": 1.0, "net_return_pct": 1.0, "stage": "EARLY", "direction": "LONG",
             "score": 85, "volume_ratio": 1.6},
            {"net_r": -1.0, "net_return_pct": -1.0, "stage": "CONFIRMED", "direction": "SHORT",
             "score": 70, "volume_ratio": 1.3},
        ]
        result = _summary(trades)
        self.assertEqual(result["by_stage"]["EARLY"]["trade_count"], 1)
        self.assertEqual(result["by_direction"]["SHORT"]["trade_count"], 1)
        self.assertEqual(result["by_score"]["80-89"]["trade_count"], 1)
        self.assertEqual(result["by_volume_ratio"]["1.5-1.99"]["trade_count"], 1)


if __name__ == "__main__":
    unittest.main()

