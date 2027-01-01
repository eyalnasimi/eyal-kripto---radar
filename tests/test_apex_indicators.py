import unittest

from apex_indicators import atr_wilder, ema, rsi_wilder, true_ranges


class IndicatorTests(unittest.TestCase):
    def test_ema_sma_seed(self):
        self.assertAlmostEqual(ema([1, 2, 3, 4, 5], 3), 4.0)

    def test_ema_requires_enough_values(self):
        self.assertIsNone(ema([1, 2], 3))

    def test_rsi_all_gains(self):
        self.assertEqual(rsi_wilder([1, 2, 3, 4, 5], 3), 100.0)

    def test_rsi_all_losses(self):
        self.assertEqual(rsi_wilder([5, 4, 3, 2, 1], 3), 0.0)

    def test_rsi_flat_series(self):
        self.assertEqual(rsi_wilder([7, 7, 7, 7, 7], 3), 50.0)

    def test_rsi_wilder_smoothing(self):
        # Changes: +1, -1, +1, -1. Initial averages are 2/3 and 1/3.
        # One Wilder update gives avg gain=4/9, avg loss=5/9.
        expected = 100.0 - 100.0 / (1.0 + (4.0 / 5.0))
        self.assertAlmostEqual(rsi_wilder([10, 11, 10, 11, 10], 3), expected)

    def test_true_range_includes_gap(self):
        candles = [
            [0, "0", "10", "8", "9"],
            [1, "0", "12", "11", "11.5"],
        ]
        self.assertEqual(true_ranges(candles), [3.0])

    def test_atr_wilder(self):
        candles = [
            [0, "0", "10", "8", "9"],
            [1, "0", "12", "11", "11.5"],  # TR 3
            [2, "0", "13", "10", "12"],    # TR 3
            [3, "0", "14", "11", "13"],    # TR 3
            [4, "0", "15", "12", "14"],    # TR 3
        ]
        self.assertAlmostEqual(atr_wilder(candles, 3), 3.0)

    def test_atr_requires_period_plus_one_candles(self):
        self.assertIsNone(atr_wilder([[0, 0, 2, 1, 1]], 1))


if __name__ == "__main__":
    unittest.main()
