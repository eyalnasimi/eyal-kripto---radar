import unittest

from apex_breakout import detect_breakout


def candles(count=20, high=101.0, low=99.0, close=100.0, volume=100.0):
    return [
        {"high": high, "low": low, "close": close, "volume": volume}
        for _ in range(count)
    ]


class BreakoutTests(unittest.TestCase):
    def test_long_early_setup(self):
        data = candles() + [
            {"high": 101.0, "low": 100.0, "close": 100.7, "volume": 120.0}
        ]
        result = detect_breakout(data, "LONG")
        self.assertEqual(result["stage"], "EARLY")
        self.assertEqual(result["level"], 101.0)

    def test_long_confirmed_breakout(self):
        data = candles() + [
            {"high": 102.0, "low": 101.0, "close": 101.5, "volume": 160.0}
        ]
        result = detect_breakout(data, "LONG")
        self.assertEqual(result["stage"], "CONFIRMED")

    def test_long_no_signal_without_volume(self):
        data = candles() + [
            {"high": 102.0, "low": 101.0, "close": 101.5, "volume": 100.0}
        ]
        self.assertIsNone(detect_breakout(data, "LONG"))

    def test_long_rejects_chasing_extended_breakout(self):
        data = candles() + [
            {"high": 104.0, "low": 103.0, "close": 103.5, "volume": 200.0}
        ]
        self.assertIsNone(detect_breakout(data, "LONG"))

    def test_short_early_setup(self):
        data = candles() + [
            {"high": 100.0, "low": 99.0, "close": 99.3, "volume": 120.0}
        ]
        result = detect_breakout(data, "SHORT")
        self.assertEqual(result["stage"], "EARLY")
        self.assertEqual(result["level"], 99.0)

    def test_short_confirmed_breakdown(self):
        data = candles() + [
            {"high": 98.0, "low": 97.0, "close": 98.5, "volume": 160.0}
        ]
        result = detect_breakout(data, "SHORT")
        self.assertEqual(result["stage"], "CONFIRMED")

    def test_requires_history(self):
        self.assertIsNone(detect_breakout(candles(10), "LONG"))

    def test_rejects_invalid_direction(self):
        with self.assertRaises(ValueError):
            detect_breakout(candles() + candles(1), "SIDEWAYS")


if __name__ == "__main__":
    unittest.main()
