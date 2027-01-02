"""Regression tests for duplicate SIR entries, cooldown bypass, and hard signal gates."""
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import config, db  # noqa: E402
from engine.learning import entry_block_reason  # noqa: E402
from engine.roles import exit as exit_role  # noqa: E402
from engine.roles import signal as signal_role  # noqa: E402
from engine.roles.chief import run_chief_decision  # noqa: E402
from engine.roles.sniper import execute_paper_entry  # noqa: E402

SIR = "9D1vMKCHxfQBju7bqTCMuYQTetGdkRZT4NZ3buHUpump"


def _candles(closes):
    rows = []
    for i, close in enumerate(closes):
        rows.append({"ts": 1_700_000_000 + i * 900, "o": close, "h": close, "l": close, "c": close, "v": 1000.0})
    return rows


class EntryGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(config, "STATE_DIR", d),
            mock.patch.object(config, "DB_PATH", d / "desk.db"),
            mock.patch.object(db, "STATE_DIR", d),
            mock.patch.object(db, "DB_PATH", d / "desk.db"),
        ]
        for patch in self.patches:
            patch.start()
        db.init_db()
        self.conn = db.get_conn()

    def tearDown(self):
        self.conn.close()
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def _insert(self, *, status, mint, pool, symbol, opened, closed=None, pnl=None, cost=49.17):
        self.conn.execute(
            """
            INSERT INTO positions (
                status, token_mint, pool_address, symbol, pool_name, opened_at, last_checked_at,
                closed_at, entry_market_price, entry_fill_price, quantity, cost_usd, entry_fee_usd,
                entry_slippage_bps, current_price, peak_price, stop_loss_price, take_profit_price,
                trailing_active, realized_pnl_usd, epoch
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 10, ?, 0.1, 25, 1, 1, 0.88, 1.25, 0, ?, 2)
            """,
            (status, mint, pool, symbol, symbol, opened, opened, closed, cost, pnl),
        )
        self.conn.commit()

    def test_cooldown_and_open_mint_block_a_second_pool(self):
        now = datetime.now(timezone.utc)
        closed = (now - timedelta(minutes=30)).isoformat()
        self._insert(
            status="CLOSED", mint=SIR, pool="POOL-A", symbol="SIR",
            opened=(now - timedelta(hours=1)).isoformat(), closed=closed, pnl=0.61,
        )
        self.assertIn("Cooldown", entry_block_reason(self.conn, SIR, "SIR"))
        self._insert(
            status="OPEN", mint=SIR, pool="POOL-B", symbol="SIR2",
            opened=now.isoformat(),
        )
        self.assertIn("Already holding", entry_block_reason(self.conn, SIR, "OTHER"))

    def test_repeat_loss_block_still_applies(self):
        now = datetime.now(timezone.utc)
        for i, hours in enumerate((6, 5)):
            self._insert(
                status="CLOSED", mint="LOSSMINT", pool=f"P{i}", symbol="LOSS",
                opened=(now - timedelta(hours=hours + 1)).isoformat(),
                closed=(now - timedelta(hours=hours)).isoformat(),
                pnl=-1.0,
            )
        reason = entry_block_reason(self.conn, "LOSSMINT", "LOSS")
        self.assertTrue(reason.startswith("Blocked"))

    def _signal(self, *, chg, buy_ratio, closes, boost=True):
        pool = {
            "symbol": "SIR",
            "token_mint": SIR,
            "pool_address": "POOL",
            "buys_h1": int(buy_ratio * 100),
            "sells_h1": 100 - int(buy_ratio * 100),
            "change_h1_pct": chg,
            "age_hours": 10,
            "smart_boost": boost,
            "dexscreener_boosted": True,
            "trending_rank": 2,
            "buys_m15": 20,
        }
        with mock.patch.object(signal_role, "_load_candles", return_value=(_candles(closes), 15, "ok")), \
             mock.patch.object(signal_role, "last_ohlcv_status", return_value=200):
            return signal_role.run_signal_check(self.conn, "cyc", pool)

    def test_boosts_cannot_override_falling_momentum_or_sma(self):
        falling = self._signal(chg=-18.5, buy_ratio=0.53, closes=[1.2, 1.15, 1.1, 1.05, 1.0, 0.95])
        self.assertEqual(falling["action"], "WAIT")
        self.assertGreaterEqual(falling["score"], 60)
        weak_flow = self._signal(chg=4.0, buy_ratio=0.40, closes=[1.0, 1.02, 1.04, 1.06, 1.08, 1.12])
        self.assertEqual(weak_flow["action"], "WAIT")
        healthy = self._signal(chg=4.0, buy_ratio=0.60, closes=[1.0, 1.02, 1.04, 1.06, 1.08, 1.12], boost=False)
        self.assertEqual(healthy["action"], "BUY")

    def test_chief_and_sniper_refuse_a_mint_already_open(self):
        now = datetime.now(timezone.utc).isoformat()
        self._insert(status="OPEN", mint=SIR, pool="POOL-A", symbol="SIR", opened=now)
        item = {
            "pool": {"symbol": "SIR", "token_mint": SIR, "pool_address": "POOL-B", "liquidity_usd": 80_000, "price_usd": 1.0, "pool_name": "SIR"},
            "rug": {"passed": True, "metrics": {"score_normalised": 1}},
            "whale": {"dumping": False, "verdict": "NEUTRAL", "score_bonus": 0},
            "signal": {"action": "BUY", "score": 72, "reason": "boost"},
        }
        winner = run_chief_decision(self.conn, "cyc", [item], {"veto": False, "reason": "", "approved_usd": 49.0})
        self.assertIsNone(winner)
        skipped = execute_paper_entry(self.conn, "cyc", item, 49.0)
        self.assertIsNone(skipped)
        opens = self.conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN' AND token_mint=?", (SIR,)).fetchone()[0]
        self.assertEqual(opens, 1)

    def test_newer_duplicate_closes_at_live_price_and_keeps_the_account(self):
        older = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        newer = datetime.now(timezone.utc).isoformat()
        self._insert(status="OPEN", mint=SIR, pool="POOL", symbol="SIR", opened=older, cost=49.17)
        self._insert(status="OPEN", mint=SIR, pool="POOL", symbol="SIR", opened=newer, cost=49.19)
        cash_before = float(self.conn.execute("SELECT cash_usd FROM account WHERE id=1").fetchone()[0])
        start = float(self.conn.execute("SELECT starting_balance_usd FROM account WHERE id=1").fetchone()[0])
        with mock.patch.object(exit_role, "fetch_gt_pool", return_value={"price_usd": 1.0, "liquidity_usd": 100_000}):
            closed = exit_role.close_duplicate_open_positions(self.conn, "exit-test")
        self.conn.commit()
        self.assertEqual(len(closed), 1)
        rows = self.conn.execute("SELECT id, status, exit_reason FROM positions WHERE token_mint=? ORDER BY id", (SIR,)).fetchall()
        self.assertEqual(rows[0]["status"], "OPEN")
        self.assertEqual(rows[1]["status"], "CLOSED")
        self.assertEqual(rows[1]["exit_reason"], "DUPLICATE_POSITION")
        cash_after = float(self.conn.execute("SELECT cash_usd FROM account WHERE id=1").fetchone()[0])
        self.assertGreater(cash_after, cash_before)
        start_after = float(self.conn.execute("SELECT starting_balance_usd FROM account WHERE id=1").fetchone()[0])
        self.assertEqual(start, 500.0)
        self.assertEqual(start_after, 500.0)


if __name__ == "__main__":
    unittest.main()
