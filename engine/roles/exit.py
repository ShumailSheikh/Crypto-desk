"""EXIT role: manages stop-loss, take-profit, trailing stop, and time stop.

Candle rules (fixed Dec 29, 2026):
- Only fully closed candles that START at or after the checkpoint (last_checked_at) and at or
  after opened_at are walked, so price action from before entry or before the last check can
  never trigger an exit.
- Candle size adapts to the gap: 1m for short gaps, 5m / 15m / 1h / 4h for longer ones, and the
  request limit is sized so the lookback covers the whole gap.
- The checkpoint advances to the END of the last consumed candle, so nothing is skipped or
  double counted. The stretch after that (the still-open candle) is covered by the live price.
- The 12h time stop is enforced inside the walk: candles ending after the deadline are not
  processed, and a candle-triggered exit records the candle's end time as closed_at.
- If both candle and price data fail, the checkpoint is left untouched.
- Candles are requested with token=base so they price the same token as the pool price; if the
  candle price and the pool price badly disagree, the candles are ignored for that check.
"""
from datetime import datetime, timezone
import math
import sqlite3
from typing import Any, Optional

from ..config import (
    DEX_FEE_BPS,
    NETWORK_FEE_USD,
    TIME_STOP_HOURS,
    TRAILING_ACTIVATE_PCT,
    TRAILING_DISTANCE_PCT,
)
from ..db import log_activity, log_role_decision, utc_now_iso
from ..learning import record_close
from ..market_data import fetch_gt_ohlcv, fetch_gt_pool, prefetch_gt_pools
from .sniper import calc_slippage_bps

# (timeframe, aggregate, seconds) from finest to coarsest
CANDLE_SIZES = [
    ("minute", 1, 60),
    ("minute", 5, 300),
    ("minute", 15, 900),
    ("hour", 1, 3600),
    ("hour", 4, 14400),
]
MAX_CANDLES_PER_REQUEST = 1000
# Candle close vs pool price ratio outside [1/X, X] means the two disagree badly.
PRICE_DISAGREE_FACTOR = 4.0


def _iso_to_ts(iso_str: str) -> float:
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _ts_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def choose_candle_size(gap_seconds: float) -> tuple[str, int, int]:
    """Finest candle size whose lookback (limit <= 1000) still covers the whole gap."""
    for tf, agg, secs in CANDLE_SIZES:
        if gap_seconds / secs + 3 <= MAX_CANDLES_PER_REQUEST:
            return tf, agg, secs
    return CANDLE_SIZES[-1]


def select_closed_candles(
    candles: list[dict[str, Any]],
    checkpoint_ts: float,
    opened_ts: float,
    now_ts: float,
    deadline_ts: float,
    candle_secs: int,
) -> list[dict[str, Any]]:
    """Fully closed candles starting at/after the checkpoint and entry, ending by the deadline."""
    floor_ts = max(checkpoint_ts, opened_ts)
    out = []
    for c in sorted(candles, key=lambda x: x["ts"]):
        start = float(c["ts"])
        end = start + candle_secs
        if start + 1e-6 < floor_ts:
            continue  # started before the checkpoint or before entry: never use it
        if end > now_ts + 1e-6:
            continue  # still forming
        if end > deadline_ts + 1e-6:
            continue  # ends after the 12h time stop: not processed
        if min(c["o"], c["h"], c["l"], c["c"]) <= 0:
            continue
        out.append(c)
    return out


def candles_disagree_with_price(candles: list[dict[str, Any]], pool_price: float) -> bool:
    if not candles or pool_price <= 0:
        return False
    ref = float(candles[-1]["c"])
    if ref <= 0:
        return True
    ratio = ref / pool_price
    return ratio > PRICE_DISAGREE_FACTOR or ratio < 1.0 / PRICE_DISAGREE_FACTOR


