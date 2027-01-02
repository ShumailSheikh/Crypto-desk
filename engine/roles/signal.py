"""SIGNAL role: checks momentum, buy-flow ratio, and candle structure."""
import sqlite3
from typing import Any

from ..config import (
    EARLY_MAX_AGE_HOURS,
    HYPE_ACCEL_POINTS,
    HYPE_BOOST_POINTS,
    HYPE_SIGNAL_ENABLED,
    HYPE_TRENDING_POINTS,
    SIGNAL_MAX_1H_CHANGE_PCT,
    SIGNAL_MAX_LAST_BAR_DROP_PCT,
    SIGNAL_MIN_1H_CHANGE_PCT,
    SIGNAL_MIN_BUY_RATIO_1H,
    SIGNAL_MIN_SCORE,
    SMART_BOOST_POINTS,
    SMART_MONEY_ENTRY_BOOST,
)
from ..db import log_activity, log_role_decision
from ..market_data import fetch_gt_ohlcv

# Finer bars for pools that cannot yet have six 15-minute candles.
EARLY_DROP_PCT = {5: -5.0, 1: -3.0}


def _load_candles(pool: dict[str, Any]) -> tuple[list[dict[str, Any]], int, str]:
    """Return candles, aggregate minutes, and a status of ok, unavailable, or short."""
    age_h = float(pool.get("age_hours") or 99.0)
    early = bool(pool.get("early")) or (0 < age_h <= EARLY_MAX_AGE_HOURS)
    address = pool["pool_address"]
    if early:
        plans = ((5, 36), (1, 60))
    else:
        plans = ((15, 36), (5, 36))
    saw_response = False
    last: list[dict[str, Any]] = []
    last_agg = plans[0][0]
    for aggregate, limit in plans:
        candles = fetch_gt_ohlcv(address, aggregate=aggregate, limit=limit, timeframe="minute")
        last_agg = aggregate
        if candles is None:
            continue
        saw_response = True
        last = candles
        if len(candles) >= 6:
            return candles, aggregate, "ok"
    if not saw_response:
        return [], last_agg, "unavailable"
    return last, last_agg, "short"


def run_signal_check(conn: sqlite3.Connection, cycle_id: str, pool: dict[str, Any]) -> dict[str, Any]:
    symbol = pool["symbol"]
    mint = pool["token_mint"]
    candles, aggregate, status = _load_candles(pool)

    buys_1h = pool["buys_h1"]
    sells_1h = pool["sells_h1"]
    total_1h = buys_1h + sells_1h
    buy_ratio_1h = (buys_1h / total_1h) if total_1h > 0 else 0.5
    chg_1h = pool["change_h1_pct"]

    if status != "ok":
        if status == "unavailable":
            summary = f"{symbol}: WAIT — {aggregate}m candles unavailable."
        else:
            summary = f"{symbol}: WAIT — insufficient {aggregate}m candle history ({len(candles)} bars)."
        log_role_decision(
            conn, cycle_id, "SIGNAL", "WAIT", summary, symbol=symbol, token_mint=mint,
            details={"candles": len(candles), "aggregate": aggregate, "status": status},
        )
        log_activity(conn, cycle_id, "SIGNAL", "info", summary)
        return {"action": "WAIT", "score": 0, "candles": candles, "reason": status, "aggregate": aggregate}

    last = candles[-1]
    last_bar_chg = ((last["c"] - last["o"]) / last["o"] * 100.0) if last["o"] > 0 else 0.0
    sma6 = sum(c["c"] for c in candles[-6:]) / 6.0
    above_sma6 = last["c"] >= sma6

    prior_vol = sum(c["v"] for c in candles[-5:-1]) / 4.0
    vol_ratio = (last["v"] / prior_vol) if prior_vol > 0 else 1.0
    drop_limit = EARLY_DROP_PCT.get(aggregate, SIGNAL_MAX_LAST_BAR_DROP_PCT)

    score = 0
    notes: list[str] = [f"{aggregate}m bars"]

    if buy_ratio_1h >= SIGNAL_MIN_BUY_RATIO_1H:
        score += 30
        notes.append(f"1h buy ratio {buy_ratio_1h:.0%}")
    else:
        notes.append(f"weak 1h buy ratio {buy_ratio_1h:.0%}")

    if SIGNAL_MIN_1H_CHANGE_PCT <= chg_1h <= SIGNAL_MAX_1H_CHANGE_PCT:
        score += 25
        notes.append(f"1h mom {chg_1h:+.1f}%")
    elif chg_1h > SIGNAL_MAX_1H_CHANGE_PCT:
        notes.append(f"overextended 1h {chg_1h:+.1f}%")
    else:
        notes.append(f"soft 1h mom {chg_1h:+.1f}%")

    if above_sma6:
        score += 20
        notes.append("above 6-bar SMA")
    else:
        notes.append("below 6-bar SMA")

    if vol_ratio >= 1.1:
        score += 15
        notes.append(f"vol {vol_ratio:.1f}x avg")
    elif vol_ratio >= 0.7:
        score += 8

    if last_bar_chg >= drop_limit:
        score += 10
    else:
        score -= 20
        notes.append(f"sharp {aggregate}m drop {last_bar_chg:+.1f}%")

    if HYPE_SIGNAL_ENABLED:
        if pool.get("dexscreener_boosted"):
            score += HYPE_BOOST_POINTS
            notes.append("DexScreener boost")
        rank = int(pool.get("trending_rank") or 0)
        if 1 <= rank <= 20:
            score += HYPE_TRENDING_POINTS
            notes.append(f"trending #{rank}")
        buys_m15 = int(pool.get("buys_m15") or 0)
        expected = max(1.0, buys_1h / 4.0)
        if buys_m15 >= expected * 1.4 and buys_m15 >= 8:
            score += HYPE_ACCEL_POINTS
            notes.append(f"buy accel {buys_m15} in 15m")

    if SMART_MONEY_ENTRY_BOOST and pool.get("smart_boost"):
        score += SMART_BOOST_POINTS
        notes.append("smart-money boost")

    score = max(0, min(100, score))
    action = "BUY" if (score >= SIGNAL_MIN_SCORE and buy_ratio_1h >= SIGNAL_MIN_BUY_RATIO_1H and last_bar_chg >= drop_limit) else "WAIT"

    summary = f"{symbol}: {action} (score {score}/100) — {', '.join(notes)}."
    details = {
        "score": score,
        "buy_ratio_1h": round(buy_ratio_1h, 3),
        "change_h1_pct": round(chg_1h, 2),
        "last_bar_chg_pct": round(last_bar_chg, 2),
        "above_sma6": above_sma6,
        "vol_ratio": round(vol_ratio, 2),
        "candles": len(candles),
        "aggregate": aggregate,
    }
    log_role_decision(conn, cycle_id, "SIGNAL", action, summary, symbol=symbol, token_mint=mint, details=details)
    log_activity(conn, cycle_id, "SIGNAL", "pass" if action == "BUY" else "info", summary)
    return {"action": action, "score": score, "candles": candles, "details": details, "reason": ", ".join(notes), "aggregate": aggregate}
