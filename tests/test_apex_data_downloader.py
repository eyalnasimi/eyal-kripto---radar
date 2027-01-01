import unittest
from unittest.mock import patch
import json

from apex_data_downloader import _dedupe_sort, _utc_ms_days, download_binance, download_okx


class FakeResponse:
    def __init__(self, value):
        self.value = value
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self):
        return json.dumps(self.value).encode()


class DownloaderTests(unittest.TestCase):
    def test_days_range_is_deterministic(self):
        self.assertEqual(_utc_ms_days(2, now_ms=10_000), (-172790000, 10_000))
        with self.assertRaises(ValueError):
            _utc_ms_days(0, now_ms=10_000)

    def test_dedupe_and_sort(self):
        rows = [{"timestamp": 2}, {"timestamp": 1}, {"timestamp": 2, "close": 3}]
        result = _dedupe_sort(rows)
        self.assertEqual([x["timestamp"] for x in result], [1, 2])
        self.assertEqual(result[-1]["close"], 3)

    def test_binance_keeps_only_closed_in_range_rows(self):
        # now=100000, days=1 gives start=-86300000; close times below now are closed.
        payload = [
            [90000, "10", "12", "9", "11", "100", 99999, "1000"],
            [100000, "11", "13", "10", "12", "110", 109999, "1100"],
        ]
        def opener(request, timeout=25):
            return FakeResponse(payload)
        with patch("apex_data_downloader.time.sleep"):
            rows = download_binance("BTCUSDT", "1m", 1, opener=opener, now_ms=100000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["timestamp"], 90000)

    def test_okx_ignores_unconfirmed_candles(self):
        payload = {"code": "0", "data": [
            ["90000", "10", "12", "9", "11", "100", "100", "100", "1"],
            ["95000", "11", "13", "10", "12", "110", "110", "110", "0"],
        ]}
        def opener(request, timeout=25):
            return FakeResponse(payload)
        with patch("apex_data_downloader.time.sleep"):
            rows = download_okx("BTC-USDT-SWAP", "5m", 1, opener=opener, now_ms=100000)
        self.assertEqual([r["timestamp"] for r in rows], [90000])


if __name__ == "__main__":
    unittest.main()
