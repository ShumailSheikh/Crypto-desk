#!/usr/bin/env python3
"""Replay closed paper trades against cached GeckoTerminal candles.

Paper only. Candles are read from a local cache; this script does not trade.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
HOLDOUT_START = datetime(2026, 12, 31, 22, 33, tzinfo=timezone.utc)
FEE_BPS = 30.0
SLIPPAGE_BPS = 25.0
NETWORK_FEE = 0.02
TIME_STOP_HOURS = 12.0


@dataclass
class Rules:
    name: str
    stop_pct: float = 0.12
    take_profit_pct: float = 0.25
    trail_activate: float = 0.12
    trail_distance: float = 0.08
    partial_tp: bool = False
    block_after_losses: int = 0
    block_hours: float = 24.0
    session_block_after: int = 0
    chase_bar_pct: Optional[float] = None
    chase_sma_pct: Optional[float] = None
    pullback_high_pct: Optional[float] = None
    min_move_pct: Optional[float] = None
    min_bucket_win_rate: Optional[float] = None
    min_bucket_trades: int = 8


def _parse_ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def load_candles(cache_dir: Path, pool: str, prefer_5m: bool = True) -> tuple[list[dict[str, float]], int]:
    paths = []
    if prefer_5m:
        paths.append((cache_dir / "5m" / f"{pool}.json", 300))
    paths.append((cache_dir / "15m" / f"{pool}.json", 900))
    for path, secs in paths:
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = ((payload.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        candles = []
        for row in rows:
            if len(row) >= 6:
                candles.append({"ts": float(row[0]), "o": float(row[1]), "h": float(row[2]), "l": float(row[3]), "c": float(row[4])})
        candles.sort(key=lambda c: c["ts"])
        if candles:
            return candles, secs
    return [], 900


def load_15m(cache_dir: Path, pool: str) -> list[dict[str, float]]:
    candles, _ = load_candles(cache_dir, pool, prefer_5m=False)
    return candles


def _exit_fill(price: float) -> float:
    return price * (1.0 - SLIPPAGE_BPS / 10_000.0)


def simulate_exit(trade: dict[str, Any], candles: list[dict[str, float]], candle_secs: int, rules: Rules) -> dict[str, Any]:
    entry = float(trade["entry_fill_price"])
    cost = float(trade["cost_usd"])
    qty = float(trade["quantity"])
    opened = _parse_ts(trade["opened_at"])
    deadline = opened + TIME_STOP_HOURS * 3600.0
    stop = entry * (1.0 - rules.stop_pct)
    target = entry * (1.0 + rules.take_profit_pct)
    peak = entry
    trailing = False
    trail_stop = None
    remaining = 1.0
    realized = 0.0
    fees = float(trade["entry_fee_usd"] or 0.0)
    reason = "TIME_STOP"
    exit_price = entry

    usable = [c for c in candles if c["ts"] + candle_secs > opened and c["ts"] < deadline]
    for c in usable:
        # Conservative: stop before target when both print in the same candle.
        hit = None
        trigger = None
        if c["l"] <= stop and not trailing:
            hit, trigger = "STOP_LOSS", stop
        elif trailing and trail_stop is not None and c["l"] <= trail_stop:
            hit, trigger = "TRAILING_STOP", trail_stop
        elif c["h"] >= target:
            hit, trigger = "TAKE_PROFIT", target
        if hit == "TAKE_PROFIT" and rules.partial_tp and remaining > 0.5:
            fill = _exit_fill(trigger)
            proceeds = qty * remaining * 0.5 * fill
            fee = proceeds * (FEE_BPS / 10_000.0) + NETWORK_FEE
            realized += proceeds - fee
            fees += fee
            remaining *= 0.5
            trailing = True
            peak = max(peak, c["h"])
            trail_stop = max(stop, peak * (1.0 - rules.trail_distance))
            continue
        if hit:
            fill = _exit_fill(trigger)
            proceeds = qty * remaining * fill
            fee = proceeds * (FEE_BPS / 10_000.0) + NETWORK_FEE
            realized += proceeds - fee
            fees += fee
            remaining = 0.0
            reason = hit
            exit_price = trigger
            break
        if c["h"] > peak:
            peak = c["h"]
        if not trailing and peak >= entry * (1.0 + rules.trail_activate):
            trailing = True
        if trailing:
            trail_stop = max(trail_stop or 0.0, peak * (1.0 - rules.trail_distance), stop)
        exit_price = c["c"]
    if remaining > 0:
        fill = _exit_fill(exit_price)
        proceeds = qty * remaining * fill
        fee = proceeds * (FEE_BPS / 10_000.0) + NETWORK_FEE
        realized += proceeds - fee
        fees += fee
        reason = "TIME_STOP" if usable else "NO_CANDLES"
    pnl = realized - cost
    return {"pnl": pnl, "fees": fees, "reason": reason, "win": pnl > 0}


def entry_features(trade: dict[str, Any], candles_15m: list[dict[str, float]]) -> dict[str, float]:
    opened = _parse_ts(trade["opened_at"])
    prior = [c for c in candles_15m if c["ts"] + 900 <= opened]
    if len(prior) < 6:
        return {"bar_pct": 0.0, "sma_pct": 0.0, "pullback_pct": 0.0, "range_pct": 0.0, "score_bucket": 0}
    last = prior[-1]
    bar_pct = ((last["c"] - last["o"]) / last["o"] * 100.0) if last["o"] else 0.0
    sma = sum(c["c"] for c in prior[-6:]) / 6.0
    sma_pct = ((last["c"] - sma) / sma * 100.0) if sma else 0.0
    recent_high = max(c["h"] for c in prior[-6:])
    pullback_pct = ((recent_high - last["c"]) / recent_high * 100.0) if recent_high else 0.0
    ranges = [((c["h"] - c["l"]) / c["o"] * 100.0) for c in prior[-6:] if c["o"]]
    range_pct = sorted(ranges)[len(ranges) // 2] if ranges else 0.0
    return {"bar_pct": bar_pct, "sma_pct": sma_pct, "pullback_pct": pullback_pct, "range_pct": range_pct}


def blocked_by_history(trade: dict[str, Any], history: list[dict[str, Any]], rules: Rules) -> bool:
    mint = trade["token_mint"]
    opened = _parse_ts(trade["opened_at"])
    losses = [h for h in history if h["mint"] == mint and h["pnl"] <= 0]
    if rules.session_block_after and len(losses) >= rules.session_block_after:
        return True
    if rules.block_after_losses:
        recent = [h for h in losses if opened - h["closed_ts"] <= rules.block_hours * 3600.0]
        if len(recent) >= rules.block_after_losses:
            return True
    return False


def feature_bucket_blocked(trade: dict[str, Any], features: dict[str, float], history: list[dict[str, Any]], rules: Rules) -> bool:
    if rules.min_bucket_win_rate is None:
        return False
    bucket = "chase" if features["bar_pct"] >= 8 else "calm"
    sample = [h for h in history if h["bucket"] == bucket]
    if len(sample) < rules.min_bucket_trades:
        return False
    wins = sum(1 for h in sample if h["pnl"] > 0)
    return (wins / len(sample)) < rules.min_bucket_win_rate


def run_variant(trades: list[dict[str, Any]], cache_dir: Path, rules: Rules) -> dict[str, Any]:
    history: list[dict[str, Any]] = []
    taken = []
    equity = 100.0
    peak_eq = 100.0
    max_dd = 0.0
    for trade in trades:
        candles, secs = load_candles(cache_dir, trade["pool_address"], prefer_5m=True)
        c15 = load_15m(cache_dir, trade["pool_address"])
        feats = entry_features(trade, c15)
        skip = blocked_by_history(trade, history, rules)
        if rules.chase_bar_pct is not None and feats["bar_pct"] > rules.chase_bar_pct:
            skip = True
        if rules.chase_sma_pct is not None and feats["sma_pct"] > rules.chase_sma_pct:
            skip = True
        if rules.pullback_high_pct is not None:
            # Require a pullback that is still above the SMA: not extended, not broken.
            if feats["pullback_pct"] > rules.pullback_high_pct or feats["sma_pct"] < 0:
                skip = True
        if rules.min_move_pct is not None and feats["range_pct"] < rules.min_move_pct:
            skip = True
        if feature_bucket_blocked(trade, feats, history, rules):
            skip = True
        if skip:
            # The historical close still updates learning stats only when the trade was taken.
            continue
        result = simulate_exit(trade, candles, secs, rules)
        taken.append(result)
        equity += result["pnl"]
        peak_eq = max(peak_eq, equity)
        max_dd = max(max_dd, peak_eq - equity)
        history.append({
            "mint": trade["token_mint"],
            "pnl": result["pnl"],
            "closed_ts": _parse_ts(trade["closed_at"] or trade["opened_at"]),
            "bucket": "chase" if feats["bar_pct"] >= 8 else "calm",
        })
    wins = [t["pnl"] for t in taken if t["pnl"] > 0]
    losses = [t["pnl"] for t in taken if t["pnl"] <= 0]
    return {
        "name": rules.name,
        "trades": len(taken),
        "net": round(sum(t["pnl"] for t in taken), 2),
        "win_rate": round((len(wins) / len(taken) * 100.0), 1) if taken else 0.0,
        "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "max_dd": round(max_dd, 2),
        "fees": round(sum(t["fees"] for t in taken), 2),
    }


def variants() -> list[Rules]:
    base = Rules("baseline")
    out = [base]
    out.append(Rules("block-2loss-24h", block_after_losses=2, session_block_after=3))
    for stop in (0.12, 0.15):
        for act, dist in ((0.15, 0.12), (0.18, 0.12), (0.20, 0.15)):
            out.append(Rules(f"exit-sl{int(stop*100)}-tr{int(act*100)}/{int(dist*100)}", stop_pct=stop, trail_activate=act, trail_distance=dist))
            out.append(Rules(
                f"partial-sl{int(stop*100)}-tr{int(act*100)}/{int(dist*100)}",
                stop_pct=stop,
                trail_activate=act,
                trail_distance=dist,
                partial_tp=True,
            ))
    for chase in (8, 12, 15):
        out.append(Rules(f"chase-bar-{chase}", chase_bar_pct=float(chase)))
    for sma in (4, 8, 12):
        out.append(Rules(f"chase-sma-{sma}", chase_sma_pct=float(sma)))
    for pull in (3, 6, 10):
        out.append(Rules(f"pullback-{pull}", pullback_high_pct=float(pull)))
    for move in (1.5, 2.5, 4.0):
        out.append(Rules(f"min-range-{move}", min_move_pct=move))
    out.append(Rules("learn-bucket-40", min_bucket_win_rate=0.40))
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="/tmp/desk-live.db")
    parser.add_argument("--cache", default="/tmp/bt-cache")
    args = parser.parse_args()
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    trades = [dict(r) for r in conn.execute("SELECT * FROM positions WHERE status='CLOSED' ORDER BY opened_at")]
    cache = Path(args.cache)
    ins = [t for t in trades if datetime.fromisoformat(t["opened_at"].replace("Z", "+00:00")) < HOLDOUT_START]
    hold = [t for t in trades if datetime.fromisoformat(t["opened_at"].replace("Z", "+00:00")) >= HOLDOUT_START]
    print(f"trades in-sample={len(ins)} holdout={len(hold)}")
    print("split,name,trades,net,win_rate,avg_win,avg_loss,max_dd,fees")
    for rules in variants():
        for label, subset in (("in", ins), ("hold", hold), ("all", trades)):
            row = run_variant(subset, cache, rules)
            print(f"{label},{row['name']},{row['trades']},{row['net']},{row['win_rate']},{row['avg_win']},{row['avg_loss']},{row['max_dd']},{row['fees']}")


if __name__ == "__main__":
    main()
