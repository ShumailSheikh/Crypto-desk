#!/usr/bin/env python3
"""Replay loosened early-entry rules on recent public candles. Paper only.

Counts winners and losers for pools the old 2h / $25k filters would have skipped.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.config import (  # noqa: E402
    EARLY_MIN_AGE_HOURS,
    EARLY_MIN_LIQUIDITY_USD,
    MIN_LIQUIDITY_USD,
    MIN_POOL_AGE_HOURS,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
    TRAILING_ACTIVATE_PCT,
    TRAILING_DISTANCE_PCT,
)
from engine.market_data import (  # noqa: E402
    fetch_gt_new_pools,
    fetch_gt_ohlcv,
    fetch_gt_top_volume_pools,
    fetch_gt_trending_pools,
    market_stats,
    reset_cycle_market_state,
)

SIZE_USD = 50.0
FEE_BPS = 30.0
SLIP_BPS = 25.0
NETWORK = 0.02


def _age_hours(created: str) -> float:
    if not created:
        return -1.0
    dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)


def simulate(candles: list[dict], entry_ts: float) -> dict:
    after = [c for c in candles if c["ts"] >= entry_ts]
    if len(after) < 2:
        return {"pnl": 0.0, "reason": "NO_CANDLES"}
    entry = after[0]["c"] * (1.0 + SLIP_BPS / 10_000.0)
    if entry <= 0:
        return {"pnl": 0.0, "reason": "NO_PRICE"}
    qty = (SIZE_USD - SIZE_USD * FEE_BPS / 10_000.0 - NETWORK) / entry
    stop = entry * (1.0 - STOP_LOSS_PCT)
    target = entry * (1.0 + TAKE_PROFIT_PCT)
    peak = entry
    trailing = False
    trail = None
    exit_px = after[-1]["c"]
    reason = "TIME_STOP"
    deadline = entry_ts + 12 * 3600
    for c in after[1:]:
        if c["ts"] > deadline:
            break
        if c["l"] <= stop and not trailing:
            exit_px, reason = stop, "STOP_LOSS"
            break
        if trailing and trail is not None and c["l"] <= trail:
            exit_px, reason = trail, "TRAILING_STOP"
            break
        if c["h"] >= target:
            exit_px, reason = target, "TAKE_PROFIT"
            break
        if c["h"] > peak:
            peak = c["h"]
        if not trailing and peak >= entry * (1.0 + TRAILING_ACTIVATE_PCT):
            trailing = True
        if trailing:
            trail = max(trail or 0.0, peak * (1.0 - TRAILING_DISTANCE_PCT), stop)
        exit_px = c["c"]
    fill = exit_px * (1.0 - SLIP_BPS / 10_000.0)
    proceeds = qty * fill
    fee = proceeds * FEE_BPS / 10_000.0 + NETWORK
    pnl = proceeds - fee - SIZE_USD
    return {"pnl": round(pnl, 2), "reason": reason}


def main() -> None:
    reset_cycle_market_state()
    pools = []
    for page in (1, 2):
        pools.extend(fetch_gt_trending_pools(page))
        pools.extend(fetch_gt_new_pools(page))
        pools.extend(fetch_gt_top_volume_pools(page))
    by_mint = {}
    for pool in pools:
        mint = pool.get("token_mint") or ""
        if not mint:
            continue
        prev = by_mint.get(mint)
        if prev is None or pool["liquidity_usd"] > prev["liquidity_usd"]:
            by_mint[mint] = pool

    loosened = []
    for pool in by_mint.values():
        age = _age_hours(pool.get("pool_created_at") or "")
        liq = float(pool.get("liquidity_usd") or 0)
        old_ok = age >= MIN_POOL_AGE_HOURS and liq >= MIN_LIQUIDITY_USD
        new_ok = age >= EARLY_MIN_AGE_HOURS and liq >= EARLY_MIN_LIQUIDITY_USD
        if new_ok and not old_ok:
            loosened.append(pool)

    results = []
    for pool in loosened[:12]:
        candles = fetch_gt_ohlcv(pool["pool_address"], aggregate=15, limit=96, timeframe="minute") or []
        if not candles:
            results.append({"symbol": pool["symbol"], "pnl": 0.0, "reason": "NO_CANDLES", "age": round(_age_hours(pool.get("pool_created_at") or ""), 2)})
            continue
        # Enter at the first candle at least 30 minutes after the oldest cached bar's window start,
        # using the candle nearest 24h ago when the series is long enough.
        entry_ts = candles[max(0, len(candles) - 80)]["ts"]
        sim = simulate(candles, entry_ts)
        sim["symbol"] = pool["symbol"]
        sim["age"] = round(_age_hours(pool.get("pool_created_at") or ""), 2)
        sim["liq"] = round(pool["liquidity_usd"], 0)
        sim["gain24h"] = round(float(pool.get("change_h24_pct") or 0), 1)
        results.append(sim)
        time.sleep(0.2)

    wins = [r for r in results if r["pnl"] > 0]
    losses = [r for r in results if r["pnl"] <= 0 and r["reason"] != "NO_CANDLES"]
    report = {
        "scanned": len(by_mint),
        "loosenedCandidates": len(loosened),
        "replayed": len(results),
        "wins": len(wins),
        "losses": len(losses),
        "netUsd": round(sum(r["pnl"] for r in results), 2),
        "rows": results,
        "market": market_stats(),
    }
    Path("/tmp/loosened-backtest.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
