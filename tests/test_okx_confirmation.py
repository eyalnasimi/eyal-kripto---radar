import unittest
import urllib.error
from email.message import Message
from unittest.mock import Mock, patch

import okx_scanner
from okx_scanner import classify_binance_trend



class ExchangeRetryTests(unittest.TestCase):
    def test_request_json_retries_rate_limit_then_succeeds(self):
        headers = Message()
        headers["Retry-After"] = "0"
        rate_limit = urllib.error.HTTPError(
            "https://example.test", 429, "Too Many Requests", headers, None
        )
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true}'

        with patch.object(okx_scanner.urllib.request, "urlopen",
                          side_effect=[rate_limit, response]) as urlopen, \
             patch.object(okx_scanner.time, "sleep") as sleep:
            result = okx_scanner.request_json("https://example.test")

        self.assertEqual(result, {"ok": True})
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_request_json_does_not_retry_client_errors(self):
        error = urllib.error.HTTPError(
            "https://example.test", 400, "Bad Request", Message(), None
        )
        with patch.object(okx_scanner.urllib.request, "urlopen",
                          side_effect=error) as urlopen, \
             patch.object(okx_scanner.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                okx_scanner.request_json("https://example.test")
        urlopen.assert_called_once()
        sleep.assert_not_called()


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


class OKXSignalIntegrationTests(unittest.TestCase):
    @staticmethod
    def make_candles():
        candles = []
        for i in range(100):
            close = 100.19 if i == 99 else (99.9 if i % 2 == 0 else 100.1)
            candles.append([
                str(i), str(close + 0.15), str(close + 0.2),
                str(close - 0.2), str(close), "2" if i == 99 else "1",
                "0", "0", "1"
            ])
        return candles

    def run_analysis_with_binance_status(self, status):
        candles = self.make_candles()

        def mocked_ema(values, period):
            if period == 12:
                return 100 + float(values[-1]) * 0.01
            return 100.0

        with patch.object(okx_scanner, "okx_candles", return_value=candles), \
             patch.object(okx_scanner, "trend_direction", return_value="LONG"), \
             patch.object(okx_scanner, "rsi", return_value=60.0), \
             patch.object(okx_scanner, "ema", side_effect=mocked_ema), \
             patch.object(okx_scanner, "binance_confirmation", return_value=status):
            return okx_scanner.analyze("TEST-USDT-SWAP")

    def test_okx_signal_is_retained_when_binance_conflicts(self):
        signal = self.run_analysis_with_binance_status("CONFLICTS")
        self.assertIsNotNone(signal)
        self.assertEqual(signal["direction"], "LONG")
        self.assertEqual(signal["binance_status"], "CONFLICTS")

    def test_okx_signal_is_retained_when_binance_unavailable(self):
        signal = self.run_analysis_with_binance_status("UNAVAILABLE")
        self.assertIsNotNone(signal)
        self.assertEqual(signal["direction"], "LONG")
        self.assertEqual(signal["binance_status"], "UNAVAILABLE")

    def test_signal_is_rejected_when_okx_timeframes_disagree(self):
        candles = self.make_candles()
        with patch.object(okx_scanner, "okx_candles", side_effect=[candles, candles]), \
             patch.object(okx_scanner, "trend_direction", side_effect=["SHORT", "LONG"]), \
             patch.object(okx_scanner, "binance_confirmation") as binance_mock:
            signal = okx_scanner.analyze("TEST-USDT-SWAP")
        self.assertIsNone(signal)
        binance_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
