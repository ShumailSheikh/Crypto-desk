"""Per-token and per-feature paper-trade stats. Used only for entry blocks."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .config import (
    LEARNING_GATE_ENABLED,
    LEARNING_MIN_TRADES,
    LEARNING_MIN_WIN_RATE,
    TOKEN_REPEAT_LOSS_BLOCK,
    TOKEN_REPEAT_LOSS_COUNT,
    TOKEN_REPEAT_LOSS_HOURS,
    TOKEN_COOLDOWN_HOURS,
    TOKEN_SESSION_LOSS_BLOCK,
    TOKEN_SESSION_LOSS_COUNT,
)
from .db import ct_date_str, log_activity


def ensure_learning_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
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


def _bucket_score(score: float) -> str:
    if score < 70:
        return "score<70"
    if score < 85:
        return "score70-84"
    return "score85+"


def _bucket_momentum(change_h1: float) -> str:
    if change_h1 < 5:
        return "mom<5"
    if change_h1 < 15:
        return "mom5-15"
    return "mom15+"


def _bucket_liquidity(liquidity: float) -> str:
    if liquidity < 50_000:
        return "liq<50k"
    if liquidity < 150_000:
        return "liq50-150k"
    return "liq150k+"


def record_entry(conn: sqlite3.Connection, position_id: int, pool: dict[str, Any], signal: dict[str, Any]) -> None:
    ensure_learning_tables(conn)
    details = signal.get("details") or {}
    hour = datetime.now(timezone.utc).astimezone().strftime("%H")
    try:
        from .config import CT_TZ
        hour = datetime.now(CT_TZ).strftime("%H")
    except Exception:
        pass
    conn.execute(
        """
        INSERT OR REPLACE INTO learning_trades (
            position_id, token_mint, symbol, score_bucket, momentum_bucket,
            liquidity_bucket, hour_bucket, pnl_usd, closed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)
        """,
        (
            position_id,
            pool["token_mint"],
            pool["symbol"],
            _bucket_score(float(signal.get("score") or details.get("score") or 0.0)),
            _bucket_momentum(float(pool.get("change_h1_pct") or details.get("change_h1_pct") or 0.0)),
            _bucket_liquidity(float(pool.get("liquidity_usd") or 0.0)),
            hour,
        ),
    )


def _bump(conn: sqlite3.Connection, scope: str, bucket: str, pnl: float) -> None:
    row = conn.execute(
        "SELECT trades, wins, pnl_usd FROM learning_stats WHERE scope = ? AND bucket = ?",
        (scope, bucket),
    ).fetchone()
    win = 1 if pnl > 0 else 0
    if row is None:
        conn.execute(
            "INSERT INTO learning_stats (scope, bucket, trades, wins, pnl_usd) VALUES (?, ?, 1, ?, ?)",
            (scope, bucket, win, pnl),
        )
    else:
        conn.execute(
            """
            UPDATE learning_stats
            SET trades = trades + 1, wins = wins + ?, pnl_usd = pnl_usd + ?
            WHERE scope = ? AND bucket = ?
            """,
            (win, pnl, scope, bucket),
        )


def record_close(conn: sqlite3.Connection, position_id: int, mint: str, symbol: str, pnl: float, closed_at: str) -> None:
    ensure_learning_tables(conn)
    row = conn.execute("SELECT * FROM learning_trades WHERE position_id = ?", (position_id,)).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO learning_trades (
                position_id, token_mint, symbol, score_bucket, momentum_bucket,
                liquidity_bucket, hour_bucket, pnl_usd, closed_at
            ) VALUES (?, ?, ?, 'unknown', 'unknown', 'unknown', 'unknown', ?, ?)
            """,
            (position_id, mint, symbol, pnl, closed_at),
        )
        buckets = [("token", mint)]
    else:
        conn.execute(
            "UPDATE learning_trades SET pnl_usd = ?, closed_at = ? WHERE position_id = ?",
            (pnl, closed_at, position_id),
        )
        buckets = [
            ("token", mint),
            ("score", row["score_bucket"]),
            ("momentum", row["momentum_bucket"]),
            ("liquidity", row["liquidity_bucket"]),
            ("hour", row["hour_bucket"]),
        ]
    for scope, bucket in buckets:
        _bump(conn, scope, bucket, pnl)


