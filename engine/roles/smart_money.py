"""SMART MONEY role: flag tokens bought by several tracked FOMO wallets.

This role never places trades and never changes entry or exit decisions.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

from ..config import BASE_DIR
from ..db import format_ct, log_activity, log_role_decision, utc_now_iso
from ..market_data import fetch_rugcheck_report

log = logging.getLogger("paper_desk.smart_money")

WALLETS_PATH = BASE_DIR / "config" / "smart_wallets.json"
RPC_URLS = (
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
)
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
WSOL_MINT = "So11111111111111111111111111111111111111112"
CASH_MINTS = {USDC_MINT, USDT_MINT, WSOL_MINT}

WALLETS_PER_CYCLE = 5  # legacy 15-minute rotation; fast cycles recompute this
SIGNATURE_LIMIT = 12
TX_PER_WALLET = 3
RPC_CALL_BUDGET = 70
RPC_PAUSE_SEC = 0.35
WINDOW_SEC = 24 * 3600
FLAG_WALLETS = 3
WATCH_WALLETS = 2
MAX_FLAGS = 8
MAX_RECENT_BUYS = 12
MAX_ENRICH = 4

_RPC_STATS = {"calls": 0, "waits": 0, "failures": 0}


def rpc_stats() -> dict[str, int]:
    return dict(_RPC_STATS)


def reset_rpc_stats() -> None:
    _RPC_STATS.update({"calls": 0, "waits": 0, "failures": 0})


def wallets_per_cycle(wallet_count: int) -> int:
    """How many wallets to scan so the full list is covered in about SMART_COVER_MINUTES."""
    try:
        from ..config import ENTRY_CYCLE_SECONDS, FAST_CYCLES_ENABLED, SMART_COVER_MINUTES
    except Exception:
        return WALLETS_PER_CYCLE
    if not FAST_CYCLES_ENABLED or wallet_count <= 0:
        return WALLETS_PER_CYCLE
    cycles = max(1, int(SMART_COVER_MINUTES * 60 / max(ENTRY_CYCLE_SECONDS, 1)))
    return max(1, (wallet_count + cycles - 1) // cycles)


def load_wallets() -> list[dict[str, str]]:
    payload = json.loads(WALLETS_PATH.read_text(encoding="utf-8"))
    wallets = []
    for row in payload.get("wallets") or []:
        handle = str(row.get("handle") or "").strip()
        wallet = str(row.get("wallet") or "").strip()
        if handle and wallet:
            wallets.append({
                "handle": handle,
                "wallet": wallet,
                "source": str(row.get("source") or ""),
            })
    return wallets


def ensure_smart_money_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS smart_wallet_cursor (
            wallet TEXT PRIMARY KEY,
            last_signature TEXT NOT NULL,
            checked_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS smart_buys (
            signature TEXT NOT NULL,
            wallet TEXT NOT NULL,
            handle TEXT NOT NULL,
            mint TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT '',
            usd REAL NOT NULL DEFAULT 0,
            bought_at TEXT NOT NULL,
            PRIMARY KEY (signature, wallet, mint)
        );
        CREATE TABLE IF NOT EXISTS smart_money_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )


def _token_amount(entry: dict[str, Any]) -> float:
    ui = entry.get("uiTokenAmount") or {}
    raw = ui.get("amount")
    decimals = int(ui.get("decimals") or 0)
    if raw is not None and str(raw) != "":
        try:
            return int(raw) / (10 ** decimals)
        except (TypeError, ValueError):
            pass
    try:
        return float(ui.get("uiAmount") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _balances_by_mint(rows: list[dict[str, Any]], wallet: str) -> dict[str, float]:
    totals: dict[str, float] = {}
    for row in rows or []:
        if str(row.get("owner") or "") != wallet:
            continue
        mint = str(row.get("mint") or "")
        if not mint:
            continue
        totals[mint] = totals.get(mint, 0.0) + _token_amount(row)
    return totals


def _account_keys(tx: dict[str, Any]) -> list[str]:
    message = ((tx.get("transaction") or {}).get("message") or {})
    keys = message.get("accountKeys") or []
    out = []
    for key in keys:
        if isinstance(key, dict):
            out.append(str(key.get("pubkey") or ""))
        else:
            out.append(str(key))
    return out


def _fee_payer_spend_sol(tx: dict[str, Any]) -> float:
    """SOL the fee payer spent beyond the network fee."""
    meta = tx.get("meta") or {}
    keys = _account_keys(tx)
    pre = meta.get("preBalances") or []
    post = meta.get("postBalances") or []
    if not keys or not pre or not post:
        return 0.0
    fee_sol = int(meta.get("fee") or 0) / 1_000_000_000
    spent = (int(pre[0]) - int(post[0])) / 1_000_000_000 - fee_sol
    return spent if spent > 0 else 0.0


def _any_cash_decrease(meta: dict[str, Any]) -> bool:
    """True when any account's USDC, USDT, or wrapped SOL balance fell."""
    pre_rows = meta.get("preTokenBalances") or []
    post_rows = meta.get("postTokenBalances") or []
    pre: dict[tuple[str, str], float] = {}
    post: dict[tuple[str, str], float] = {}
    for row in pre_rows:
        mint = str(row.get("mint") or "")
        if mint in CASH_MINTS:
            pre[(str(row.get("owner") or ""), mint)] = _token_amount(row)
    for row in post_rows:
        mint = str(row.get("mint") or "")
        if mint in CASH_MINTS:
            post[(str(row.get("owner") or ""), mint)] = _token_amount(row)
    for key, amount in pre.items():
        if post.get(key, 0.0) < amount - 0.00001:
            return True
    return False


