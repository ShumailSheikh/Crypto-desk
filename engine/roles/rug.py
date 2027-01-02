"""RUG role: fail-closed token safety screen using RugCheck public reports."""
import sqlite3
from typing import Any

from ..config import (
    EARLY_DISCOVERY_ENABLED,
    EARLY_MAX_AGE_HOURS,
    EARLY_MAX_SINGLE_HOLDER_PCT,
    EARLY_MAX_TOP5_HOLDERS_PCT,
    EARLY_MIN_LP_LOCKED_PCT,
    EARLY_MIN_LIQUIDITY_USD,
    MAX_RUGCHECK_SCORE_NORM,
    MAX_SINGLE_HOLDER_PCT,
    MAX_TOP5_HOLDERS_PCT,
    MIN_LIQUIDITY_USD,
)
from ..db import log_activity, log_role_decision
from ..market_data import fetch_rugcheck_report


def run_rug_check(conn: sqlite3.Connection, cycle_id: str, pool: dict[str, Any]) -> dict[str, Any]:
    mint = pool["token_mint"]
    symbol = pool["symbol"]
    pool_addr = pool["pool_address"]
    report = fetch_rugcheck_report(mint)

    if not report or not isinstance(report, dict):
        summary = f"{symbol}: RugCheck data unavailable — skipped (fail-closed)."
        log_role_decision(conn, cycle_id, "RUG", "SKIP", summary, symbol=symbol, token_mint=mint)
        log_activity(conn, cycle_id, "RUG", "warn", summary)
        return {"passed": False, "verdict": "SKIP", "reason": "RugCheck unavailable", "metrics": {}}

    token_info = report.get("token") or {}
    mint_auth = token_info.get("mintAuthority") or report.get("mintAuthority")
    freeze_auth = token_info.get("freezeAuthority") or report.get("freezeAuthority")
    rugged = bool(report.get("rugged"))
    score_norm = report.get("score_normalised")
    if score_norm is None:
        score_norm = 50
    risks = report.get("risks") or []
    danger_risks = [r.get("name", "danger") for r in risks if str(r.get("level", "")).lower() == "danger"]

    # Exclude known AMM/pool/locker accounts when measuring holder concentration
    known_accounts = report.get("knownAccounts") or {}
    market_addrs = {pool_addr}
    for m in report.get("markets") or []:
        if m.get("pubkey"):
            market_addrs.add(m["pubkey"])
        for k in ("base", "quote"):
            lp_addr = (m.get(k) or {}).get("vault") if isinstance(m.get(k), dict) else None
            if lp_addr:
                market_addrs.add(lp_addr)
        # RugCheck market vaults (token accounts holding the pool's reserves)
        for k in ("liquidityA", "liquidityB"):
            if m.get(k):
                market_addrs.add(m[k])

    holders_raw = report.get("topHolders")
    non_pool_holders: list[float] = []
    for h in holders_raw or []:
        addr = h.get("address") or ""
        owner = h.get("owner") or ""
        if addr in market_addrs or owner in market_addrs:
            continue
        ka = known_accounts.get(owner) or known_accounts.get(addr) or {}
        if str(ka.get("type", "")).upper() in {"AMM", "LOCKER", "BURN", "DEX", "CLOB"}:
            continue
        pct = float(h.get("pct") or 0.0)
        non_pool_holders.append(pct)

    non_pool_holders.sort(reverse=True)
    top1_pct = round(non_pool_holders[0], 2) if non_pool_holders else 0.0
    top5_pct = round(sum(non_pool_holders[:5]), 2)

    lp_locked_pct = 0.0
    for m in report.get("markets") or []:
        lp = m.get("lp") or {}
        pct = float(lp.get("lpLockedPct") or 0.0)
        if pct > lp_locked_pct:
            lp_locked_pct = pct
    lp_locked_pct = round(lp_locked_pct, 1)

    age_h = float(pool.get("age_hours") or 0.0)
    early = bool(EARLY_DISCOVERY_ENABLED and (pool.get("early") or (0 < age_h < EARLY_MAX_AGE_HOURS)))
    max_top1 = EARLY_MAX_SINGLE_HOLDER_PCT if early else MAX_SINGLE_HOLDER_PCT
    max_top5 = EARLY_MAX_TOP5_HOLDERS_PCT if early else MAX_TOP5_HOLDERS_PCT
    min_liq = EARLY_MIN_LIQUIDITY_USD if early else MIN_LIQUIDITY_USD

    reasons: list[str] = []
    if rugged:
        reasons.append("flagged as rugged")
    if mint_auth:
        reasons.append("mint authority active")
    if freeze_auth:
        reasons.append("freeze authority active")
    if score_norm > MAX_RUGCHECK_SCORE_NORM:
        reasons.append(f"RugCheck score {score_norm} > {MAX_RUGCHECK_SCORE_NORM}")
    if danger_risks:
        reasons.append(f"danger risk(s): {', '.join(danger_risks[:2])}")
    if top1_pct > max_top1:
        reasons.append(f"top holder {top1_pct:.1f}% > {max_top1:.0f}%")
    if top5_pct > max_top5:
        reasons.append(f"top-5 holders {top5_pct:.1f}% > {max_top5:.0f}%")
    if not holders_raw:
        reasons.append("holder data unavailable")
    if pool["liquidity_usd"] < min_liq:
        reasons.append(f"liquidity ${pool['liquidity_usd']:,.0f} < ${min_liq:,.0f}")
    if early and lp_locked_pct < EARLY_MIN_LP_LOCKED_PCT:
        reasons.append(f"LP locked/burned {lp_locked_pct:.0f}% < {EARLY_MIN_LP_LOCKED_PCT:.0f}%")

    passed = len(reasons) == 0
    verdict = "PASS" if passed else "FAIL"
    metrics = {
        "score_normalised": score_norm,
        "mint_revoked": mint_auth is None,
        "freeze_revoked": freeze_auth is None,
        "top1_holder_pct": top1_pct,
        "top5_holders_pct": top5_pct,
        "lp_locked_pct": lp_locked_pct,
        "danger_risks": danger_risks,
    }
    if passed:
        summary = (
            f"{symbol}: PASS — mint/freeze revoked, score {score_norm}/100, "
            f"top1 {top1_pct:.1f}%, top5 {top5_pct:.1f}%, LP locked {lp_locked_pct:.0f}%."
        )
    else:
        summary = f"{symbol}: FAIL — {'; '.join(reasons)}."

    log_role_decision(conn, cycle_id, "RUG", verdict, summary, symbol=symbol, token_mint=mint, details=metrics)
    log_activity(conn, cycle_id, "RUG", "pass" if passed else "warn", summary)
    return {"passed": passed, "verdict": verdict, "reason": "; ".join(reasons) if reasons else "clean", "metrics": metrics}
