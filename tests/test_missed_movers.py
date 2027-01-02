"""Missed-mover dropout classification."""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.missed_movers import classify_dropout  # noqa: E402


class MissedMoverTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE positions (token_mint TEXT, status TEXT, exit_reason TEXT, id INTEGER);
            CREATE TABLE role_decisions (
                id INTEGER PRIMARY KEY, role TEXT, verdict TEXT, summary TEXT, details_json TEXT, token_mint TEXT
            );
            """
        )

    def test_unseen_mint_is_outside_the_scan(self):
        stage, detail = classify_dropout(
            self.conn,
            "mint-new",
            {"pool_created_at": None, "liquidity_usd": 40000, "volume_h1_usd": 20000},
        )
        self.assertEqual(stage, "never in the scan universe")
        self.assertIn("no role decision", detail)

    def test_signal_wait_is_reported(self):
        self.conn.execute(
            "INSERT INTO role_decisions (role, verdict, summary, details_json, token_mint) VALUES ('SIGNAL', 'WAIT', 'LM: WAIT score 10', '{}', 'mint-lm')"
        )
        stage, detail = classify_dropout(self.conn, "mint-lm", {"liquidity_usd": 20000, "volume_h1_usd": 9000})
        self.assertEqual(stage, "signal WAIT")
        self.assertIn("WAIT", detail)


if __name__ == "__main__":
    unittest.main()
