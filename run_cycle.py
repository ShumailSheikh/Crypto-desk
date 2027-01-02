#!/usr/bin/env python3
"""Run one idempotent, non-interactive Solana paper-trading desk cycle."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from engine.config import (
    DB_PATH,
    LOCK_PATH,
    MIN_SMART_BUY_USD,
    SMART_BOOST_WALLETS_2H,
    SMART_BOOST_WALLETS_24H,
    SMART_MONEY_ENTRY_BOOST,
    SNAPSHOT_PATH,
    STATE_DIR,
)
from engine.db import get_conn, init_db, log_activity, utc_now_iso
from engine.market_data import (
    fetch_dexscreener_pools,
    flush_ohlcv_cache,
    market_stats,
    reset_cycle_market_state,
    set_request_priority,
)
from engine.learning import entry_block_reason, log_block
from engine.persist import StateError, require_valid_state
from engine.roles.chief import run_chief_decision
from engine.roles.exit import run_exit_checks
from engine.roles.journal import write_journal_and_snapshot
from engine.roles.risk import run_risk_check
from engine.roles.rug import run_rug_check
from engine.roles.scout import LAST_SCAN, run_scout
from engine.roles.signal import run_signal_check
from engine.roles.smart_money import aggregate_flags, empty_smart_money, rpc_stats, run_smart_money
from engine.roles.sniper import execute_paper_entry
from engine.roles.whale import run_whale_check

log = logging.getLogger("paper_desk")


def _boost_mints(conn) -> set[str]:
    if not SMART_MONEY_ENTRY_BOOST:
        return set()
    rows = conn.execute(
        "SELECT signature, wallet, handle, mint, symbol, usd, bought_at FROM smart_buys"
    ).fetchall()
    buys = [
        {
            "signature": r["signature"],
            "wallet": r["wallet"],
            "handle": r["handle"],
            "mint": r["mint"],
            "symbol": r["symbol"],
            "usd": float(r["usd"] or 0.0),
            "boughtAt": r["bought_at"],
        }
        for r in rows
        if float(r["usd"] or 0.0) >= MIN_SMART_BUY_USD
    ]
    now = time.time()
    flagged = set()
    for flag in aggregate_flags(buys, now_ts=now):
        if int(flag["wallets"]) >= SMART_BOOST_WALLETS_24H:
            flagged.add(flag["mint"])
    recent = []
    cutoff = now - 2 * 3600
    for buy in buys:
        try:
            ts = datetime.fromisoformat(str(buy["boughtAt"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if ts >= cutoff:
            recent.append(buy)
    # Reuse the 24h aggregator on the 2h slice by shifting the window via now_ts already applied.
    wallets_by_mint: dict[str, set[str]] = {}
    for buy in recent:
        wallets_by_mint.setdefault(buy["mint"], set()).add(buy["wallet"])
    for mint, wallets in wallets_by_mint.items():
        if len(wallets) >= SMART_BOOST_WALLETS_2H:
            flagged.add(mint)
    return flagged


def run_exits_only() -> dict:
    """Mark open positions from live pool prices. Used between full entry cycles."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    require_valid_state(DB_PATH)
    reset_cycle_market_state(keep_cache=True)
    set_request_priority(True)
    with open(LOCK_PATH, "w") as lock_fp:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        init_db()
        cycle_id = datetime.now(timezone.utc).strftime("exit-%Y%m%d-%H%M%S")
        conn = get_conn()
        try:
            closed = run_exit_checks(conn, cycle_id, price_only=True)
            conn.commit()
            if closed:
                write_journal_and_snapshot(conn, cycle_id, [], None)
            return {"closed": closed, "cycleId": cycle_id}
        finally:
            conn.close()


