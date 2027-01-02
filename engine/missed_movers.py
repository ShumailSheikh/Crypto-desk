"""Daily missed-movers summary. Cheap public calls, at most once per Central day."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from .config import (
    EARLY_DISCOVERY_ENABLED,
    EARLY_MIN_AGE_HOURS,
    EARLY_MIN_LIQUIDITY_USD,
    MAX_POOL_AGE_DAYS,
    MIN_LIQUIDITY_USD,
    MIN_POOL_AGE_HOURS,
    MIN_VOLUME_1H_USD,
    MISSED_MOVERS_ENABLED,
)
from .db import ct_date_str, format_ct, utc_now_iso
from .market_data import (
    fetch_dexscreener_boosted_mints,
    fetch_gt_new_pools,
    fetch_gt_top_volume_pools,
    fetch_gt_trending_pools,
)

MIN_MISS_LIQUIDITY = 10_000.0
MIN_MISS_GAIN_PCT = 100.0


def ensure_missed_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS missed_movers_daily (
            day_ct TEXT PRIMARY KEY,
            summary_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def _age_hours(created: Any) -> float:
    if not created:
        return -1.0
    try:
        dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except Exception:
        return -1.0


def classify_dropout(conn: sqlite3.Connection, mint: str, pool: dict[str, Any]) -> tuple[str, str]:
    traded = conn.execute(
        "SELECT status, exit_reason FROM positions WHERE token_mint = ? ORDER BY id DESC LIMIT 1",
        (mint,),
    ).fetchone()
    if traded:
        return "traded", str(traded["exit_reason"] or traded["status"])

    rows = conn.execute(
        "SELECT role, verdict, summary, details_json FROM role_decisions WHERE token_mint = ? ORDER BY id DESC",
        (mint,),
    ).fetchall()
    if rows:
        by_role = {}
        for row in rows:
            by_role.setdefault(row["role"], row)
        if "RUG" in by_role and by_role["RUG"]["verdict"] != "PASS":
            return "rug check", by_role["RUG"]["summary"][:120]
        if "SIGNAL" in by_role and by_role["SIGNAL"]["verdict"] != "BUY":
            return "signal WAIT", by_role["SIGNAL"]["summary"][:120]
        if "SIGNAL" in by_role and by_role["SIGNAL"]["verdict"] == "BUY":
            return "signal BUY but not entered", by_role["SIGNAL"]["summary"][:120]
        last = rows[0]
        return f"{last['role']} {last['verdict']}", str(last["summary"] or "")[:120]

    age = _age_hours(pool.get("pool_created_at"))
    liq = float(pool.get("liquidity_usd") or 0.0)
    vol1 = float(pool.get("volume_h1_usd") or 0.0)
    min_age = EARLY_MIN_AGE_HOURS if EARLY_DISCOVERY_ENABLED else MIN_POOL_AGE_HOURS
    min_liq = EARLY_MIN_LIQUIDITY_USD if EARLY_DISCOVERY_ENABLED else MIN_LIQUIDITY_USD
    if age >= 0 and (age < min_age or age > MAX_POOL_AGE_DAYS * 24.0):
        return "pool age", f"age {age:.1f}h"
    if liq < min_liq:
        return "liquidity", f"liq ${liq:,.0f}"
    if vol1 < MIN_VOLUME_1H_USD:
        return "volume", f"1h vol ${vol1:,.0f}"
    return "never in the scan universe", "no role decision for this mint"


def build_missed_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    pools = (
        fetch_gt_trending_pools(page=1)
        + fetch_gt_top_volume_pools(page=1)
        + fetch_gt_new_pools(page=1)
    )
    boosted = fetch_dexscreener_boosted_mints()
    by_mint: dict[str, dict[str, Any]] = {}
    for pool in pools:
        mint = pool.get("token_mint") or ""
        if not mint:
            continue
        prev = by_mint.get(mint)
        if prev is None or float(pool.get("liquidity_usd") or 0) > float(prev.get("liquidity_usd") or 0):
            by_mint[mint] = pool

    misses = []
    counts: dict[str, int] = {}
    for mint, pool in by_mint.items():
        gain = float(pool.get("change_h24_pct") or 0.0)
        liq = float(pool.get("liquidity_usd") or 0.0)
        if liq < MIN_MISS_LIQUIDITY or gain < MIN_MISS_GAIN_PCT:
            continue
        stage, detail = classify_dropout(conn, mint, pool)
        if stage == "traded":
            continue
        counts[stage] = counts.get(stage, 0) + 1
        misses.append({
            "symbol": pool.get("symbol") or "",
            "mint": mint,
            "gain24hPct": round(gain, 1),
            "liquidityUsd": round(liq, 0),
            "stage": stage,
            "detail": detail,
            "boosted": mint in boosted,
        })
    misses.sort(key=lambda row: row["gain24hPct"], reverse=True)
    return {
        "updatedAtCt": format_ct(utc_now_iso()),
        "scanned": len(by_mint),
        "missCount": len(misses),
        "countsByStage": counts,
        "top": misses[:5],
    }


def missed_movers_for_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return today's cached summary, refreshing it at most once per Central day."""
    if not MISSED_MOVERS_ENABLED:
        return {"updatedAtCt": format_ct(utc_now_iso()), "missCount": 0, "countsByStage": {}, "top": []}
    ensure_missed_table(conn)
    day = ct_date_str()
    row = conn.execute("SELECT summary_json FROM missed_movers_daily WHERE day_ct = ?", (day,)).fetchone()
    if row:
        try:
            cached = json.loads(row["summary_json"])
            if isinstance(cached, dict):
                return cached
        except json.JSONDecodeError:
            pass
    try:
        summary = build_missed_summary(conn)
    except Exception:
        summary = {"updatedAtCt": format_ct(utc_now_iso()), "missCount": 0, "countsByStage": {}, "top": []}
    if not summary.get("scanned"):
        # A rate-limited refresh should not freeze an empty summary for the rest of the day.
        return summary
    conn.execute(
        """
        INSERT INTO missed_movers_daily (day_ct, summary_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(day_ct) DO UPDATE SET summary_json = excluded.summary_json, updated_at = excluded.updated_at
        """,
        (day, json.dumps(summary, separators=(",", ":")), utc_now_iso()),
    )
    return summary
