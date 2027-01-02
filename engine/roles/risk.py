"""RISK role: position sizing, exposure caps, and daily loss limit with hard veto."""
import sqlite3
from typing import Any

from ..config import (
    DAILY_LOSS_LIMIT_PCT,
    MAX_OPEN_POSITIONS,
    MAX_POSITION_PCT,
    MIN_POSITION_USD,
)
from ..db import ct_date_str, log_activity, log_role_decision, utc_now_iso


def compute_portfolio_state(conn: sqlite3.Connection) -> dict[str, Any]:
    acct = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
    from ..db import current_epoch

    epoch = current_epoch(conn)
    open_rows = conn.execute(
        "SELECT * FROM positions WHERE status = 'OPEN' AND epoch = ?",
        (epoch,),
    ).fetchall()

    cash_usd = float(acct["cash_usd"])
    open_value_usd = sum(float(r["quantity"]) * float(r["current_price"]) for r in open_rows)
    open_cost_usd = sum(float(r["cost_usd"]) for r in open_rows)
    unrealized_pnl_usd = open_value_usd - open_cost_usd
    equity_usd = cash_usd + open_value_usd

    today_ct = ct_date_str()
    day_start_equity = float(acct["day_start_equity_usd"])
    if acct["day_ct"] != today_ct:
        day_start_equity = equity_usd
        conn.execute(
            "UPDATE account SET day_ct = ?, day_start_equity_usd = ?, updated_at = ? WHERE id = 1",
            (today_ct, day_start_equity, utc_now_iso()),
        )

    daily_pnl_usd = equity_usd - day_start_equity
    daily_pnl_pct = (daily_pnl_usd / day_start_equity) if day_start_equity > 0 else 0.0

    return {
        "starting_balance_usd": float(acct["starting_balance_usd"]),
        "cash_usd": cash_usd,
        "open_value_usd": open_value_usd,
        "unrealized_pnl_usd": unrealized_pnl_usd,
        "realized_pnl_usd": float(acct["realized_pnl_usd"]),
        "total_fees_usd": float(acct["total_fees_usd"]),
        "equity_usd": equity_usd,
        "day_start_equity_usd": day_start_equity,
        "daily_pnl_usd": daily_pnl_usd,
        "daily_pnl_pct": daily_pnl_pct,
        "open_count": len(open_rows),
    }


def run_risk_check(
    conn: sqlite3.Connection,
    cycle_id: str,
    symbol: str | None = None,
    token_mint: str | None = None,
) -> dict[str, Any]:
    state = compute_portfolio_state(conn)
    reasons: list[str] = []

    if state["daily_pnl_pct"] <= -DAILY_LOSS_LIMIT_PCT:
        reasons.append(
            f"daily loss limit hit ({state['daily_pnl_pct']*100:.1f}% <= -{DAILY_LOSS_LIMIT_PCT*100:.0f}%)"
        )
    if state["open_count"] >= MAX_OPEN_POSITIONS:
        reasons.append(f"max open positions reached ({state['open_count']}/{MAX_OPEN_POSITIONS})")

    target_usd = min(state["equity_usd"] * MAX_POSITION_PCT, state["cash_usd"])
    if target_usd < MIN_POSITION_USD:
        reasons.append(f"available size ${target_usd:.2f} below min ${MIN_POSITION_USD:.2f}")

    veto = len(reasons) > 0
    approved_usd = 0.0 if veto else round(target_usd, 2)
    verdict = "VETO" if veto else "APPROVED"
    prefix = f"{symbol}: " if symbol else ""
    if veto:
        summary = f"{prefix}VETO — {'; '.join(reasons)}."
    else:
        summary = (
            f"{prefix}APPROVED — size ${approved_usd:.2f} ({MAX_POSITION_PCT*100:.0f}% cap), "
            f"open {state['open_count']}/{MAX_OPEN_POSITIONS}, daily P&L {state['daily_pnl_pct']*100:+.1f}%."
        )

    log_role_decision(
        conn,
        cycle_id,
        "RISK",
        verdict,
        summary,
        symbol=symbol,
        token_mint=token_mint,
        details={"approved_usd": approved_usd, "veto": veto, "open_count": state["open_count"], "daily_pnl_pct": round(state["daily_pnl_pct"] * 100, 2)},
    )
    log_activity(conn, cycle_id, "RISK", "veto" if veto else "pass", summary)
    return {"veto": veto, "verdict": verdict, "approved_usd": approved_usd, "reason": "; ".join(reasons), "state": state}