def detect_buys(tx: dict[str, Any], wallet: str, sol_usd: float = 0.0) -> list[dict[str, Any]]:
    """Return token buys: an SPL balance rose while SOL or USDC fell."""
    if not tx or not wallet:
        return []
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []

    pre = _balances_by_mint(meta.get("preTokenBalances") or [], wallet)
    post = _balances_by_mint(meta.get("postTokenBalances") or [], wallet)
    mints = set(pre) | set(post)
    increased = []
    for mint in mints:
        delta = post.get(mint, 0.0) - pre.get(mint, 0.0)
        if mint not in CASH_MINTS and delta > 0:
            increased.append((mint, delta))
    if not increased:
        return []

    usdc_delta = (post.get(USDC_MINT, 0.0) - pre.get(USDC_MINT, 0.0)) + (
        post.get(USDT_MINT, 0.0) - pre.get(USDT_MINT, 0.0)
    )
    keys = _account_keys(tx)
    sol_delta = 0.0
    if wallet in keys:
        idx = keys.index(wallet)
        pre_bal = meta.get("preBalances") or []
        post_bal = meta.get("postBalances") or []
        if idx < len(pre_bal) and idx < len(post_bal):
            sol_delta = (int(post_bal[idx]) - int(pre_bal[idx])) / 1_000_000_000
            fee_sol = int(meta.get("fee") or 0) / 1_000_000_000
            # The fee payer's balance falls by the fee even when nothing was bought.
            if idx == 0:
                sol_delta += fee_sol

    wsol_delta = post.get(WSOL_MINT, 0.0) - pre.get(WSOL_MINT, 0.0)
    spent_usdc = usdc_delta < -0.01
    spent_sol = sol_delta < -0.00001
    spent_wsol = wsol_delta < -0.00001
    payer_spend_sol = _fee_payer_spend_sol(tx)
    other_cash_out = _any_cash_decrease(meta)
    if not (spent_usdc or spent_sol or spent_wsol or payer_spend_sol > 0.00001 or other_cash_out):
        return []

    if spent_usdc:
        spend_usd = abs(usdc_delta)
    elif spent_sol and sol_usd > 0:
        spend_usd = abs(sol_delta) * sol_usd
    elif spent_wsol and sol_usd > 0:
        spend_usd = abs(wsol_delta) * sol_usd
    elif payer_spend_sol > 0 and sol_usd > 0:
        spend_usd = payer_spend_sol * sol_usd
    else:
        spend_usd = 0.0
    share = spend_usd / len(increased)
    block_time = tx.get("blockTime")
    bought_at = (
        datetime.fromtimestamp(int(block_time), tz=timezone.utc).isoformat()
        if block_time
        else utc_now_iso()
    )
    signature = ""
    sigs = ((tx.get("transaction") or {}).get("signatures") or [])
    if sigs:
        signature = str(sigs[0])
    return [
        {
            "signature": signature,
            "mint": mint,
            "tokenDelta": delta,
            "usd": round(share, 2),
            "boughtAt": bought_at,
        }
        for mint, delta in increased
    ]


