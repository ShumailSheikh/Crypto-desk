"""Offline tests for the EXIT role candle logic (no network). Run: python3 -m unittest discover -s tests"""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import config, db  # noqa: E402
from engine.roles import exit as exit_role  # noqa: E402

T0 = datetime(2026, 12, 29, 6, 7, 30, tzinfo=timezone.utc)  # entry mid-candle


def iso(dt):
    return dt.isoformat()


class ExitOfflineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(config, "STATE_DIR", d),
            mock.patch.object(config, "DB_PATH", d / "desk.db"),
            mock.patch.object(db, "STATE_DIR", d),
            mock.patch.object(db, "DB_PATH", d / "desk.db"),
        ]
        for p in self.patches:
            p.start()
        db.init_db()
        self.conn = db.get_conn()

    def tearDown(self):
        self.conn.close()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def open_pos(self, opened=T0, entry=1.0):
        self.conn.execute(
            """INSERT INTO positions (status, token_mint, pool_address, symbol, pool_name, opened_at, last_checked_at,
               entry_market_price, entry_fill_price, quantity, cost_usd, entry_fee_usd, entry_slippage_bps,
               current_price, peak_price, stop_loss_price, take_profit_price, trailing_active, epoch)
               VALUES ('OPEN','MINT','POOL','TEST','TEST / SOL',?,?,?,?,10,10,0.05,25,?,?,?,?,0,2)""",
            (iso(opened), iso(opened), entry, entry, entry, entry, entry * 0.88, entry * 1.25),
        )
        self.conn.commit()

    def pos(self):
        return dict(self.conn.execute("SELECT * FROM positions WHERE id=1").fetchone())

    def run_at(self, now, pool_price, candles, agg_seen=None):
        def fake_ohlcv(pool, aggregate=15, limit=40, timeframe="minute"):
            if agg_seen is not None:
                agg_seen.append((timeframe, aggregate, limit))
            return candles

        pool = None if pool_price is None else {"price_usd": pool_price, "liquidity_usd": 100_000.0}
        with mock.patch.object(exit_role, "prefetch_gt_pools", return_value={}), \
             mock.patch.object(exit_role, "fetch_gt_pool", return_value=pool), \
             mock.patch.object(exit_role, "fetch_gt_ohlcv", side_effect=fake_ohlcv), \
             mock.patch.object(exit_role, "datetime", wraps=datetime) as dt:
            dt.now.return_value = now
            return exit_role.run_exit_checks(self.conn, "test")

    def test_pre_entry_candle_high_does_not_trigger_take_profit(self):
        # MEOWZILLA-style: the 15m candle that began before entry had a high above +25%.
        self.open_pos()
        pre = int(datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc).timestamp())
        candles = [{"ts": pre, "o": 1.0, "h": 1.40, "l": 0.95, "c": 1.02, "v": 1}]
        now = T0 + timedelta(minutes=2)
        self.run_at(now, 1.02, candles)
        p = self.pos()
        self.assertEqual(p["status"], "OPEN")
        self.assertEqual(p["last_checked_at"], iso(T0))  # nothing closed consumed yet

    def test_post_entry_closed_candle_triggers_and_records_candle_end(self):
        self.open_pos()
        c1 = int(datetime(2026, 12, 29, 6, 8, tzinfo=timezone.utc).timestamp())
        candles = [
            {"ts": c1 - 60, "o": 1.0, "h": 1.5, "l": 1.0, "c": 1.0, "v": 1},  # starts 06:07 < entry 06:07:30
            {"ts": c1, "o": 1.0, "h": 1.30, "l": 0.99, "c": 1.2, "v": 1},
            {"ts": c1 + 60, "o": 1.2, "h": 1.2, "l": 1.2, "c": 1.2, "v": 1},  # still forming at 06:09:30
        ]
        seen = []
        self.run_at(datetime(2026, 12, 29, 6, 9, 30, tzinfo=timezone.utc), 1.2, candles, seen)
        p = self.pos()
        self.assertEqual(p["status"], "CLOSED")
        self.assertEqual(p["exit_reason"], "TAKE_PROFIT")
        self.assertEqual(p["closed_at"], iso(datetime(2026, 12, 29, 6, 9, tzinfo=timezone.utc)))
        self.assertEqual(seen[0][:2], ("minute", 1))

    def test_checkpoint_advances_to_end_of_last_consumed_candle_only(self):
        self.open_pos()
        start = int(datetime(2026, 12, 29, 6, 8, tzinfo=timezone.utc).timestamp())
        candles = [{"ts": start + 60 * i, "o": 1.0, "h": 1.05, "l": 0.97, "c": 1.01, "v": 1} for i in range(5)]
        self.run_at(datetime(2026, 12, 29, 6, 11, 20, tzinfo=timezone.utc), 1.01, candles)
        p = self.pos()
        self.assertEqual(p["status"], "OPEN")
        # candles 06:08, 06:09, 06:10 consumed (06:11 still forming) -> checkpoint 06:11
        self.assertEqual(exit_role._iso_to_ts(p["last_checked_at"]),
                         datetime(2026, 12, 29, 6, 11, tzinfo=timezone.utc).timestamp())
        # Next check: the 06:08-06:10 candles are not re-read; a spike in them is ignored.
        old_spike = [{"ts": start, "o": 1.0, "h": 1.9, "l": 0.5, "c": 1.0, "v": 1}]
        self.run_at(datetime(2026, 12, 29, 6, 11, 50, tzinfo=timezone.utc), 1.01, old_spike)
        self.assertEqual(self.pos()["status"], "OPEN")

    def test_both_sources_fail_keeps_checkpoint(self):
        self.open_pos()
        self.run_at(T0 + timedelta(minutes=20), None, None)
        p = self.pos()
        self.assertEqual(p["status"], "OPEN")
        self.assertEqual(p["last_checked_at"], iso(T0))

    def test_time_stop_ignores_candles_past_deadline(self):
        self.open_pos()
        deadline = T0 + timedelta(hours=12)
        # candle starting right before the deadline and ending after it spikes to TP: must not count
        c_start = int(deadline.timestamp()) // 60 * 60  # 18:07:00, ends 18:08:00 after the 18:07:30 deadline
        candles = [{"ts": c_start, "o": 1.0, "h": 1.5, "l": 1.0, "c": 1.0, "v": 1}]
        self.conn.execute("UPDATE positions SET last_checked_at=?", (iso(deadline - timedelta(minutes=10)),))
        self.run_at(deadline + timedelta(minutes=5), 1.0, candles)
        p = self.pos()
        self.assertEqual(p["exit_reason"], "TIME_STOP")
        self.assertEqual(p["closed_at"], iso(deadline))

    def test_disagreeing_candles_are_ignored(self):
        self.open_pos()
        c1 = int(datetime(2026, 12, 29, 6, 8, tzinfo=timezone.utc).timestamp())
        candles = [{"ts": c1, "o": 60.0, "h": 61.0, "l": 59.0, "c": 60.0, "v": 1}]  # quote-token priced
        self.run_at(datetime(2026, 12, 29, 6, 10, tzinfo=timezone.utc), 1.0, candles)
        p = self.pos()
        self.assertEqual(p["status"], "OPEN")
        self.assertEqual(p["last_checked_at"], iso(T0))

    def test_candle_size_covers_gap(self):
        for gap_h, expect in ((0.25, 1), (10, 1), (30, 5), (200, 15)):
            tf, agg, secs = exit_role.choose_candle_size(gap_h * 3600)
            self.assertEqual(agg, expect)
            self.assertLessEqual(gap_h * 3600 / secs + 3, exit_role.MAX_CANDLES_PER_REQUEST)


if __name__ == "__main__":
    unittest.main()
