import unittest

from okx_scanner import classify_binance_trend


class BinanceContextTests(unittest.TestCase):
    def test_confirms_only_when_both_timeframes_agree(self):
        self.assertEqual(classify_binance_trend("LONG", "LONG", "LONG"), "CONFIRMS")
        self.assertEqual(classify_binance_trend("SHORT", "SHORT", "SHORT"), "CONFIRMS")

    def test_conflict_when_trend_opposes_or_timeframes_disagree(self):
        self.assertEqual(classify_binance_trend("SHORT", "SHORT", "LONG"), "CONFLICTS")
        self.assertEqual(classify_binance_trend("LONG", "SHORT", "LONG"), "CONFLICTS")

    def test_neutral_is_not_misreported_as_conflict(self):
        self.assertEqual(classify_binance_trend("NEUTRAL", "LONG", "LONG"), "NEUTRAL")

    def test_missing_data_is_unavailable(self):
        self.assertEqual(classify_binance_trend(None, "LONG", "LONG"), "UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
