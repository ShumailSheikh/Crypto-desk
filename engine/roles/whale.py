"""WHALE role: analyzes large-buy and large-sell trade flow on the pool."""
import sqlite3
from typing import Any

from ..config import WHALE_DUMP_MIN_SELL_USD, WHALE_DUMP_RATIO, WHALE_MIN_TRADE_USD
from ..db import log_activity, log_role_decision
from ..market_data import fetch_gt_trades


def run_whale_check(conn: sqlite3.Connection, cycle_id: str, pool: dict[str, Any]) -> dict[str, Any]:
    symbol = pool["symbol"]
    mint = pool["token_mint"]
    trades = fetch_gt_trades(pool["pool_address"], min_usd=0.0)
    # GeckoTerminal's kind is relative to the pool's base token. If the desk's token is the
    # pool's quote token, flip the side so buys/sells describe the token we would hold.
    base_mint = pool.get("base_mint") or mint
    if base_mint and mint and base_mint != mint:
        for t in trades:
            t["kind"] = "sell" if t["kind"] == "buy" else ("buy" if t["kind"] == "sell" else t["kind"])
    elif mint:
        for t in trades:
            if t.get("to_token") == mint:
                t["kind"] = "buy"
            elif t.get("from_token") == mint:
                t["kind"] = "sell"

    whale_buys = [t for t in trades if t["kind"] == "buy" and t["volume_usd"] >= WHALE_MIN_TRADE_USD]
    whale_sells = [t for t in trades if t["kind"] == "sell" and t["volume_usd"] >= WHALE_MIN_TRADE_USD]

    buy_usd = round(sum(t["volume_usd"] for t in whale_buys), 2)
    sell_usd = round(sum(t["volume_usd"] for t in whale_sells), 2)
    net_usd = round(buy_usd - sell_usd, 2)
    largest_buy = round(max((t["volume_usd"] for t in whale_buys), default=0.0), 2)
    largest_sell = round(max((t["volume_usd"] for t in whale_sells), default=0.0), 2)

    dumping = sell_usd >= WHALE_DUMP_MIN_SELL_USD and sell_usd > max(buy_usd, 1.0) * WHALE_DUMP_RATIO
    if dumping:
        verdict = "DUMPING"
        score_bonus = -20
    elif buy_usd >= WHALE_MIN_TRADE_USD and net_usd > 0:
        verdict = "ACCUMULATING"
        score_bonus = 12
    else:
        verdict = "NEUTRAL"
        score_bonus = 0

    summary = (
        f"{symbol}: {verdict} — {len(whale_buys)} whale buys (${buy_usd:,.0f}) vs "
        f"{len(whale_sells)} whale sells (${sell_usd:,.0f}), net ${net_usd:+,.0f} (threshold >= ${WHALE_MIN_TRADE_USD:,.0f})."
    )
    details = {
        "whale_buys": len(whale_buys),
        "whale_sells": len(whale_sells),
        "buy_usd": buy_usd,
        "sell_usd": sell_usd,
        "net_usd": net_usd,
        "largest_buy_usd": largest_buy,
        "largest_sell_usd": largest_sell,
        "score_bonus": score_bonus,
    }
    log_role_decision(conn, cycle_id, "WHALE", verdict, summary, symbol=symbol, token_mint=mint, details=details)
    log_activity(conn, cycle_id, "WHALE", "warn" if dumping else "info", summary)
    return {
        "verdict": verdict,
        "dumping": dumping,
        "score_bonus": score_bonus,
        "details": details,
        "recent_trades": trades[:20],
    }
