#!/usr/bin/env python3
"""Run one idempotent, non-interactive Solana paper-trading desk cycle."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from engine.config import DB_PATH, LOCK_PATH, SNAPSHOT_PATH, STATE_DIR
from engine.db import get_conn, init_db, log_activity, utc_now_iso
from engine.market_data import market_stats, reset_cycle_market_state
from engine.persist import StateError, require_valid_state
from engine.roles.chief import run_chief_decision
from engine.roles.exit import run_exit_checks
from engine.roles.journal import write_journal_and_snapshot
from engine.roles.risk import run_risk_check
from engine.roles.rug import run_rug_check
from engine.roles.scout import run_scout
from engine.roles.signal import run_signal_check
from engine.roles.smart_money import empty_smart_money, rpc_stats, run_smart_money
from engine.roles.sniper import execute_paper_entry
from engine.roles.whale import run_whale_check

log = logging.getLogger("paper_desk")


def run_once() -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists():
        raise StateError(
            f"{DB_PATH} is missing. Restore the saved account first; refusing to create a fresh $100 book."
        )
    require_valid_state(DB_PATH)
    reset_cycle_market_state()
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

            # 1. EXIT checks first on all open positions (using candles since last check)
            closed_events = run_exit_checks(conn, cycle_id)
            conn.commit()

            # 2. SCOUT candidate pools
            candidates = run_scout(conn, cycle_id)
            conn.commit()

            # 3. Screen each candidate through RUG -> WHALE -> SIGNAL
            evaluated = []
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

            # 4. RISK portfolio check (hard veto)
            risk_result = run_risk_check(conn, cycle_id)
            conn.commit()

            # 5. CHIEF final decision
            winner = run_chief_decision(conn, cycle_id, evaluated, risk_result)
            conn.commit()

            # 6. SNIPER simulated entry if approved
            entry_event = None
            if winner is not None:
                entry_event = execute_paper_entry(conn, cycle_id, winner, risk_result["approved_usd"])
                conn.commit()

            # 7. SMART MONEY flags only. A scan failure must not stop the trading cycle.
            try:
                smart_money = run_smart_money(conn, cycle_id)
            except Exception as exc:
                log.warning("Smart-money role failed: %s", exc)
                log_activity(conn, cycle_id, "SMART_MONEY", "warn", f"Smart-money scan skipped: {exc}")
                smart_money = empty_smart_money()
            conn.commit()

            # 8. JOURNAL equity & dashboard snapshot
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
            log.info(
                "Market data: gt_calls=%s dexscreener_calls=%s rugcheck_calls=%s "
                "cache_hits=%s http_429=%s failures=%s waits=%s",
                stats["gt_calls"],
                stats.get("dexscreener_calls", 0),
                stats.get("rugcheck_calls", 0),
                stats["gt_cache_hits"],
                stats.get("http_429", 0),
                stats["failures"],
                stats["waits"],
            )
            rpc = rpc_stats()
            log.info(
                "Smart money RPC: calls=%s waits=%s failures=%s",
                rpc["calls"],
                rpc["waits"],
                rpc["failures"],
            )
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
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        snapshot = run_once()
    except StateError as exc:
        print(f"STATE ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if args.json:
        print(json.dumps(snapshot, indent=2))
    else:
        acct = snapshot["account"]
        focus = snapshot["focusedToken"]
        size_bytes = SNAPSHOT_PATH.stat().st_size if SNAPSHOT_PATH.exists() else 0
        print(
            f"[OK] {snapshot['cycleId']} ({snapshot['updatedAtCt']}) | "
            f"Equity: ${acct['equityUsd']:.2f} (ROI {acct['roiPct']:+.2f}%) | "
            f"Cash: ${acct['cashUsd']:.2f} | Open: {acct['openCount']} | Closed: {acct['closedCount']} | "
            f"Focus: {focus['symbol']} ({focus['priceFmt']}) | Snapshot: {size_bytes} bytes"
        )


if __name__ == "__main__":
    main()