def close_duplicate_open_positions(conn: sqlite3.Connection, cycle_id: str) -> list[dict[str, Any]]:
    """Keep the oldest open position per mint and close newer duplicates at the next live price."""
    from ..db import current_epoch

    rows = conn.execute(
        "SELECT * FROM positions WHERE status = 'OPEN' AND epoch = ? ORDER BY opened_at ASC, id ASC",
        (current_epoch(conn),),
    ).fetchall()
    seen: set[str] = set()
    closed: list[dict[str, Any]] = []
    now_iso = utc_now_iso()
    for pos in rows:
        mint = pos["token_mint"]
        if mint not in seen:
            seen.add(mint)
            continue
        pool = fetch_gt_pool(pos["pool_address"])
        price = float(pool["price_usd"]) if pool and float(pool.get("price_usd") or 0.0) > 0 else 0.0
        if price <= 0:
            log_activity(
                conn,
                cycle_id,
                "EXIT",
                "warn",
                f"Duplicate {pos['symbol']} position {pos['id']} stays open until a live price is available.",
            )
            continue
        liquidity = float(pool.get("liquidity_usd") or 50_000.0)
        qty = float(pos["quantity"])
        cost = float(pos["cost_usd"])
        gross = qty * price
        slip = calc_slippage_bps(gross, liquidity)
        fill = price * (1.0 - slip / 10_000.0)
        dex_fee = round(qty * fill * (DEX_FEE_BPS / 10_000.0), 4)
        exit_fee = round(dex_fee + NETWORK_FEE_USD, 4)
        proceeds = max(round(qty * fill - exit_fee, 4), 0.0)
        pnl = round(proceeds - cost, 4)
        pnl_pct = round((pnl / cost) * 100.0, 2) if cost > 0 else 0.0
        conn.execute(
            """
            UPDATE positions SET
                status = 'CLOSED', last_checked_at = ?, closed_at = ?, current_price = ?,
                exit_market_price = ?, exit_fill_price = ?, exit_fee_usd = ?,
                proceeds_usd = ?, realized_pnl_usd = ?, realized_pnl_pct = ?,
                exit_reason = 'DUPLICATE_POSITION'
            WHERE id = ? AND status = 'OPEN'
            """,
            (now_iso, now_iso, price, price, fill, exit_fee, proceeds, pnl, pnl_pct, pos["id"]),
        )
        conn.execute(
            """
            UPDATE account SET
                cash_usd = cash_usd + ?,
                realized_pnl_usd = realized_pnl_usd + ?,
                total_fees_usd = total_fees_usd + ?,
                updated_at = ?
            WHERE id = 1
            """,
            (proceeds, pnl, exit_fee, now_iso),
        )
        summary = (
            f"SELL {pos['symbol']} (DUPLICATE_POSITION) @ ${fill:.6g} | "
            f"closed newer position {pos['id']}, kept the older open lot. "
            f"proceeds ${proceeds:.2f}, P&L ${pnl:+.2f}."
        )
        log_role_decision(
            conn, cycle_id, "EXIT", "DUPLICATE_POSITION", summary,
            symbol=pos["symbol"], token_mint=mint,
            details={"position_id": pos["id"], "realized_pnl_usd": pnl},
        )
        log_activity(conn, cycle_id, "EXIT", "action", summary)
        record_close(conn, int(pos["id"]), mint, pos["symbol"], pnl, now_iso)
        closed.append({"position_id": pos["id"], "symbol": pos["symbol"], "reason": "DUPLICATE_POSITION", "pnl_usd": pnl})
    return closed


