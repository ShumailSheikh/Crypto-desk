"""JOURNAL role: records equity curve and builds the compact dashboard snapshot JSON."""
import json
import sqlite3
from typing import Any, Optional

from ..config import SNAPSHOT_PATH, STATE_DIR
from ..db import current_epoch, format_ct, log_role_decision, utc_now_iso
from ..market_data import fetch_gt_ohlcv_15m, fetch_gt_pool, fetch_gt_trades
from ..missed_movers import missed_movers_for_snapshot
from .risk import compute_portfolio_state

ROLE_ORDER = ["SCOUT", "RUG", "WHALE", "SIGNAL", "RISK", "CHIEF", "SNIPER", "EXIT", "SMART_MONEY", "JOURNAL"]


def _fmt_price(p: float) -> str:
    if p <= 0:
        return "$0"
    if p >= 1.0:
        return f"${p:,.4f}"
    if p >= 0.01:
        return f"${p:.5f}"
    if p >= 0.0001:
        return f"${p:.6f}"
    return f"${p:.8f}"


def write_journal_and_snapshot(
    conn: sqlite3.Connection,
    cycle_id: str,
    evaluated: list[dict[str, Any]],
    smart_money: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    now_iso = utc_now_iso()
    state = compute_portfolio_state(conn)

    # Record equity curve point
    conn.execute(
        """
        INSERT INTO equity_history (
            cycle_id, recorded_at, equity_usd, cash_usd,
            unrealized_pnl_usd, realized_pnl_usd, open_positions, epoch
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cycle_id,
            now_iso,
            round(state["equity_usd"], 4),
            round(state["cash_usd"], 4),
            round(state["unrealized_pnl_usd"], 4),
            round(state["realized_pnl_usd"], 4),
            state["open_count"],
            current_epoch(conn),
        ),
    )

    total_pnl = state["equity_usd"] - state["starting_balance_usd"]
    roi_pct = (total_pnl / state["starting_balance_usd"] * 100.0) if state["starting_balance_usd"] > 0 else 0.0

    epoch = current_epoch(conn)
    closed_rows = conn.execute(
        "SELECT * FROM positions WHERE status = 'CLOSED' AND epoch = ? ORDER BY id DESC LIMIT 20",
        (epoch,),
    ).fetchall()
    all_closed = conn.execute(
        "SELECT realized_pnl_usd FROM positions WHERE status = 'CLOSED' AND epoch = ?",
        (epoch,),
    ).fetchall()
    wins = sum(1 for r in all_closed if float(r["realized_pnl_usd"] or 0.0) > 0)
    total_closed = len(all_closed)
    win_rate_pct = round((wins / total_closed * 100.0), 1) if total_closed > 0 else 0.0

    journal_summary = (
        f"Snapshot saved — equity ${state['equity_usd']:.2f} (ROI {roi_pct:+.2f}%), "
        f"open {state['open_count']}, closed {total_closed}."
    )
    log_role_decision(conn, cycle_id, "JOURNAL", "LOGGED", journal_summary)

    # Open positions
    open_rows = conn.execute(
        "SELECT * FROM positions WHERE status = 'OPEN' AND epoch = ? ORDER BY id DESC",
        (epoch,),
    ).fetchall()
    open_positions = []
    for r in open_rows:
        qty = float(r["quantity"])
        cur_p = float(r["current_price"])
        cost = float(r["cost_usd"])
        val = qty * cur_p
        upnl = val - cost
        upnl_pct = (upnl / cost * 100.0) if cost > 0 else 0.0
        open_positions.append({
            "id": int(r["id"]),
            "symbol": r["symbol"],
            "poolName": r["pool_name"],
            "openedAtCt": format_ct(r["opened_at"]),
            "entryPrice": round(float(r["entry_fill_price"]), 10),
            "entryPriceFmt": _fmt_price(float(r["entry_fill_price"])),
            "currentPrice": round(cur_p, 10),
            "currentPriceFmt": _fmt_price(cur_p),
            "costUsd": round(cost, 2),
            "valueUsd": round(val, 2),
            "unrealizedPnlUsd": round(upnl, 2),
            "unrealizedPnlPct": round(upnl_pct, 2),
            "stopLossFmt": _fmt_price(float(r["stop_loss_price"])),
            "takeProfitFmt": _fmt_price(float(r["take_profit_price"])),
            "trailingActive": bool(r["trailing_active"]),
            "trailingStopFmt": _fmt_price(float(r["trailing_stop_price"])) if r["trailing_stop_price"] else "",
            "rationale": r["entry_rationale"] or "",
        })

    # Closed trades
    closed_trades = []
    for r in closed_rows:
        closed_trades.append({
            "id": int(r["id"]),
            "symbol": r["symbol"],
            "openedAtCt": format_ct(r["opened_at"]),
            "closedAtCt": format_ct(r["closed_at"]),
            "entryPriceFmt": _fmt_price(float(r["entry_fill_price"])),
            "exitPriceFmt": _fmt_price(float(r["exit_fill_price"] or 0.0)),
            "costUsd": round(float(r["cost_usd"]), 2),
            "proceedsUsd": round(float(r["proceeds_usd"] or 0.0), 2),
            "pnlUsd": round(float(r["realized_pnl_usd"] or 0.0), 2),
            "pnlPct": round(float(r["realized_pnl_pct"] or 0.0), 2),
            "exitReason": r["exit_reason"] or "",
        })

    # Determine focused token: newest open position, else highest-scoring evaluated candidate, else top trending
    focus_pool: Optional[dict[str, Any]] = None
    focus_candles: list[dict[str, Any]] = []
    focus_trades: list[dict[str, Any]] = []
    focus_status = "Watching"

    if open_rows:
        top_open = open_rows[0]
        focus_status = "Open paper position"
        focus_pool = fetch_gt_pool(top_open["pool_address"]) or {
            "symbol": top_open["symbol"],
            "pool_name": top_open["pool_name"],
            "pool_address": top_open["pool_address"],
            "token_mint": top_open["token_mint"],
            "price_usd": float(top_open["current_price"]),
            "liquidity_usd": 0.0,
            "volume_h24_usd": 0.0,
            "change_h1_pct": 0.0,
            "change_h24_pct": 0.0,
        }
        focus_candles = fetch_gt_ohlcv_15m(top_open["pool_address"], limit=32)
        focus_trades = fetch_gt_trades(top_open["pool_address"], min_usd=0.0)[:15]
    elif evaluated:
        best = max(evaluated, key=lambda x: (1 if x["rug"]["passed"] else 0, x["signal"]["score"], x["pool"]["volume_h1_usd"]))
        focus_pool = best["pool"]
        focus_status = "Top screened candidate"
        focus_candles = best["signal"].get("candles") or fetch_gt_ohlcv_15m(focus_pool["pool_address"], limit=32)
        focus_trades = (best["whale"].get("recent_trades") or [])[:15]

    focused_token = {
        "symbol": focus_pool["symbol"] if focus_pool else "NONE",
        "poolName": focus_pool["pool_name"] if focus_pool else "No pool selected",
        "status": focus_status,
        "priceUsd": round(float(focus_pool["price_usd"]), 10) if focus_pool else 0.0,
        "priceFmt": _fmt_price(float(focus_pool["price_usd"])) if focus_pool else "$0",
        "liquidityUsd": round(float(focus_pool.get("liquidity_usd", 0.0)), 0) if focus_pool else 0.0,
        "volume24hUsd": round(float(focus_pool.get("volume_h24_usd", 0.0)), 0) if focus_pool else 0.0,
        "change1hPct": round(float(focus_pool.get("change_h1_pct", 0.0)), 2) if focus_pool else 0.0,
        "change24hPct": round(float(focus_pool.get("change_h24_pct", 0.0)), 2) if focus_pool else 0.0,
        "timeframe": "15m",
        "candles": [
            {
                "t": format_ct(c["ts"], short=True),
                "o": round(c["o"], 10),
                "h": round(c["h"], 10),
                "l": round(c["l"], 10),
                "c": round(c["c"], 10),
                "v": round(c["v"], 2),
            }
            for c in focus_candles[-32:]
        ],
        "recentTrades": [
            {
                "timeCt": format_ct(t["timestamp"], short=True),
                "side": t["kind"].upper(),
                "priceFmt": _fmt_price(t["price_usd"]),
                "usd": round(t["volume_usd"], 2),
                "wallet": (t["wallet"][:4] + ".." + t["wallet"][-4:]) if len(t["wallet"]) >= 8 else t["wallet"],
            }
            for t in focus_trades[:12]
        ],
    }

    # Latest decision per role (for RUG/WHALE/SIGNAL, prefer focused token in current cycle if present)
    focus_mint = focus_pool["token_mint"] if focus_pool else ""
    roles_out = []
    for role_name in ROLE_ORDER:
        row = None
        if role_name in ("RUG", "WHALE", "SIGNAL") and focus_mint:
            row = conn.execute(
                "SELECT * FROM role_decisions WHERE role = ? AND token_mint = ? ORDER BY id DESC LIMIT 1",
                (role_name, focus_mint),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM role_decisions WHERE role = ? ORDER BY id DESC LIMIT 1",
                (role_name,),
            ).fetchone()
        if row:
            roles_out.append({
                "role": role_name,
                "verdict": row["verdict"],
                "symbol": row["symbol"] or "",
                "summary": row["summary"],
                "timeCt": format_ct(row["created_at"], short=True),
            })
        else:
            roles_out.append({
                "role": role_name,
                "verdict": "IDLE",
                "symbol": "",
                "summary": "Waiting for first trigger.",
                "timeCt": format_ct(now_iso, short=True),
            })

    # Equity curve (last 40 points)
    eq_rows = conn.execute(
        "SELECT recorded_at, equity_usd, cash_usd FROM equity_history WHERE epoch = ? ORDER BY id DESC LIMIT 40",
        (epoch,),
    ).fetchall()
    eq_rows = list(reversed(eq_rows))
    equity_curve = [
        {
            "label": format_ct(r["recorded_at"], short=True),
            "equity": round(float(r["equity_usd"]), 2),
            "cash": round(float(r["cash_usd"]), 2),
        }
        for r in eq_rows
    ]

    # Activity log (last 20 entries)
    act_rows = conn.execute(
        "SELECT role, level, message, created_at FROM activity_log ORDER BY id DESC LIMIT 20"
    ).fetchall()
    activity_log = [
        {
            "timeCt": format_ct(r["created_at"], short=True),
            "role": r["role"],
            "level": r["level"],
            "message": r["message"],
        }
        for r in act_rows
    ]

    cycle_count = int(conn.execute("SELECT COUNT(*) FROM cycle_runs").fetchone()[0])

    snapshot = {
        "mode": "PAPER TRADING (SIMULATED USD ONLY)",
        "cycleId": cycle_id,
        "cycleCount": cycle_count,
        "updatedAtCt": format_ct(now_iso),
        "account": {
            "startingUsd": round(state["starting_balance_usd"], 2),
            "epoch": epoch,
            "equityUsd": round(state["equity_usd"], 2),
            "cashUsd": round(state["cash_usd"], 2),
            "openValueUsd": round(state["open_value_usd"], 2),
            "totalPnlUsd": round(total_pnl, 2),
            "roiPct": round(roi_pct, 2),
            "realizedPnlUsd": round(state["realized_pnl_usd"], 2),
            "unrealizedPnlUsd": round(state["unrealized_pnl_usd"], 2),
            "dailyPnlUsd": round(state["daily_pnl_usd"], 2),
            "dailyPnlPct": round(state["daily_pnl_pct"] * 100.0, 2),
            "totalFeesUsd": round(state["total_fees_usd"], 2),
            "openCount": state["open_count"],
            "closedCount": total_closed,
            "winRatePct": win_rate_pct,
        },
        "focusedToken": focused_token,
        "openPositions": open_positions,
        "closedTrades": closed_trades,
        "roles": roles_out,
        "equityCurve": equity_curve,
        "activityLog": activity_log,
        "candleHealth": [
            {
                "symbol": item["pool"].get("symbol") or "",
                "bars": len(item["signal"].get("candles") or []),
                "aggregate": int(item["signal"].get("aggregate") or 0),
                "source": item["signal"].get("source") or "",
                "httpStatus": int(item["signal"].get("httpStatus") or 0),
            }
            for item in evaluated[:10]
        ],
        "missedMovers": missed_movers_for_snapshot(conn),
        "smartMoney": smart_money or {
            "updatedAtCt": format_ct(now_iso),
            "walletsTracked": 0,
            "walletsCheckedThisCycle": 0,
            "flags": [],
            "recentBuys": [],
        },
    }

    snapshot = stabilize_snapshot(snapshot)

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = SNAPSHOT_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(snapshot, separators=(",", ":")), encoding="utf-8")
    tmp_path.replace(SNAPSHOT_PATH)
    return snapshot


SNAPSHOT_MAX_BYTES = 48_000  # keep well under the 65,536-byte Page data limit
_TEXT_LIMITS = {"summary": 220, "message": 220, "rationale": 200, "poolName": 60}


def _no_nulls(obj: Any, key: str = "") -> Any:
    """Replace None so no field ever changes JSON kind to null, and clip long text."""
    if obj is None:
        return ""
    if isinstance(obj, float) and (obj != obj or obj in (float("inf"), float("-inf"))):
        return 0.0
    if isinstance(obj, dict):
        return {k: _no_nulls(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_no_nulls(v, key) for v in obj]
    if isinstance(obj, str) and key in _TEXT_LIMITS and len(obj) > _TEXT_LIMITS[key]:
        return obj[: _TEXT_LIMITS[key] - 1] + "…"
    return obj


def stabilize_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Keep the snapshot shape stable and its size bounded regardless of how long the desk runs."""
    snap = _no_nulls(snapshot)
    snap["openPositions"] = snap.get("openPositions", [])[:3]
    snap["closedTrades"] = snap.get("closedTrades", [])[:15]
    snap["equityCurve"] = snap.get("equityCurve", [])[-40:]
    snap["activityLog"] = snap.get("activityLog", [])[:20]
    smart = snap.get("smartMoney")
    if isinstance(smart, dict):
        smart["flags"] = smart.get("flags", [])[:8]
        smart["recentBuys"] = smart.get("recentBuys", [])[:12]
    missed = snap.get("missedMovers")
    if isinstance(missed, dict):
        missed["top"] = missed.get("top", [])[:5]
        missed.pop("scanned", None)
    snap["candleHealth"] = snap.get("candleHealth", [])[:10]
    snap["focusedToken"]["candles"] = snap["focusedToken"].get("candles", [])[-32:]
    snap["focusedToken"]["recentTrades"] = snap["focusedToken"].get("recentTrades", [])[:12]
    size = lambda: len(json.dumps(snap, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    # Trim oldest/least important rows first if somehow oversized.
    for key in ("activityLog", "closedTrades", "equityCurve"):
        while size() > SNAPSHOT_MAX_BYTES and len(snap[key]) > 4:
            if key == "activityLog" or key == "closedTrades":
                snap[key] = snap[key][:-1]
            else:
                snap[key] = snap[key][1:]
    while size() > SNAPSHOT_MAX_BYTES and len(snap["focusedToken"]["recentTrades"]) > 0:
        snap["focusedToken"]["recentTrades"] = snap["focusedToken"]["recentTrades"][:-1]
    while size() > SNAPSHOT_MAX_BYTES and len(snap["focusedToken"]["candles"]) > 8:
        snap["focusedToken"]["candles"] = snap["focusedToken"]["candles"][1:]
    smart = snap.get("smartMoney")
    if isinstance(smart, dict):
        while size() > SNAPSHOT_MAX_BYTES and len(smart.get("recentBuys") or []) > 2:
            smart["recentBuys"] = smart["recentBuys"][:-1]
        while size() > SNAPSHOT_MAX_BYTES and len(smart.get("flags") or []) > 1:
            smart["flags"] = smart["flags"][:-1]
    return snap