def aggregate_flags(buys: list[dict[str, Any]], now_ts: Optional[float] = None) -> list[dict[str, Any]]:
    """Group a 24h buy window. 3+ wallets is a flag; 2 wallets is a watch."""
    cutoff = (time.time() if now_ts is None else now_ts) - WINDOW_SEC
    grouped: dict[str, dict[str, Any]] = {}
    for buy in buys:
        bought_at = str(buy.get("boughtAt") or "")
        try:
            ts = datetime.fromisoformat(bought_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if ts < cutoff:
            continue
        mint = str(buy.get("mint") or "")
        wallet = str(buy.get("wallet") or "")
        if not mint or not wallet:
            continue
        slot = grouped.setdefault(
            mint,
            {"mint": mint, "wallets": set(), "handles": set(), "times": [], "usd": 0.0, "symbol": ""},
        )
        slot["wallets"].add(wallet)
        handle = str(buy.get("handle") or "")
        if handle:
            slot["handles"].add(handle)
        slot["times"].append(bought_at)
        slot["usd"] += float(buy.get("usd") or 0.0)
        if buy.get("symbol"):
            slot["symbol"] = str(buy["symbol"])

    flags = []
    for slot in grouped.values():
        count = len(slot["wallets"])
        if count < WATCH_WALLETS:
            continue
        times = sorted(slot["times"])
        flags.append(
            {
                "mint": slot["mint"],
                "symbol": slot["symbol"],
                "wallets": count,
                "handles": sorted(slot["handles"]),
                "firstBuyAt": times[0],
                "lastBuyAt": times[-1],
                "totalUsd": round(slot["usd"], 2),
                "tier": "flag" if count >= FLAG_WALLETS else "watch",
            }
        )
    flags.sort(key=lambda row: (-row["wallets"], row["lastBuyAt"]), reverse=False)
    flags.sort(key=lambda row: (-int(row["wallets"]), row["mint"]))
    return flags


def _rpc(method: str, params: list[Any]) -> Any:
    if _RPC_STATS["calls"] >= RPC_CALL_BUDGET:
        raise RuntimeError("smart-money RPC budget exhausted")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    last_err: Optional[Exception] = None
    for attempt in range(3):
        if _RPC_STATS["calls"] >= RPC_CALL_BUDGET:
            raise RuntimeError("smart-money RPC budget exhausted")
        _RPC_STATS["calls"] += 1
        req = urllib.request.Request(
            RPC_URLS[attempt % len(RPC_URLS)],
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "SolanaPaperDesk/1.0"},
        )
        try:
            time.sleep(RPC_PAUSE_SEC)
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if payload.get("error"):
                raise RuntimeError(str(payload["error"]))
            return payload.get("result")
        except urllib.error.HTTPError as exc:
            last_err = exc
            _RPC_STATS["failures"] += 1
            if exc.code == 429 and attempt < 2:
                wait = 4.0 * (attempt + 1)
                _RPC_STATS["waits"] += 1
                log.warning("Solana RPC 429 on %s; switching endpoint and sleeping %.1fs", method, wait)
                time.sleep(wait)
                continue
            raise
        except Exception as exc:
            last_err = exc
            _RPC_STATS["failures"] += 1
            if attempt < 2:
                _RPC_STATS["waits"] += 1
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"Solana RPC failed: {last_err}")


def _next_wallet_batch(conn: sqlite3.Connection, wallets: list[dict[str, str]]) -> list[dict[str, str]]:
    if not wallets:
        return []
    row = conn.execute("SELECT value FROM smart_money_meta WHERE key = 'wallet_cursor'").fetchone()
    start = int(row["value"]) if row else 0
    start %= len(wallets)
    batch_n = min(wallets_per_cycle(len(wallets)), len(wallets))
    batch = [wallets[(start + i) % len(wallets)] for i in range(batch_n)]
    nxt = (start + len(batch)) % len(wallets)
    conn.execute(
        "INSERT INTO smart_money_meta (key, value) VALUES ('wallet_cursor', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(nxt),),
    )
    return batch


