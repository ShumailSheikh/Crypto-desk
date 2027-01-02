"""Epoch reset keeps old trades and starts the dashboard book at $500."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import config, db  # noqa: E402
from engine.roles.risk import compute_portfolio_state  # noqa: E402


class EpochResetTest(unittest.TestCase):
    def test_archives_epoch_one_and_starts_five_hundred(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "desk.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE account (
                    id INTEGER PRIMARY KEY, starting_balance_usd REAL, cash_usd REAL,
                    realized_pnl_usd REAL, total_fees_usd REAL, day_ct TEXT,
                    day_start_equity_usd REAL, updated_at TEXT
                );
                INSERT INTO account VALUES (1, 100, 90, -10, 1, '2026-12-31', 100, '2026-12-31T00:00:00+00:00');
                CREATE TABLE positions (
                    id INTEGER PRIMARY KEY, status TEXT, token_mint TEXT, pool_address TEXT,
                    symbol TEXT, pool_name TEXT, opened_at TEXT, last_checked_at TEXT, closed_at TEXT,
                    entry_market_price REAL, entry_fill_price REAL, quantity REAL, cost_usd REAL,
                    entry_fee_usd REAL, entry_slippage_bps REAL, current_price REAL, peak_price REAL,
                    stop_loss_price REAL, take_profit_price REAL, trailing_active INTEGER,
                    trailing_stop_price REAL, exit_market_price REAL, exit_fill_price REAL,
                    exit_fee_usd REAL, proceeds_usd REAL, realized_pnl_usd REAL, realized_pnl_pct REAL,
                    exit_reason TEXT, entry_rationale TEXT
                );
                INSERT INTO positions (
                    id, status, token_mint, pool_address, symbol, pool_name, opened_at, last_checked_at,
                    closed_at, entry_market_price, entry_fill_price, quantity, cost_usd, entry_fee_usd,
                    entry_slippage_bps, current_price, peak_price, stop_loss_price, take_profit_price,
                    trailing_active, realized_pnl_usd, exit_reason
                ) VALUES (
                    1, 'CLOSED', 'MINT', 'POOL', 'OLD', 'OLD / SOL', '2026-12-30T00:00:00+00:00',
                    '2026-12-30T01:00:00+00:00', '2026-12-30T01:00:00+00:00',
                    1, 1, 10, 10, 0.1, 25, 0.9, 1, 0.88, 1.25, 0, -1.2, 'STOP_LOSS'
                );
                CREATE TABLE equity_history (
                    id INTEGER PRIMARY KEY, cycle_id TEXT, recorded_at TEXT, equity_usd REAL,
                    cash_usd REAL, unrealized_pnl_usd REAL, realized_pnl_usd REAL, open_positions INTEGER
                );
                CREATE TABLE role_decisions (
                    id INTEGER PRIMARY KEY, cycle_id TEXT, role TEXT, symbol TEXT, token_mint TEXT,
                    verdict TEXT, summary TEXT, details_json TEXT, created_at TEXT
                );
                CREATE TABLE activity_log (
                    id INTEGER PRIMARY KEY, cycle_id TEXT, role TEXT, level TEXT, message TEXT, created_at TEXT
                );
                CREATE TABLE cycle_runs (
                    cycle_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT, summary TEXT
                );
                """
            )
            conn.commit()
            conn.close()

            patches = [
                mock.patch.object(config, "STATE_DIR", root),
                mock.patch.object(config, "DB_PATH", db_path),
                mock.patch.object(db, "STATE_DIR", root),
                mock.patch.object(db, "DB_PATH", db_path),
                mock.patch.object(config, "EPOCH_RESET_ENABLED", True),
                mock.patch.object(db, "EPOCH_RESET_ENABLED", True),
                mock.patch.object(db, "ACCOUNT_EPOCH", 2),
                mock.patch.object(db, "STARTING_BALANCE_USD", 500.0),
            ]
            for patch in patches:
                patch.start()
            try:
                db.init_db()
                conn = db.get_conn()
                acct = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
                self.assertEqual(int(acct["epoch"]), 2)
                self.assertEqual(float(acct["cash_usd"]), 500.0)
                self.assertEqual(float(acct["starting_balance_usd"]), 500.0)
                old = conn.execute("SELECT epoch, status, realized_pnl_usd FROM positions WHERE id = 1").fetchone()
                self.assertEqual(int(old["epoch"]), 1)
                self.assertEqual(old["status"], "CLOSED")
                self.assertEqual(float(old["realized_pnl_usd"]), -1.2)
                state = compute_portfolio_state(conn)
                self.assertEqual(state["equity_usd"], 500.0)
                conn.close()
                db.init_db()
                conn = db.get_conn()
                again = conn.execute("SELECT cash_usd, epoch FROM account WHERE id = 1").fetchone()
                self.assertEqual(float(again["cash_usd"]), 500.0)
                self.assertEqual(int(again["epoch"]), 2)
                conn.close()
            finally:
                for patch in patches:
                    patch.stop()


if __name__ == "__main__":
    unittest.main()
