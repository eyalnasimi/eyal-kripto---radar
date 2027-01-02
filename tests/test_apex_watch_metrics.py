import unittest

from apex_watch_metrics import BAR, dedupe_watch_episodes, label_watch, metrics


def bar(i, close=100, volume=100):
    return {"timestamp": i*BAR, "open": close, "high": close+.5,
            "low": close-.5, "close": close, "volume": volume}


def fixture():
    rows = [bar(i) for i in range(50)]
    w = {"timestamp": 25*BAR, "close": 100.0, "resistance": 100.5}
    return rows, w


class WatchMetricsTests(unittest.TestCase):
    def test_breakout_and_followthrough(self):
        rows, w = fixture()
        rows[26] = bar(26, 100.75, 200)
        rows[27] = bar(27, 101.6, 100)
        self.assertEqual(label_watch(rows, 25, w),
                         {"outcome": "FOLLOWTHROUGH", "breakout_bars": 1})

    def test_invalidation_before_breakout_is_a_failure(self):
        rows, w = fixture()
        rows[26] = bar(26, 98.5)
        rows[27] = bar(27, 105, 500)
        self.assertEqual(label_watch(rows, 25, w)["outcome"], "INVALIDATED")

    def test_weak_volume_does_not_confirm_breakout(self):
        rows, w = fixture()
        rows[26] = bar(26, 105, 100)
        self.assertEqual(label_watch(rows, 25, w)["outcome"], "EXPIRED")

    def test_breakout_without_sufficient_followthrough(self):
        rows, w = fixture()
        rows[26] = bar(26, 100.75, 200)
        self.assertEqual(label_watch(rows, 25, w)["outcome"], "BREAKOUT_NO_FOLLOWTHROUGH")

    def test_horizon_not_truncated(self):
        rows, w = fixture()
        with self.assertRaises(ValueError):
            label_watch(rows[:35], 25, w)

    def test_dedupe_uses_fixed_cooldown_with_complete_label_only(self):
        watches = [{"timestamp": i*BAR} for i in (0,1,15,16,20,32,33)]
        selected, incomplete = dedupe_watch_episodes(watches, 0, 35*BAR)
        self.assertEqual([w["timestamp"] for w in selected], [0,16*BAR])
        self.assertEqual(incomplete, 3)

    def test_metrics_distinguish_confirmation_and_followthrough(self):
        results = [{"outcome":"FOLLOWTHROUGH","breakout_bars":2},
                   {"outcome":"BREAKOUT_NO_FOLLOWTHROUGH","breakout_bars":4},
                   {"outcome":"INVALIDATED","breakout_bars":None}]
        m = metrics(results)
        self.assertAlmostEqual(m["breakout_precision_pct"], 200/3)
        self.assertAlmostEqual(m["followthrough_precision_pct"], 100/3)
        self.assertEqual(m["median_minutes_to_breakout"], 45)


if __name__ == "__main__":
    unittest.main()
