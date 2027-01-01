import unittest

from apex_live_signals import spot_signal, okx_signal, _ema, _rsi_simple, _atr_simple


def bars(n=80, start=100.0, step=0.1, volume=1000.0):
    rows = []
    for i in range(n):
        close = start + step * i
        rows.append({
            "timestamp": i, "open": close - 0.02, "high": close + 0.1,
            "low": close - 0.1, "close": close, "volume": volume,
        })
    return rows


class LiveSignalReplicaTests(unittest.TestCase):
    def test_ema_matches_seeded_sma_then_recursive_updates(self):
        self.assertAlmostEqual(_ema([1, 2, 3, 4], 3), 3.0)

    def test_rsi_flat_or_rising_is_defined(self):
        self.assertEqual(_rsi_simple([float(i) for i in range(20)]), 100.0)

    def test_atr_uses_previous_close_and_requires_warmup(self):
        data = bars(16, step=0)
        self.assertAlmostEqual(_atr_simple(data, 14), 0.2)
        self.assertIsNone(_atr_simple(data[:14], 14))

    def test_spot_requires_both_timeframes(self):
        self.assertIsNone(spot_signal(bars(54), bars(80)))

    def test_okx_requires_both_timeframes(self):
        self.assertIsNone(okx_signal(bars(80), bars(54)))

    def test_okx_does_not_accept_missing_or_neutral_trend(self):
        flat = bars(80, step=0)
        self.assertIsNone(okx_signal(flat, flat))

    def test_spot_is_long_only_by_contract(self):
        # Public interface deliberately exposes no direction argument.
        self.assertIsNone(spot_signal(bars(80, step=0), bars(80, step=0)))


if __name__ == "__main__":
    unittest.main()