def _scan_wallet(conn: sqlite3.Connection, handle: str, wallet: str, sol_usd: float) -> int:
    cursor = conn.execute(
        "SELECT last_signature FROM smart_wallet_cursor WHERE wallet = ?",
        (wallet,),
    ).fetchone()
    last_sig = cursor["last_signature"] if cursor else ""
    opts: dict[str, Any] = {"limit": SIGNATURE_LIMIT}
    result = _rpc("getSignaturesForAddress", [wallet, opts]) or []
    new_sigs = []
    for item in result:
        sig = str(item.get("signature") or "")
        if not sig:
            continue
        if last_sig and sig == last_sig:
            break
        if item.get("err") is not None:
            continue
        new_sigs.append(item)
    # Process oldest unseen signatures first so the cursor does not skip buys.
    new_sigs.reverse()
    processed = 0
    advanced = last_sig
    for item in new_sigs:
        if processed >= TX_PER_WALLET or _RPC_STATS["calls"] >= RPC_CALL_BUDGET:
            break
        sig = str(item["signature"])
        tx = _rpc(
            "getTransaction",
            [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
        )
        processed += 1
        advanced = sig
        if not tx:
            continue
        block_time = item.get("blockTime") or (tx.get("blockTime") if isinstance(tx, dict) else None)
        if block_time and (time.time() - int(block_time)) > WINDOW_SEC:
            continue
        if isinstance(tx, dict) and not tx.get("blockTime") and block_time:
            tx["blockTime"] = block_time
        for buy in detect_buys(tx, wallet, sol_usd=sol_usd):
            conn.execute(
                """
                INSERT OR IGNORE INTO smart_buys
                    (signature, wallet, handle, mint, symbol, usd, bought_at)
                VALUES (?, ?, ?, ?, '', ?, ?)
                """,
                (sig, wallet, handle, buy["mint"], float(buy["usd"]), buy["boughtAt"]),
            )
    if advanced:
        conn.execute(
            """
            INSERT INTO smart_wallet_cursor (wallet, last_signature, checked_at)
            VALUES (?, ?, ?)
            ON CONFLICT(wallet) DO UPDATE SET last_signature = excluded.last_signature, checked_at = excluded.checked_at
            """,
            (wallet, advanced, utc_now_iso()),
        )
    elif result:
        newest = str(result[0].get("signature") or "")
        if newest:
            conn.execute(
                """
                INSERT INTO smart_wallet_cursor (wallet, last_signature, checked_at)
                VALUES (?, ?, ?)
                ON CONFLICT(wallet) DO UPDATE SET checked_at = excluded.checked_at
                """,
                (wallet, newest, utc_now_iso()),
            )
    return processed


def _sol_usd() -> float:
    try:
        from ..market_data import _http_get_json

        data = _http_get_json(f"https://api.dexscreener.com/latest/dex/tokens/{WSOL_MINT}")
        pairs = (data or {}).get("pairs") or []
        prices = []
        for pair in pairs:
            if pair.get("chainId") != "solana":
                continue
            base = pair.get("baseToken") or {}
            if base.get("address") == WSOL_MINT:
                try:
                    prices.append(float(pair.get("priceUsd") or 0.0))
                except (TypeError, ValueError):
                    pass
        return max(prices) if prices else 0.0
    except Exception as exc:
        log.warning("SOL price unavailable: %s", exc)
        return 0.0


def _enrich_mint(mint: str) -> dict[str, Any]:
    symbol = ""
    liquidity = 0.0
    try:
        from ..market_data import _http_get_json

        data = _http_get_json(f"https://api.dexscreener.com/latest/dex/tokens/{mint}")
        best = None
        for pair in (data or {}).get("pairs") or []:
            if pair.get("chainId") != "solana":
                continue
            liq = float(((pair.get("liquidity") or {}).get("usd")) or 0.0)
            if best is None or liq > best[0]:
                base = pair.get("baseToken") or {}
                quote = pair.get("quoteToken") or {}
                token = base if base.get("address") == mint else quote
                best = (liq, str(token.get("symbol") or ""))
        if best:
            liquidity, symbol = best
    except Exception as exc:
        log.warning("DexScreener enrich failed for %s: %s", mint, exc)
    rug = ""
    try:
        report = fetch_rugcheck_report(mint)
        if report:
            if report.get("rugged"):
                rug = "RUGGED"
            elif report.get("score_normalised") is not None:
                rug = f"score {int(report.get('score_normalised'))}"
            else:
                rug = "reported"
    except Exception as exc:
        log.warning("RugCheck enrich failed for %s: %s", mint, exc)
    return {"symbol": symbol, "liquidityUsd": round(liquidity, 0), "rug": rug}


def empty_smart_money(wallets_tracked: int = 0) -> dict[str, Any]:
    return {
        "updatedAtCt": format_ct(utc_now_iso()),
        "walletsTracked": wallets_tracked,
        "walletsCheckedThisCycle": 0,
        "flags": [],
        "recentBuys": [],
    }


def run_smart_money(conn: sqlite3.Connection, cycle_id: str) -> dict[str, Any]:
    """Scan a wallet subset and return the snapshot block. Never raises to the caller."""
    reset_rpc_stats()
    wallets = []
    try:
        wallets = load_wallets()
        ensure_smart_money_tables(conn)
        sol_usd = _sol_usd()
        batch = _next_wallet_batch(conn, wallets)
        checked = 0
        for row in batch:
            try:
                _scan_wallet(conn, row["handle"], row["wallet"], sol_usd)
                checked += 1
            except Exception as exc:
                log.warning("Smart-money scan failed for %s: %s", row["handle"], exc)
        conn.execute(
            "DELETE FROM smart_buys WHERE bought_at < ?",
            (datetime.fromtimestamp(time.time() - WINDOW_SEC, tz=timezone.utc).isoformat(),),
        )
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
        ]
        flags = aggregate_flags(buys)
        enriched = []
        for flag in flags[:MAX_ENRICH]:
            extra = _enrich_mint(flag["mint"])
            if extra["symbol"]:
                conn.execute(
                    "UPDATE smart_buys SET symbol = ? WHERE mint = ?",
                    (extra["symbol"], flag["mint"]),
                )
            enriched.append(
                {
                    "mint": flag["mint"],
                    "symbol": extra["symbol"] or flag["symbol"],
                    "wallets": flag["wallets"],
                    "handles": flag["handles"],
                    "firstBuyCt": format_ct(flag["firstBuyAt"]),
                    "lastBuyCt": format_ct(flag["lastBuyAt"]),
                    "totalUsd": flag["totalUsd"],
                    "liquidityUsd": extra["liquidityUsd"],
                    "rug": extra["rug"],
                }
            )
        for flag in flags[MAX_ENRICH:MAX_FLAGS]:
            enriched.append(
                {
                    "mint": flag["mint"],
                    "symbol": flag["symbol"],
                    "wallets": flag["wallets"],
                    "handles": flag["handles"],
                    "firstBuyCt": format_ct(flag["firstBuyAt"]),
                    "lastBuyCt": format_ct(flag["lastBuyAt"]),
                    "totalUsd": flag["totalUsd"],
                    "liquidityUsd": 0.0,
                    "rug": "",
                }
            )
        recent_rows = conn.execute(
            """
            SELECT handle, symbol, mint, usd, bought_at
            FROM smart_buys
            ORDER BY bought_at DESC
            LIMIT ?
            """,
            (MAX_RECENT_BUYS,),
        ).fetchall()
        recent = [
            {
                "timeCt": format_ct(r["bought_at"]),
                "handle": r["handle"],
                "symbol": r["symbol"] or "",
                "mint": r["mint"],
                "usd": round(float(r["usd"] or 0.0), 2),
            }
            for r in recent_rows
        ]
        flagged = [f for f in flags if f["wallets"] >= FLAG_WALLETS]
        watched = [f for f in flags if f["wallets"] == WATCH_WALLETS]
        if flagged:
            verdict = "FLAG"
            summary = (
                f"{len(flagged)} mint(s) bought by {FLAG_WALLETS}+ tracked wallets in 24h; "
                f"{len(watched)} watch mint(s). Checked {checked}/{len(wallets)} wallets."
            )
        elif watched:
            verdict = "WATCH"
            summary = (
                f"{len(watched)} mint(s) bought by 2 tracked wallets in 24h. "
                f"Checked {checked}/{len(wallets)} wallets."
            )
        else:
            verdict = "CLEAR"
            summary = f"No multi-wallet buys in 24h. Checked {checked}/{len(wallets)} wallets."
        log_role_decision(conn, cycle_id, "SMART_MONEY", verdict, summary, details={"rpc": rpc_stats()})
        log_activity(conn, cycle_id, "SMART_MONEY", "info", summary)
        conn.commit()
        return {
            "updatedAtCt": format_ct(utc_now_iso()),
            "walletsTracked": len(wallets),
            "walletsCheckedThisCycle": checked,
            "flags": enriched[:MAX_FLAGS],
            "recentBuys": recent,
        }
    except Exception as exc:
        log.warning("Smart-money role failed: %s", exc)
        try:
            log_activity(conn, cycle_id, "SMART_MONEY", "warn", f"Smart-money scan skipped: {exc}")
            conn.commit()
        except Exception:
            pass
        return empty_smart_money(len(wallets))
