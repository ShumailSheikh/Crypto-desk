"""Repeat-loss block and learning stats."""
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.learning import record_close, token_block_reason  # noqa: E402


class LearningBlockTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY,
                token_mint TEXT,
                status TEXT,
                closed_at TEXT,
                realized_pnl_usd REAL
            )
            """
        )

    def _close(self, mint: str, pnl: float, hours_ago: float, pos_id: int) -> None:
        closed = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        self.conn.execute(
            "INSERT INTO positions (id, token_mint, status, closed_at, realized_pnl_usd) VALUES (?, ?, 'CLOSED', ?, ?)",
            (pos_id, mint, closed, pnl),
        )
        record_close(self.conn, pos_id, mint, "MAX", pnl, closed)

    def test_two_recent_losses_block_the_token(self):
        self._close("mint-max", -1.3, 2, 1)
        self._close("mint-max", -1.2, 1, 2)
        reason = token_block_reason(self.conn, "mint-max", "Max")
        self.assertIn("Blocked Max", reason)
        self.assertIn("0/2 wins", reason)

    def test_one_loss_does_not_block(self):
        self._close("mint-max", -1.3, 1, 1)
        self.assertEqual(token_block_reason(self.conn, "mint-max", "Max"), "")

    def test_old_losses_outside_24h_do_not_block(self):
        self._close("mint-max", -1.3, 30, 1)
        self._close("mint-max", -1.2, 26, 2)
        self.assertEqual(token_block_reason(self.conn, "mint-max", "Max"), "")


if __name__ == "__main__":
    unittest.main()
