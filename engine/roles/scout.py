"""SCOUT role: discovers eligible Solana pools from public APIs."""
from datetime import datetime, timedelta, timezone
import sqlite3
from typing import Any

from ..config import (
    EARLY_DISCOVERY_ENABLED,
    EARLY_MAX_AGE_HOURS,
    EARLY_MIN_AGE_HOURS,
    EARLY_MIN_BUY_RATIO_1H,
    EARLY_MIN_LIQUIDITY_USD,
    EARLY_MIN_VOLUME_1H_USD,
    EXCLUDED_MINTS,
    EXCLUDED_SYMBOLS,
    MAX_POOL_AGE_DAYS,
    MAX_SCOUT_CANDIDATES,
    MIN_LIQUIDITY_USD,
    MIN_POOL_AGE_HOURS,
    MIN_VOLUME_1H_USD,
    MIN_VOLUME_24H_USD,
    SCOUT_TARGET_POOLS,
    TOKEN_COOLDOWN_HOURS,
    WIDE_SCOUT_ENABLED,
)
from ..db import log_activity, log_role_decision
from ..learning import log_block, token_block_reason
from ..market_data import (
    scan_budget_left,
    fetch_dexscreener_boosted_mints,
    fetch_dexscreener_latest_boosts,
    fetch_dexscreener_latest_profiles,
    fetch_dexscreener_pools,
    fetch_gt_new_pools,
    fetch_gt_top_volume_pools,
    fetch_gt_trending_pools,
)

LAST_SCAN = {"pools": 0, "new_pools": 0, "shortlisted": 0, "early": 0}


def _pool_age_hours(created_iso: Any, now: datetime) -> float:
    if not created_iso:
        return -1.0
    try:
        dt = datetime.fromisoformat(str(created_iso).replace("Z", "+00:00"))
        return max(0.0, (now - dt).total_seconds() / 3600.0)
    except Exception:
        return -1.0


def _buy_ratio(pool: dict[str, Any]) -> float:
    buys = int(pool.get("buys_h1") or 0)
    sells = int(pool.get("sells_h1") or 0)
    total = buys + sells
    return (buys / total) if total > 0 else 0.0


