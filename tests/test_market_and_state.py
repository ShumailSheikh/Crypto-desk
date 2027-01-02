"""Offline tests for market-data caching and fail-closed state restore."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import market_data, persist  # noqa: E402
from engine.roles.journal import stabilize_snapshot  # noqa: E402


class MarketDataCacheTest(unittest.TestCase):
    def setUp(self):
        market_data.reset_cycle_market_state()

    def test_http_cache_avoids_duplicate_geckoterminal_calls(self):
        payload = {"data": []}
        with mock.patch.object(market_data, "_throttle_source", return_value=True), mock.patch(
            "urllib.request.urlopen"
        ) as urlopen:
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps(payload).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            urlopen.return_value = resp
            url = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page=1"
            first = market_data._http_get_json(url)
            second = market_data._http_get_json(url)
        self.assertEqual(first, payload)
        self.assertEqual(second, payload)
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(market_data.market_stats()["gt_cache_hits"], 1)

    def test_prefetch_uses_one_multi_pool_request(self):
        item = {
            "attributes": {"address": "POOL1", "name": "AAA / SOL", "base_token_price_usd": "1.5"},
            "relationships": {
                "base_token": {"data": {"id": "solana_MINT1"}},
                "quote_token": {"data": {"id": "solana_SOL"}},
            },
        }
        with mock.patch.object(market_data, "_http_get_json", return_value={"data": [item]}) as getter:
            found = market_data.prefetch_gt_pools(["POOL1", "POOL1"])
            again = market_data.fetch_gt_pool("POOL1")
        self.assertEqual(found["POOL1"]["symbol"], "AAA")
        self.assertEqual(again["price_usd"], 1.5)
        self.assertEqual(getter.call_count, 1)
        self.assertIn("/pools/multi/POOL1", getter.call_args[0][0])

    def test_ohlcv_cache_reuses_larger_limit(self):
        now = int(__import__("time").time())
        candles = [{"ts": now - (35 - i) * 900, "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0} for i in range(36)]
        market_data._CACHE["gt-ohlcv:POOL1:minute:15"] = (36, candles)
        with mock.patch.object(market_data, "_http_get_json") as getter:
            got = market_data.fetch_gt_ohlcv("POOL1", aggregate=15, limit=32, timeframe="minute")
        self.assertEqual(len(got), 32)
        getter.assert_not_called()


class PersistSafetyTest(unittest.TestCase):
    def test_corrupt_db_is_not_replaced_by_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "desk.db"
            db_path.write_bytes(b"this is not sqlite")
            with self.assertRaises(persist.StateError):
                persist.validate_db(db_path)
            original = db_path.read_bytes()
            with mock.patch.object(persist, "DB_PATH", db_path), mock.patch.object(
                persist, "STATE_DIR", Path(tmp)
            ):
                with self.assertRaises(persist.StateError):
                    persist.require_valid_state(db_path)
            self.assertEqual(db_path.read_bytes(), original)

    def test_restore_seed_writes_account_row(self):
        seed = Path(__file__).resolve().parents[1] / "seed" / "desk-state.sql"
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "desk.db"
            persist.restore_from_sql(seed, db_path)
            persist.validate_db(db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                cash = conn.execute("SELECT cash_usd FROM account WHERE id = 1").fetchone()[0]
                opens = conn.execute("SELECT COUNT(*) FROM positions WHERE status = 'OPEN'").fetchone()[0]
            finally:
                conn.close()
            self.assertAlmostEqual(cash, 79.9784, places=3)
            self.assertEqual(opens, 2)

    def test_publish_auth_uses_token_without_putting_it_in_the_url(self):
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "secret-token-value"}, clear=False):
            env = persist._git_env_with_token({})
            self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
            self.assertIn("AUTHORIZATION: basic ", env["GIT_CONFIG_VALUE_0"])
            self.assertNotIn("secret-token-value", env["GIT_CONFIG_VALUE_0"])
            self.assertEqual(persist._redact_secrets("token secret-token-value leaked"), "token *** leaked")

    def test_checkout_auth_is_not_sent_twice(self):
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "secret-token-value"}, clear=False), mock.patch.object(
            persist, "_checkout_has_github_auth", return_value=True
        ):
            reused = persist._git_env_with_token({}, reuse_checkout_auth=True)
            fresh = persist._git_env_with_token({})
        self.assertNotEqual(reused.get("GIT_CONFIG_KEY_0"), "http.https://github.com/.extraheader")
        self.assertNotIn("AUTHORIZATION: basic ", reused.get("GIT_CONFIG_VALUE_0", ""))
        self.assertEqual(fresh["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")

    def test_snapshot_shape_rejects_nulls(self):
        snap = stabilize_snapshot(
            {
                "mode": "PAPER TRADING (SIMULATED USD ONLY)",
                "cycleId": "cyc-test",
                "cycleCount": 1,
                "updatedAtCt": "Dec 29, 8:45 PM CT",
                "account": {"equityUsd": 100.0},
                "focusedToken": {"symbol": "NONE", "candles": [], "recentTrades": []},
                "openPositions": [],
                "closedTrades": [],
                "roles": [],
                "equityCurve": [],
                "activityLog": [],
                "extraNull": None,
            }
        )
        self.assertEqual(snap["extraNull"], "")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dashboard_snapshot.json"
            path.write_text(json.dumps(snap), encoding="utf-8")
            persist.validate_snapshot(path)


if __name__ == "__main__":
    unittest.main()
