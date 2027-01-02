"""Candle cache and reserved OHLCV budget."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import market_data  # noqa: E402
from engine.roles.signal import _load_candles  # noqa: E402


class OhlcvBudgetTest(unittest.TestCase):
    def setUp(self):
        market_data.reset_cycle_market_state()
        market_data._CACHE.clear()
        market_data._CACHE_AT.clear()
        market_data._GT_CALL_TIMES.clear()
        self._gt_max = market_data.GT_MAX_CALLS_PER_MIN
        self._reserve = market_data.GT_OHLCV_RESERVE

    def tearDown(self):
        market_data.GT_MAX_CALLS_PER_MIN = self._gt_max
        market_data.GT_OHLCV_RESERVE = self._reserve
        market_data.set_request_priority(False)

    def test_empty_candles_are_not_cached(self):
        payload = {"data": {"attributes": {"ohlcv_list": []}}}
        with mock.patch.object(market_data, "_throttle_source", return_value=True), mock.patch(
            "urllib.request.urlopen"
        ) as urlopen:
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps(payload).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            urlopen.return_value = resp
            first = market_data.fetch_gt_ohlcv("POOL1", aggregate=15, limit=36)
            second = market_data.fetch_gt_ohlcv("POOL1", aggregate=15, limit=36)
        self.assertEqual(first, [])
        self.assertEqual(second, [])
        self.assertEqual(urlopen.call_count, 2)

    def test_scan_calls_stop_before_the_ohlcv_reserve(self):
        market_data.set_request_priority(False)
        market_data.GT_MAX_CALLS_PER_MIN = 12
        market_data.GT_OHLCV_RESERVE = 10
        url = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page=1"
        self.assertTrue(market_data._throttle_source(url))
        self.assertTrue(market_data._throttle_source(url))
        with mock.patch.object(market_data, "_remaining_budget", return_value=5.0):
            self.assertFalse(market_data._throttle_source(url))
        market_data.set_request_priority(True)
        self.assertTrue(market_data._throttle_source(url))

    def test_cycle_reset_keeps_candle_cache(self):
        now = int(__import__("time").time())
        bars = [{"ts": now, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1} for _ in range(8)]
        market_data._cache_put("gt-ohlcv:POOL1:minute:15", (36, bars))
        market_data.reset_cycle_market_state()
        cached = market_data._cache_get("gt-ohlcv:POOL1:minute:15")
        self.assertIsInstance(cached, tuple)
        self.assertEqual(len(cached[1]), 8)

    def test_older_pool_does_not_relabel_a_failed_15m_fetch_as_5m(self):
        with mock.patch("engine.roles.signal.fetch_gt_ohlcv", return_value=None) as fetch:
            candles, aggregate, status = _load_candles({"pool_address": "POOL", "age_hours": 30, "early": False})
        self.assertEqual(status, "unavailable")
        self.assertEqual(aggregate, 15)
        self.assertEqual(candles, [])
        fetch.assert_called_once_with("POOL", aggregate=15, limit=36, timeframe="minute")

    def test_young_pool_uses_five_minute_candles(self):
        bars = [{"ts": i, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1} for i in range(8)]
        with mock.patch("engine.roles.signal.fetch_gt_ohlcv", return_value=bars) as fetch:
            candles, aggregate, status = _load_candles({"pool_address": "POOL", "age_hours": 0.8, "early": True})
        self.assertEqual(status, "ok")
        self.assertEqual(aggregate, 5)
        self.assertEqual(len(candles), 8)
        fetch.assert_called_with("POOL", aggregate=5, limit=36, timeframe="minute")


if __name__ == "__main__":
    unittest.main()