def run_scout(conn: sqlite3.Connection, cycle_id: str) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    open_mints = {
        r["token_mint"]
        for r in conn.execute("SELECT token_mint FROM positions WHERE status = 'OPEN'").fetchall()
    }
    cooldown_cutoff = (now - timedelta(hours=TOKEN_COOLDOWN_HOURS)).isoformat()
    cooldown_mints = {
        r["token_mint"]
        for r in conn.execute(
            "SELECT token_mint FROM positions WHERE status = 'CLOSED' AND closed_at >= ?",
            (cooldown_cutoff,),
        ).fetchall()
    }

    boosted_mints = fetch_dexscreener_boosted_mints()
    raw_by_mint: dict[str, dict[str, Any]] = {}
    new_pool_mints: set[str] = set()
    trending_rank: dict[str, int] = {}

    def _absorb(pools: list[dict[str, Any]], *, new_feed: bool = False, trending: bool = False) -> None:
        for idx, pool in enumerate(pools):
            mint = pool.get("token_mint") or ""
            if not mint:
                continue
            if new_feed:
                new_pool_mints.add(mint)
            if trending and mint not in trending_rank:
                trending_rank[mint] = idx + 1
            prev = raw_by_mint.get(mint)
            if prev is None or pool["liquidity_usd"] > prev["liquidity_usd"]:
                raw_by_mint[mint] = pool

    if WIDE_SCOUT_ENABLED:
        for page in (1, 2):
            if not scan_budget_left():
                break
            _absorb(fetch_gt_trending_pools(page=page), trending=True)
            _absorb(fetch_gt_new_pools(page=page), new_feed=True)
            _absorb(fetch_gt_top_volume_pools(page=page))
            if len(raw_by_mint) >= SCOUT_TARGET_POOLS:
                break
        if len(raw_by_mint) < 80 and scan_budget_left():
            _absorb(fetch_gt_top_volume_pools(page=3))
            _absorb(fetch_gt_trending_pools(page=3), trending=True)
    else:
        _absorb(fetch_gt_trending_pools(page=1), trending=True)
        _absorb(fetch_gt_new_pools(page=1), new_feed=True)

    if EARLY_DISCOVERY_ENABLED:
        profile_mints = list(fetch_dexscreener_latest_profiles() | fetch_dexscreener_latest_boosts())
        missing = [m for m in profile_mints if m not in raw_by_mint][:30]
        if missing:
            _absorb(fetch_dexscreener_pools(missing), new_feed=True)
        boosted_mints |= fetch_dexscreener_latest_boosts()

    candidates: list[dict[str, Any]] = []
    rejected_counts = {"age": 0, "liquidity": 0, "volume": 0, "excluded": 0, "held_or_cooldown": 0, "flow": 0}

    for mint, pool in raw_by_mint.items():
        sym_upper = (pool.get("symbol") or "").upper()
        if mint in EXCLUDED_MINTS or sym_upper in EXCLUDED_SYMBOLS:
            rejected_counts["excluded"] += 1
            continue
        if pool.get("quote_symbol", "").upper() not in {"SOL", "WSOL", "USDC", "USDT"}:
            rejected_counts["excluded"] += 1
            continue
        if mint in open_mints or mint in cooldown_mints:
            rejected_counts["held_or_cooldown"] += 1
            continue
        block_reason = token_block_reason(conn, mint, pool.get("symbol") or mint[:6])
        if block_reason:
            rejected_counts["held_or_cooldown"] += 1
            log_block(conn, cycle_id, block_reason)
            continue
        age_h = _pool_age_hours(pool.get("pool_created_at"), now)
        early = bool(
            EARLY_DISCOVERY_ENABLED
            and age_h >= EARLY_MIN_AGE_HOURS
            and age_h < EARLY_MAX_AGE_HOURS
        )
        if early:
            if pool["liquidity_usd"] < EARLY_MIN_LIQUIDITY_USD or pool["price_usd"] <= 0:
                rejected_counts["liquidity"] += 1
                continue
            if pool["volume_h1_usd"] < EARLY_MIN_VOLUME_1H_USD:
                rejected_counts["volume"] += 1
                continue
            if _buy_ratio(pool) < EARLY_MIN_BUY_RATIO_1H:
                rejected_counts["flow"] += 1
                continue
        else:
            if age_h < MIN_POOL_AGE_HOURS or age_h > MAX_POOL_AGE_DAYS * 24.0:
                rejected_counts["age"] += 1
                continue
            if pool["liquidity_usd"] < MIN_LIQUIDITY_USD or pool["price_usd"] <= 0:
                rejected_counts["liquidity"] += 1
                continue
            if pool["volume_h24_usd"] < MIN_VOLUME_24H_USD or pool["volume_h1_usd"] < MIN_VOLUME_1H_USD:
                rejected_counts["volume"] += 1
                continue

        pool["age_hours"] = round(age_h, 2)
        pool["early"] = early
        pool["dexscreener_boosted"] = mint in boosted_mints
        pool["trending_rank"] = trending_rank.get(mint, 0)
        pool["new_pool"] = mint in new_pool_mints
        turnover_1h = pool["volume_h1_usd"] / max(pool["liquidity_usd"], 1.0)
        pool["scout_score"] = round(min(turnover_1h * 20.0, 60.0) + (10.0 if pool["dexscreener_boosted"] else 0.0), 2)
        candidates.append(pool)

    candidates.sort(key=lambda p: (p["scout_score"], p["volume_h1_usd"]), reverse=True)
    selected = candidates[:MAX_SCOUT_CANDIDATES]
    LAST_SCAN.update({
        "pools": len(raw_by_mint),
        "new_pools": len(new_pool_mints),
        "shortlisted": len(selected),
        "early": sum(1 for p in selected if p.get("early")),
    })

    verdict = "FOUND" if selected else "NONE"
    top_syms = ", ".join(p["symbol"] for p in selected) if selected else "none"
    age_note = (
        f"early age >= {EARLY_MIN_AGE_HOURS * 60:.0f}m"
        if EARLY_DISCOVERY_ENABLED
        else f"age >= {MIN_POOL_AGE_HOURS:.0f}h"
    )
    summary = (
        f"Scanned {len(raw_by_mint)} unique Solana pools ({len(new_pool_mints)} from new-pool feeds); "
        f"shortlisted {len(selected)} ({top_syms}) meeting {age_note}, "
        f"liq >= ${MIN_LIQUIDITY_USD:,.0f} or early ${EARLY_MIN_LIQUIDITY_USD:,.0f}."
    )
    log_role_decision(
        conn,
        cycle_id,
        "SCOUT",
        verdict,
        summary,
        symbol=selected[0]["symbol"] if selected else None,
        token_mint=selected[0]["token_mint"] if selected else None,
        details={"total_scanned": len(raw_by_mint), "shortlisted": len(selected), "rejected": rejected_counts, "new_pools": len(new_pool_mints)},
    )
    log_activity(conn, cycle_id, "SCOUT", "info", summary)
    return selected
