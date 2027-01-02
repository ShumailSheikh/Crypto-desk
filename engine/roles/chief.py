"""CHIEF role: synthesizes SCOUT, RUG, WHALE, SIGNAL, and RISK into a final trade decision."""
import sqlite3
from typing import Any, Optional

from ..db import log_activity, log_role_decision
from ..learning import entry_block_reason


def run_chief_decision(
    conn: sqlite3.Connection,
    cycle_id: str,
    evaluated: list[dict[str, Any]],
    risk_result: dict[str, Any],
) -> Optional[dict[str, Any]]:
    if risk_result["veto"]:
        summary = f"HOLD — RISK veto active ({risk_result['reason']}). No new entries this cycle."
        log_role_decision(conn, cycle_id, "CHIEF", "HOLD", summary)
        log_activity(conn, cycle_id, "CHIEF", "veto", summary)
        return None

    qualified: list[dict[str, Any]] = []
    for item in evaluated:
        if not item["rug"]["passed"]:
            continue
        if item["whale"]["dumping"]:
            continue
        if item["signal"]["action"] != "BUY":
            continue
        mint = item["pool"].get("token_mint") or ""
        symbol = item["pool"].get("symbol") or mint[:6]
        if entry_block_reason(conn, mint, symbol):
            continue
        combined = item["signal"]["score"] + item["whale"]["score_bonus"]
        item["combined_score"] = combined
        qualified.append(item)

    if not qualified:
        if not evaluated:
            summary = "HOLD — SCOUT found no eligible pools meeting universe filters."
        else:
            syms = ", ".join(x["pool"]["symbol"] for x in evaluated)
            summary = f"HOLD — Evaluated {len(evaluated)} pool(s) ({syms}); none cleared RUG + WHALE + SIGNAL gates."
        log_role_decision(conn, cycle_id, "CHIEF", "HOLD", summary)
        log_activity(conn, cycle_id, "CHIEF", "info", summary)
        return None

    qualified.sort(key=lambda x: (x["combined_score"], x["pool"]["liquidity_usd"]), reverse=True)
    winner = qualified[0]
    sym = winner["pool"]["symbol"]
    mint = winner["pool"]["token_mint"]
    usd = risk_result["approved_usd"]

    summary = (
        f"EXECUTE {sym} (${usd:.2f} sim) — combined score {winner['combined_score']}, "
        f"RUG PASS (score {winner['rug']['metrics'].get('score_normalised')}), "
        f"WHALE {winner['whale']['verdict']}, SIGNAL {winner['signal']['score']}/100."
    )
    log_role_decision(
        conn,
        cycle_id,
        "CHIEF",
        "EXECUTE",
        summary,
        symbol=sym,
        token_mint=mint,
        details={"approved_usd": usd, "combined_score": winner["combined_score"]},
    )
    log_activity(conn, cycle_id, "CHIEF", "action", summary)
    return winner