def seed_stats_from_closed_positions(conn: sqlite3.Connection) -> None:
    """Fill token stats from closes that happened before the learning tables existed."""
    ensure_learning_tables(conn)
    existing = conn.execute("SELECT COUNT(*) FROM learning_stats WHERE scope = 'token'").fetchone()[0]
    if int(existing) > 0:
        return
    rows = conn.execute(
        """
        SELECT id, token_mint, symbol, realized_pnl_usd, closed_at
        FROM positions
        WHERE status = 'CLOSED'
        """
    ).fetchall()
    for row in rows:
        record_close(
            conn,
            int(row["id"]),
            row["token_mint"],
            row["symbol"],
            float(row["realized_pnl_usd"] or 0.0),
            row["closed_at"] or "",
        )


def entry_block_reason(conn: sqlite3.Connection, mint: str, symbol: str, now: Optional[datetime] = None) -> str:
    """Block a mint that is already open, still in cooldown, or repeat-loss blocked.

    Identity is the token mint, so a second pool or symbol for the same token cannot re-enter.
    """
    now = now or datetime.now(timezone.utc)
    held = conn.execute(
        "SELECT id FROM positions WHERE status = 'OPEN' AND token_mint = ? LIMIT 1",
        (mint,),
    ).fetchone()
    if held:
        return f"Already holding {symbol}"
    cutoff = (now - timedelta(hours=TOKEN_COOLDOWN_HOURS)).isoformat()
    cooled = conn.execute(
        """
        SELECT closed_at FROM positions
        WHERE token_mint = ? AND status = 'CLOSED' AND closed_at IS NOT NULL AND closed_at >= ?
        ORDER BY closed_at DESC LIMIT 1
        """,
        (mint, cutoff),
    ).fetchone()
    if cooled:
        return f"Cooldown {symbol}: exited within {TOKEN_COOLDOWN_HOURS:.0f}h"
    return token_block_reason(conn, mint, symbol, now)


def token_block_reason(conn: sqlite3.Connection, mint: str, symbol: str, now: Optional[datetime] = None) -> str:
    """Return a LEARNING block reason, or empty if the token may be entered."""
    ensure_learning_tables(conn)
    seed_stats_from_closed_positions(conn)
    now = now or datetime.now(timezone.utc)
    if TOKEN_REPEAT_LOSS_BLOCK:
        cutoff = (now - timedelta(hours=TOKEN_REPEAT_LOSS_HOURS)).isoformat()
        losses = conn.execute(
            """
            SELECT COUNT(*) FROM positions
            WHERE token_mint = ? AND status = 'CLOSED' AND closed_at >= ?
              AND COALESCE(realized_pnl_usd, 0) <= 0
            """,
            (mint, cutoff),
        ).fetchone()[0]
        if int(losses) >= TOKEN_REPEAT_LOSS_COUNT:
            wins = conn.execute(
                """
                SELECT COUNT(*) FROM positions
                WHERE token_mint = ? AND status = 'CLOSED' AND closed_at >= ?
                  AND COALESCE(realized_pnl_usd, 0) > 0
                """,
                (mint, cutoff),
            ).fetchone()[0]
            return f"Blocked {symbol}: {int(wins)}/{int(wins) + int(losses)} wins"
    if TOKEN_SESSION_LOSS_BLOCK:
        day = ct_date_str(now)
        losses = conn.execute(
            """
            SELECT COUNT(*) FROM positions
            WHERE token_mint = ? AND status = 'CLOSED' AND closed_at >= ?
              AND COALESCE(realized_pnl_usd, 0) <= 0
            """,
            (mint, day),
        ).fetchone()[0]
        if int(losses) >= TOKEN_SESSION_LOSS_COUNT:
            return f"Blocked {symbol}: {TOKEN_SESSION_LOSS_COUNT} losses this session"
    if LEARNING_GATE_ENABLED:
        row = conn.execute(
            "SELECT trades, wins FROM learning_stats WHERE scope = 'token' AND bucket = ?",
            (mint,),
        ).fetchone()
        if row and int(row["trades"]) >= LEARNING_MIN_TRADES:
            rate = int(row["wins"]) / int(row["trades"])
            if rate < LEARNING_MIN_WIN_RATE:
                return f"Blocked {symbol}: {int(row['wins'])}/{int(row['trades'])} wins"
    return ""


def log_block(conn: sqlite3.Connection, cycle_id: str, reason: str) -> None:
    log_activity(conn, cycle_id, "LEARNING", "veto", reason)