def run_once() -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists():
        raise StateError(
            f"{DB_PATH} is missing. Restore the saved account first; refusing to create a fresh book."
        )
    require_valid_state(DB_PATH)
    reset_cycle_market_state()
    started = time.monotonic()
    with open(LOCK_PATH, "w") as lock_fp:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        init_db()
        cycle_id = datetime.now(timezone.utc).strftime("cyc-%Y%m%d-%H%M%S")
        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO cycle_runs (cycle_id, started_at, status) VALUES (?, ?, 'RUNNING')",
                (cycle_id, utc_now_iso()),
            )
            conn.commit()

            set_request_priority(True)
            closed_events = run_exit_checks(conn, cycle_id)
            conn.commit()
            set_request_priority(False)

            candidates = run_scout(conn, cycle_id)
            conn.commit()

            # Boosts use buys already stored from earlier scans so a slow RPC pass cannot
            # consume the entry-cycle HTTP budget. The wallet scan runs after the decision.
            boosts = _boost_mints(conn)
            boost_fired = False
            if boosts:
                for pool in candidates:
                    if pool.get("token_mint") in boosts:
                        pool["smart_boost"] = True
                        boost_fired = True
                known = {p.get("token_mint") for p in candidates}
                extra_mints = []
                for mint in boosts:
                    if mint in known:
                        continue
                    reason = entry_block_reason(conn, mint, mint[:6])
                    if reason:
                        log_block(conn, cycle_id, reason)
                        continue
                    extra_mints.append(mint)
                    if len(extra_mints) >= 3:
                        break
                if extra_mints:
                    for pool in fetch_dexscreener_pools(extra_mints):
                        mint = pool.get("token_mint") or ""
                        reason = entry_block_reason(conn, mint, pool.get("symbol") or mint[:6])
                        if reason or mint in known:
                            if reason:
                                log_block(conn, cycle_id, reason)
                            continue
                        pool["smart_boost"] = True
                        pool["early"] = False
                        candidates.append(pool)
                        known.add(mint)
                        boost_fired = True

            evaluated = []
            set_request_priority(True)
            for pool in candidates:
                try:
                    rug = run_rug_check(conn, cycle_id, pool)
                    whale = run_whale_check(conn, cycle_id, pool)
                    signal = run_signal_check(conn, cycle_id, pool)
                except Exception as exc:
                    log.warning("Skipping %s after screen error: %s", pool.get("symbol"), exc)
                    log_activity(
                        conn,
                        cycle_id,
                        "SCOUT",
                        "warn",
                        f"Skipped {pool.get('symbol') or 'candidate'} after a screen error.",
                    )
                    conn.commit()
                    continue
                evaluated.append({"pool": pool, "rug": rug, "whale": whale, "signal": signal})
                conn.commit()
            set_request_priority(False)

            risk_result = run_risk_check(conn, cycle_id)
            conn.commit()

            winner = run_chief_decision(conn, cycle_id, evaluated, risk_result)
            conn.commit()

            entry_event = None
            if winner is not None:
                entry_event = execute_paper_entry(conn, cycle_id, winner, risk_result["approved_usd"])
                conn.commit()
                if entry_event is None:
                    winner = None

            try:
                smart_money = run_smart_money(conn, cycle_id)
            except Exception as exc:
                log.warning("Smart-money role failed: %s", exc)
                log_activity(conn, cycle_id, "SMART_MONEY", "warn", f"Smart-money scan skipped: {exc}")
                smart_money = empty_smart_money()
            conn.commit()

            flush_ohlcv_cache(conn)
            snapshot = write_journal_and_snapshot(conn, cycle_id, evaluated, smart_money)

            summary_str = (
                f"Cycle {cycle_id}: equity ${snapshot['account']['equityUsd']:.2f}, "
                f"open={snapshot['account']['openCount']}, closed_now={len(closed_events)}, "
                f"entered={entry_event['symbol'] if entry_event else 'none'}."
            )
            conn.execute(
                "UPDATE cycle_runs SET finished_at = ?, status = 'OK', summary = ? WHERE cycle_id = ?",
                (utc_now_iso(), summary_str, cycle_id),
            )
            conn.commit()
            stats = market_stats()
            elapsed = time.monotonic() - started
            log.info(
                "Market data: gt_calls=%s dexscreener_calls=%s rugcheck_calls=%s "
                "cache_hits=%s http_429=%s failures=%s waits=%s elapsed=%.1fs",
                stats["gt_calls"],
                stats.get("dexscreener_calls", 0),
                stats.get("rugcheck_calls", 0),
                stats["gt_cache_hits"],
                stats.get("http_429", 0),
                stats["failures"],
                stats["waits"],
                elapsed,
            )
            rpc = rpc_stats()
            log.info(
                "Smart money RPC: calls=%s waits=%s failures=%s wallets_checked=%s boost_fired=%s "
                "pools=%s new_pools=%s",
                rpc["calls"],
                rpc["waits"],
                rpc["failures"],
                smart_money.get("walletsCheckedThisCycle", 0),
                boost_fired,
                LAST_SCAN.get("pools", 0),
                LAST_SCAN.get("new_pools", 0),
            )
            snapshot["_cycleMetrics"] = {
                "elapsedSec": round(elapsed, 1),
                "market": stats,
                "rpc": rpc,
                "scan": dict(LAST_SCAN),
                "boostFired": boost_fired,
                "walletsChecked": smart_money.get("walletsCheckedThisCycle", 0),
                "walletsTracked": smart_money.get("walletsTracked", 0),
            }
            return snapshot
        except Exception as exc:
            log_activity(conn, cycle_id, "SYSTEM", "warn", f"Cycle error: {exc}")
            conn.execute(
                "UPDATE cycle_runs SET finished_at = ?, status = 'ERROR', summary = ? WHERE cycle_id = ?",
                (utc_now_iso(), str(exc)[:300], cycle_id),
            )
            conn.commit()
            raise
        finally:
            conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one Solana paper-trading desk cycle.")
    parser.add_argument("--json", action="store_true", help="Print the full dashboard snapshot JSON to stdout.")
    parser.add_argument("--exits-only", action="store_true", help="Check open-position exits from live pool prices.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        if args.exits_only:
            result = run_exits_only()
            print(f"[OK] exits closed={len(result['closed'])}")
            return
        snapshot = run_once()
    except StateError as exc:
        print(f"STATE ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if args.json:
        public = {k: v for k, v in snapshot.items() if k != "_cycleMetrics"}
        print(json.dumps(public, indent=2))
    else:
        acct = snapshot["account"]
        focus = snapshot["focusedToken"]
        size_bytes = SNAPSHOT_PATH.stat().st_size if SNAPSHOT_PATH.exists() else 0
        metrics = snapshot.get("_cycleMetrics") or {}
        print(
            f"[OK] {snapshot['cycleId']} ({snapshot['updatedAtCt']}) | "
            f"Equity: ${acct['equityUsd']:.2f} (ROI {acct['roiPct']:+.2f}%) | "
            f"Cash: ${acct['cashUsd']:.2f} | Open: {acct['openCount']} | Closed: {acct['closedCount']} | "
            f"Focus: {focus['symbol']} ({focus['priceFmt']}) | Snapshot: {size_bytes} bytes | "
            f"elapsed {metrics.get('elapsedSec', 0)}s"
        )


if __name__ == "__main__":
    main()
