"""SQLite persistence layer for the paper-trading desk."""
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from .config import (
    ACCOUNT_EPOCH,
    CT_TZ,
    DB_PATH,
    EPOCH_RESET_ENABLED,
    STARTING_BALANCE_USD,
    STATE_DIR,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_ct(iso_or_ts: Any, short: bool = False) -> str:
    if iso_or_ts is None:
        return ""
    if isinstance(iso_or_ts, (int, float)):
        dt = datetime.fromtimestamp(float(iso_or_ts), tz=timezone.utc).astimezone(CT_TZ)
    else:
        s = str(iso_or_ts).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s).astimezone(CT_TZ)
    if short:
        return dt.strftime("%I:%M %p").lstrip("0") + " CT"
    return dt.strftime("%b %d, %I:%M %p").replace(" 0", " ") + " CT"


def ct_date_str(dt_utc: Optional[datetime] = None) -> str:
    dt = (dt_utc or datetime.now(timezone.utc)).astimezone(CT_TZ)
    return dt.strftime("%Y-%m-%d")


def get_conn() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                starting_balance_usd REAL NOT NULL,
                cash_usd REAL NOT NULL,
                realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                total_fees_usd REAL NOT NULL DEFAULT 0.0,
                day_ct TEXT NOT NULL,
                day_start_equity_usd REAL NOT NULL,
                updated_at TEXT NOT NULL,
                epoch INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL, -- 'OPEN' or 'CLOSED'
                token_mint TEXT NOT NULL,
                pool_address TEXT NOT NULL,
                symbol TEXT NOT NULL,
                pool_name TEXT NOT NULL,
                opened_at TEXT NOT NULL,
                last_checked_at TEXT NOT NULL,
                closed_at TEXT,
                entry_market_price REAL NOT NULL,
                entry_fill_price REAL NOT NULL,
                quantity REAL NOT NULL,
                cost_usd REAL NOT NULL,
                entry_fee_usd REAL NOT NULL,
                entry_slippage_bps REAL NOT NULL,
                current_price REAL NOT NULL,
                peak_price REAL NOT NULL,
                stop_loss_price REAL NOT NULL,
                take_profit_price REAL NOT NULL,
                trailing_active INTEGER NOT NULL DEFAULT 0,
                trailing_stop_price REAL,
                exit_market_price REAL,
                exit_fill_price REAL,
                exit_fee_usd REAL,
                proceeds_usd REAL,
                realized_pnl_usd REAL,
                realized_pnl_pct REAL,
                exit_reason TEXT,
                entry_rationale TEXT,
                epoch INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS role_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_id TEXT NOT NULL,
                role TEXT NOT NULL,
                symbol TEXT,
                token_mint TEXT,
                verdict TEXT NOT NULL,
                summary TEXT NOT NULL,
                details_json TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_id TEXT NOT NULL,
                role TEXT NOT NULL,
                level TEXT NOT NULL, -- 'info', 'pass', 'warn', 'action', 'veto'
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS equity_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_id TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                equity_usd REAL NOT NULL,
                cash_usd REAL NOT NULL,
                unrealized_pnl_usd REAL NOT NULL,
                realized_pnl_usd REAL NOT NULL,
                open_positions INTEGER NOT NULL,
                epoch INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS cycle_runs (
                cycle_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                summary TEXT
            );

            CREATE TABLE IF NOT EXISTS smart_wallet_cursor (
                wallet TEXT PRIMARY KEY,
                last_signature TEXT NOT NULL,
                checked_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS smart_buys (
                signature TEXT NOT NULL,
                wallet TEXT NOT NULL,
                handle TEXT NOT NULL,
                mint TEXT NOT NULL,
                symbol TEXT NOT NULL DEFAULT '',
                usd REAL NOT NULL DEFAULT 0,
                bought_at TEXT NOT NULL,
                PRIMARY KEY (signature, wallet, mint)
            );

            CREATE TABLE IF NOT EXISTS smart_money_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS learning_trades (
                position_id INTEGER PRIMARY KEY,
                token_mint TEXT NOT NULL,
                symbol TEXT NOT NULL,
                score_bucket TEXT NOT NULL,
                momentum_bucket TEXT NOT NULL,
                liquidity_bucket TEXT NOT NULL,
                hour_bucket TEXT NOT NULL,
                pnl_usd REAL,
                closed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS missed_movers_daily (
                day_ct TEXT PRIMARY KEY,
                summary_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS learning_stats (
                scope TEXT NOT NULL,
                bucket TEXT NOT NULL,
                trades INTEGER NOT NULL,
                wins INTEGER NOT NULL,
                pnl_usd REAL NOT NULL,
                PRIMARY KEY (scope, bucket)
            );
            """
        )
        _ensure_column(conn, "account", "epoch", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "positions", "epoch", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "equity_history", "epoch", "INTEGER NOT NULL DEFAULT 1")
        row = conn.execute("SELECT id FROM account WHERE id = 1").fetchone()
        if row is None:
            now = utc_now_iso()
            epoch = ACCOUNT_EPOCH if EPOCH_RESET_ENABLED else 1
            start = STARTING_BALANCE_USD if EPOCH_RESET_ENABLED else 100.0
            conn.execute(
                """
                INSERT INTO account (
                    id, starting_balance_usd, cash_usd, realized_pnl_usd,
                    total_fees_usd, day_ct, day_start_equity_usd, updated_at, epoch
                ) VALUES (1, ?, ?, 0.0, 0.0, ?, ?, ?, ?)
                """,
                (start, start, ct_date_str(), start, now, epoch),
            )
        else:
            maybe_start_epoch(conn)
        conn.commit()
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def current_epoch(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT epoch FROM account WHERE id = 1").fetchone()
    if row is None:
        return ACCOUNT_EPOCH if EPOCH_RESET_ENABLED else 1
    try:
        return int(row["epoch"] or 1)
    except (KeyError, IndexError, TypeError):
        return 1


def maybe_start_epoch(conn: sqlite3.Connection) -> None:
    """Archive the prior paper book and open a fresh epoch. Learning rows stay put."""
    if not EPOCH_RESET_ENABLED:
        return
    acct = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
    if acct is None:
        return
    epoch = 1
    try:
        epoch = int(acct["epoch"] or 1)
    except (KeyError, IndexError, TypeError):
        epoch = 1
    if epoch >= ACCOUNT_EPOCH:
        return
    now = utc_now_iso()
    conn.execute("UPDATE positions SET epoch = 1 WHERE epoch IS NULL OR epoch < 1")
    conn.execute("UPDATE equity_history SET epoch = 1 WHERE epoch IS NULL OR epoch < 1")
    # Close leftover opens on the old book without crediting the new cash balance.
    conn.execute(
        """
        UPDATE positions SET
            status = 'CLOSED',
            closed_at = ?,
            exit_reason = 'EPOCH_ARCHIVE',
            proceeds_usd = COALESCE(proceeds_usd, 0),
            realized_pnl_usd = COALESCE(realized_pnl_usd, 0),
            realized_pnl_pct = COALESCE(realized_pnl_pct, 0)
        WHERE status = 'OPEN' AND epoch < ?
        """,
        (now, ACCOUNT_EPOCH),
    )
    conn.execute(
        """
        UPDATE account SET
            epoch = ?,
            starting_balance_usd = ?,
            cash_usd = ?,
            realized_pnl_usd = 0.0,
            total_fees_usd = 0.0,
            day_ct = ?,
            day_start_equity_usd = ?,
            updated_at = ?
        WHERE id = 1
        """,
        (ACCOUNT_EPOCH, STARTING_BALANCE_USD, STARTING_BALANCE_USD, ct_date_str(), STARTING_BALANCE_USD, now),
    )


def log_role_decision(
    conn: sqlite3.Connection,
    cycle_id: str,
    role: str,
    verdict: str,
    summary: str,
    symbol: Optional[str] = None,
    token_mint: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO role_decisions (cycle_id, role, symbol, token_mint, verdict, summary, details_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cycle_id,
            role,
            symbol,
            token_mint,
            verdict,
            summary,
            json.dumps(details or {}, default=str),
            utc_now_iso(),
        ),
    )


def log_activity(
    conn: sqlite3.Connection,
    cycle_id: str,
    role: str,
    level: str,
    message: str,
) -> None:
    conn.execute(
        """
        INSERT INTO activity_log (cycle_id, role, level, message, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (cycle_id, role, level, message, utc_now_iso()),
    )
