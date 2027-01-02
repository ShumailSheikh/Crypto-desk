"""SNIPER role: simulates paper entry with realistic DEX fee, network fee, and slippage."""
import sqlite3
from typing import Any, Optional

from ..config import (
    BASE_SLIPPAGE_BPS,
    DEX_FEE_BPS,
    MAX_POSITION_PCT,
    NETWORK_FEE_USD,
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
)
from ..db import current_epoch, log_activity, log_role_decision, utc_now_iso
from ..learning import entry_block_reason, log_block, record_entry
from .risk import compute_portfolio_state


def calc_slippage_bps(order_usd: float, liquidity_usd: float) -> float:
    impact_bps = (order_usd / max(liquidity_usd, 1.0)) * 10_000.0 * 1.5
    return round(min(max(BASE_SLIPPAGE_BPS, impact_bps), 300.0), 1)


def execute_paper_entry(
    conn: sqlite3.Connection,
    cycle_id: str,
    winner: dict[str, Any],
    order_usd: float,
) -> Optional[dict[str, Any]]:
    pool = winner["pool"]
    sym = pool["symbol"]
    mint = pool["token_mint"]
    block = entry_block_reason(conn, mint, sym)
    if block:
        log_block(conn, cycle_id, block)
        log_role_decision(conn, cycle_id, "SNIPER", "SKIP", block, symbol=sym, token_mint=mint)
        return None
    state = compute_portfolio_state(conn)
    token_cap = round(float(state["equity_usd"]) * MAX_POSITION_PCT, 2)
    if order_usd > token_cap + 0.01:
        reason = f"Skip {sym}: ${order_usd:.2f} exceeds the {MAX_POSITION_PCT*100:.0f}% token cap ${token_cap:.2f}"
        log_block(conn, cycle_id, reason)
        log_role_decision(conn, cycle_id, "SNIPER", "SKIP", reason, symbol=sym, token_mint=mint)
        return None
    market_price = float(pool["price_usd"])
    liquidity_usd = float(pool["liquidity_usd"])

    slippage_bps = calc_slippage_bps(order_usd, liquidity_usd)
    dex_fee_usd = round(order_usd * (DEX_FEE_BPS / 10_000.0), 4)
    total_fee_usd = round(dex_fee_usd + NETWORK_FEE_USD, 4)
    net_deploy_usd = max(order_usd - total_fee_usd, 0.01)

    fill_price = market_price * (1.0 + slippage_bps / 10_000.0)
    quantity = net_deploy_usd / fill_price

    stop_loss_price = fill_price * (1.0 - STOP_LOSS_PCT)
    take_profit_price = fill_price * (1.0 + TAKE_PROFIT_PCT)
    now = utc_now_iso()

    rationale = (
        f"RUG score {winner['rug']['metrics'].get('score_normalised')}/100, "
        f"WHALE {winner['whale']['verdict']}, SIGNAL {winner['signal']['score']}/100 "
        f"({winner['signal'].get('reason', '')})"
    )

    cur = conn.execute(
        """
        INSERT INTO positions (
            status, token_mint, pool_address, symbol, pool_name,
            opened_at, last_checked_at,
            entry_market_price, entry_fill_price, quantity, cost_usd,
            entry_fee_usd, entry_slippage_bps,
            current_price, peak_price, stop_loss_price, take_profit_price,
            trailing_active, trailing_stop_price, entry_rationale, epoch
        ) VALUES (
            'OPEN', ?, ?, ?, ?,
            ?, ?,
            ?, ?, ?, ?,
            ?, ?,
            ?, ?, ?, ?,
            0, NULL, ?, ?
        )
        """,
        (
            mint,
            pool["pool_address"],
            sym,
            pool["pool_name"],
            now,
            now,
            market_price,
            fill_price,
            quantity,
            order_usd,
            total_fee_usd,
            slippage_bps,
            market_price,
            fill_price,
            stop_loss_price,
            take_profit_price,
            rationale,
            current_epoch(conn),
        ),
    )
    pos_id = cur.lastrowid
    record_entry(conn, int(pos_id), pool, winner.get("signal") or {})

    conn.execute(
        """
        UPDATE account
        SET cash_usd = cash_usd - ?, total_fees_usd = total_fees_usd + ?, updated_at = ?
        WHERE id = 1
        """,
        (order_usd, total_fee_usd, now),
    )

    summary = (
        f"BUY {sym} (${order_usd:.2f} sim) @ ${fill_price:.6g} "
        f"(slippage {slippage_bps:.0f} bps, fee ${total_fee_usd:.2f}) | "
        f"SL ${stop_loss_price:.6g} (-{STOP_LOSS_PCT*100:.0f}%), TP ${take_profit_price:.6g} (+{TAKE_PROFIT_PCT*100:.0f}%)."
    )
    log_role_decision(
        conn,
        cycle_id,
        "SNIPER",
        "FILLED",
        summary,
        symbol=sym,
        token_mint=mint,
        details={
            "position_id": pos_id,
            "order_usd": order_usd,
            "fill_price": fill_price,
            "slippage_bps": slippage_bps,
            "fee_usd": total_fee_usd,
        },
    )
    log_activity(conn, cycle_id, "SNIPER", "action", summary)
    return {"position_id": pos_id, "symbol": sym, "fill_price": fill_price, "order_usd": order_usd}