def run_exit_checks(conn: sqlite3.Connection, cycle_id: str, price_only: bool = False) -> list[dict[str, Any]]:
    from ..db import current_epoch

    duplicate_closes = close_duplicate_open_positions(conn, cycle_id)
    open_rows = conn.execute(
        "SELECT * FROM positions WHERE status = 'OPEN' AND epoch = ? ORDER BY id ASC",
        (current_epoch(conn),),
    ).fetchall()
    if not open_rows:
        if duplicate_closes:
            return duplicate_closes
        summary = "No open positions to monitor."
        log_role_decision(conn, cycle_id, "EXIT", "IDLE", summary)
        return []

    prefetch_gt_pools([row["pool_address"] for row in open_rows])

    now_dt = datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    now_iso = now_dt.isoformat()
    closed_events: list[dict[str, Any]] = []

    for pos in open_rows:
        pos_id = pos["id"]
        sym = pos["symbol"]
        mint = pos["token_mint"]
        pool_addr = pos["pool_address"]
        entry_fill = float(pos["entry_fill_price"])
        stop_loss = float(pos["stop_loss_price"])
        take_profit = float(pos["take_profit_price"])
        peak_price = float(pos["peak_price"])
        trailing_active = bool(pos["trailing_active"])
        trailing_stop = float(pos["trailing_stop_price"]) if pos["trailing_stop_price"] is not None else None
        qty = float(pos["quantity"])
        cost_usd = float(pos["cost_usd"])

        opened_ts = _iso_to_ts(pos["opened_at"])
        last_check_ts = _iso_to_ts(pos["last_checked_at"]) if pos["last_checked_at"] else opened_ts
        checkpoint_ts = max(last_check_ts, opened_ts)
        deadline_ts = opened_ts + TIME_STOP_HOURS * 3600.0
        stored_price = float(pos["current_price"])

        pool = fetch_gt_pool(pool_addr)
        pool_ok = bool(pool) and float(pool.get("price_usd") or 0.0) > 0
        pool_price = float(pool["price_usd"]) if pool_ok else 0.0
        liquidity_usd = float(pool["liquidity_usd"]) if pool and pool.get("liquidity_usd") else 50_000.0

        gap = max(0.0, min(now_ts, deadline_ts) - checkpoint_ts)
        tf, agg, candle_secs = choose_candle_size(gap)
        limit = int(min(MAX_CANDLES_PER_REQUEST, max(5, math.ceil((now_ts - checkpoint_ts) / candle_secs) + 3)))
        if price_only:
            # Between full cycles, mark the live pool price and leave candle walking to the next entry cycle.
            candles = []
            candles_ok = True
        else:
            candles = fetch_gt_ohlcv(pool_addr, aggregate=agg, limit=limit, timeframe=tf)
            candles_ok = candles is not None
        notes: list[str] = []

        usable: list[dict[str, Any]] = []
        if candles_ok and candles:
            if pool_ok and candles_disagree_with_price(candles, pool_price):
                notes.append("candle/pool price disagree; candles ignored")
            else:
                usable = select_closed_candles(candles, checkpoint_ts, opened_ts, now_ts, deadline_ts, candle_secs)
        data_failed = (not candles_ok) and (not pool_ok)

        exit_reason: Optional[str] = None
        trigger_price: Optional[float] = None
        exit_ts: Optional[float] = None
        new_checkpoint = checkpoint_ts
        last_close: Optional[float] = None

        for c in usable:
            c_end = float(c["ts"]) + candle_secs
            # 1. Conservative stop check first on candle low
            if c["l"] <= stop_loss:
                exit_reason = "STOP_LOSS"
                trigger_price = min(stop_loss, c["o"]) if c["o"] < stop_loss else stop_loss
            elif trailing_active and trailing_stop is not None and c["l"] <= trailing_stop:
                exit_reason = "TRAILING_STOP"
                trigger_price = min(trailing_stop, c["o"]) if c["o"] < trailing_stop else trailing_stop
            # 2. Take-profit check on candle high
            elif c["h"] >= take_profit:
                exit_reason = "TAKE_PROFIT"
                trigger_price = take_profit
            if exit_reason:
                exit_ts = c_end
                new_checkpoint = c_end
                break

            # 3. Update peak & trailing stop from candle high
            if c["h"] > peak_price:
                peak_price = c["h"]
            if not trailing_active and peak_price >= entry_fill * (1.0 + TRAILING_ACTIVATE_PCT):
                trailing_active = True
            if trailing_active:
                candidate_ts = peak_price * (1.0 - TRAILING_DISTANCE_PCT)
                trailing_stop = max(trailing_stop or 0.0, candidate_ts, stop_loss)
            new_checkpoint = c_end
            last_close = float(c["c"])

        deadline_passed = now_ts >= deadline_ts
        # Live price only stands for "now"; once the deadline has passed it is not used for
        # stop/target checks (those were only valid up to the deadline).
        live_price = pool_price if (pool_ok and not deadline_passed) else 0.0

        if exit_reason is None and live_price > 0:
            if live_price <= stop_loss:
                exit_reason, trigger_price = "STOP_LOSS", live_price
            elif trailing_active and trailing_stop is not None and live_price <= trailing_stop:
                exit_reason, trigger_price = "TRAILING_STOP", live_price
            elif live_price >= take_profit:
                exit_reason, trigger_price = "TAKE_PROFIT", live_price
            else:
                if live_price > peak_price:
                    peak_price = live_price
                if not trailing_active and peak_price >= entry_fill * (1.0 + TRAILING_ACTIVATE_PCT):
                    trailing_active = True
                if trailing_active:
                    candidate_ts = peak_price * (1.0 - TRAILING_DISTANCE_PCT)
                    trailing_stop = max(trailing_stop or 0.0, candidate_ts, stop_loss)
            if exit_reason:
                exit_ts = now_ts

        if exit_reason is None and deadline_passed and not data_failed:
            exit_reason = "TIME_STOP"
            trigger_price = pool_price if pool_ok else (last_close if last_close else stored_price)
            exit_ts = deadline_ts

        if pool_ok:
            mark_price = pool_price
        elif last_close:
            mark_price = last_close
        else:
            mark_price = stored_price

        if exit_reason and trigger_price and trigger_price > 0:
            gross_usd = qty * trigger_price
            slippage_bps = calc_slippage_bps(gross_usd, liquidity_usd)
            fill_price = trigger_price * (1.0 - slippage_bps / 10_000.0)
            gross_after_slip = qty * fill_price
            dex_fee = round(gross_after_slip * (DEX_FEE_BPS / 10_000.0), 4)
            total_exit_fee = round(dex_fee + NETWORK_FEE_USD, 4)
            proceeds_usd = max(round(gross_after_slip - total_exit_fee, 4), 0.0)
            realized_pnl = round(proceeds_usd - cost_usd, 4)
            realized_pct = round((realized_pnl / cost_usd) * 100.0, 2) if cost_usd > 0 else 0.0
            closed_iso = _ts_to_iso(exit_ts if exit_ts is not None else now_ts)

            conn.execute(
                """
                UPDATE positions SET
                    status = 'CLOSED',
                    last_checked_at = ?,
                    closed_at = ?,
                    current_price = ?,
                    peak_price = ?,
                    trailing_active = ?,
                    trailing_stop_price = ?,
                    exit_market_price = ?,
                    exit_fill_price = ?,
                    exit_fee_usd = ?,
                    proceeds_usd = ?,
                    realized_pnl_usd = ?,
                    realized_pnl_pct = ?,
                    exit_reason = ?
                WHERE id = ?
                """,
                (
                    closed_iso,
                    closed_iso,
                    trigger_price,
                    peak_price,
                    1 if trailing_active else 0,
                    trailing_stop,
                    trigger_price,
                    fill_price,
                    total_exit_fee,
                    proceeds_usd,
                    realized_pnl,
                    realized_pct,
                    exit_reason,
                    pos_id,
                ),
            )
            conn.execute(
                """
                UPDATE account SET
                    cash_usd = cash_usd + ?,
                    realized_pnl_usd = realized_pnl_usd + ?,
                    total_fees_usd = total_fees_usd + ?,
                    updated_at = ?
                WHERE id = 1
                """,
                (proceeds_usd, realized_pnl, total_exit_fee, now_iso),
            )
            summary = (
                f"SELL {sym} ({exit_reason}) @ ${fill_price:.6g} | "
                f"proceeds ${proceeds_usd:.2f}, P&L ${realized_pnl:+.2f} ({realized_pct:+.1f}%)."
            )
            log_role_decision(
                conn,
                cycle_id,
                "EXIT",
                exit_reason,
                summary,
                symbol=sym,
                token_mint=mint,
                details={"position_id": pos_id, "realized_pnl_usd": realized_pnl, "realized_pnl_pct": realized_pct,
                         "closed_at": closed_iso},
            )
            log_activity(conn, cycle_id, "EXIT", "action", summary)
            record_close(conn, int(pos_id), mint, sym, realized_pnl, closed_iso)
            closed_events.append({"position_id": pos_id, "symbol": sym, "reason": exit_reason, "pnl_usd": realized_pnl})
            continue

        # Still open. Advance the checkpoint only to the end of the last consumed closed candle,
        # and never when both data sources failed.
        if data_failed:
            checkpoint_iso = pos["last_checked_at"]
            notes.append("candle and price data unavailable; checkpoint unchanged")
        else:
            checkpoint_iso = _ts_to_iso(new_checkpoint) if new_checkpoint > checkpoint_ts else pos["last_checked_at"]
        conn.execute(
            """
            UPDATE positions SET
                last_checked_at = ?,
                current_price = ?,
                peak_price = ?,
                trailing_active = ?,
                trailing_stop_price = ?
            WHERE id = ?
            """,
            (checkpoint_iso, mark_price, peak_price, 1 if trailing_active else 0, trailing_stop, pos_id),
        )
        elapsed_hours = (now_ts - opened_ts) / 3600.0
        unreal_pct = ((mark_price - entry_fill) / entry_fill * 100.0) if entry_fill > 0 else 0.0
        ts_note = f", trail ${trailing_stop:.6g}" if trailing_active and trailing_stop else ""
        note = f" [{'; '.join(notes)}]" if notes else ""
        unit = "m" if tf == "minute" else "h"
        summary = (
            f"HOLD {sym} @ ${mark_price:.6g} ({unreal_pct:+.1f}%) | "
            f"SL ${stop_loss:.6g}, TP ${take_profit:.6g}{ts_note}, age {elapsed_hours:.1f}h/{TIME_STOP_HOURS:.0f}h, "
            f"{len(usable)} closed {agg}{unit} candle(s) checked.{note}"
        )
        log_role_decision(conn, cycle_id, "EXIT", "HOLD", summary, symbol=sym, token_mint=mint)
        log_activity(conn, cycle_id, "EXIT", "warn" if data_failed else "info", summary)

    return duplicate_closes + closed_events
