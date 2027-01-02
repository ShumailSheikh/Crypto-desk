"""Free public Solana market data clients (GeckoTerminal, DexScreener, RugCheck)."""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any, Optional

log = logging.getLogger("paper_desk.market")

UA = "SolanaPaperDesk/1.0 (+simulated-only)"
GT_HOST = "api.geckoterminal.com"
def _default_gt_per_min() -> int:
    try:
        from .config import FAST_CYCLES_ENABLED
        return 24 if FAST_CYCLES_ENABLED else 9
    except Exception:
        return 9


GT_MAX_CALLS_PER_MIN = int(os.environ.get("PAPER_DESK_GT_PER_MIN", str(_default_gt_per_min())))
# Leave this many GeckoTerminal calls each minute for shortlist candles and trades.
GT_OHLCV_RESERVE = int(os.environ.get("PAPER_DESK_GT_OHLCV_RESERVE", "10"))
DEX_MAX_CALLS_PER_MIN = int(os.environ.get("PAPER_DESK_DEX_PER_MIN", "40"))
RUG_MAX_CALLS_PER_MIN = int(os.environ.get("PAPER_DESK_RUG_PER_MIN", "20"))
HTTP_BUDGET_SEC = float(os.environ.get("PAPER_DESK_HTTP_BUDGET_SEC", "200"))
# Non-priority scan calls stop this many seconds before the cycle budget ends.
SCREEN_RESERVE_SEC = float(os.environ.get("PAPER_DESK_SCREEN_RESERVE_SEC", "55"))
CACHE_TTL_SEC = float(os.environ.get("PAPER_DESK_CACHE_TTL_SEC", "150"))
RUG_CACHE_TTL_SEC = 600.0

_CACHE: dict[str, Any] = {}
_CACHE_AT: dict[str, float] = {}
_GT_CALL_TIMES: list[float] = []
_DEX_CALL_TIMES: list[float] = []
_RUG_CALL_TIMES: list[float] = []
_PRIORITY = False
_CYCLE_STARTED = time.monotonic()
_LAST_HTTP_STATUS: dict[str, int] = {}
OHLCV_CACHE_TTL_SEC = 20 * 60.0
_STATS = {
    "gt_calls": 0,
    "gt_cache_hits": 0,
    "dexscreener_calls": 0,
    "rugcheck_calls": 0,
    "http_429": 0,
    "failures": 0,
    "waits": 0,
}


def set_request_priority(enabled: bool) -> None:
    """Shortlist screening and open-position exits may use the reserved candle budget."""
    global _PRIORITY
    _PRIORITY = bool(enabled)


def scan_budget_left() -> bool:
    """False when further pool-list calls would eat the shortlist screening reserve."""
    return _remaining_budget() > SCREEN_RESERVE_SEC


def reset_cycle_market_state(*, keep_cache: bool = False) -> None:
    """Reset per-cycle counters and the HTTP budget clock.

    Exit polls pass keep_cache=True so a pool price fetched seconds earlier is reused.
    """
    global _CYCLE_STARTED
    now = time.monotonic()
    if keep_cache:
        stale = [key for key, stamped in list(_CACHE_AT.items()) if now - stamped > _ttl_for(key)]
        for key in stale:
            _CACHE.pop(key, None)
            _CACHE_AT.pop(key, None)
    else:
        # Keep candle series across entry cycles. A pool's 15m bars do not need a full refetch every screen.
        keep = {key: _CACHE[key] for key in list(_CACHE) if key.startswith("gt-ohlcv:") or "/ohlcv/" in key}
        keep_at = {key: _CACHE_AT[key] for key in keep if key in _CACHE_AT}
        _CACHE.clear()
        _CACHE_AT.clear()
        _CACHE.update(keep)
        _CACHE_AT.update(keep_at)
    _CYCLE_STARTED = now
    set_request_priority(False)
    _STATS.update({
        "gt_calls": 0,
        "gt_cache_hits": 0,
        "dexscreener_calls": 0,
        "rugcheck_calls": 0,
        "http_429": 0,
        "failures": 0,
        "waits": 0,
    })


def _empty_ohlcv(url: str, payload: Any) -> bool:
    if "/ohlcv/" not in url or not isinstance(payload, dict):
        return False
    attrs = (payload.get("data") or {}).get("attributes") if isinstance(payload.get("data"), dict) else None
    rows = attrs.get("ohlcv_list") if isinstance(attrs, dict) else None
    return not rows


def _ttl_for(key: str) -> float:
    if "rugcheck.xyz" in key:
        return RUG_CACHE_TTL_SEC
    if key.startswith("gt-ohlcv:") or "/ohlcv/" in key:
        return OHLCV_CACHE_TTL_SEC
    return CACHE_TTL_SEC


def _cache_get(key: str) -> Any:
    if key not in _CACHE:
        return None
    stamped = _CACHE_AT.get(key)
    if stamped is None:
        return _CACHE[key]
    if time.monotonic() - stamped > _ttl_for(key):
        _CACHE.pop(key, None)
        _CACHE_AT.pop(key, None)
        return None
    return _CACHE[key]


def _cache_put(key: str, value: Any) -> None:
    _CACHE[key] = value
    _CACHE_AT[key] = time.monotonic()


def market_stats() -> dict[str, int]:
    return dict(_STATS)


def _remaining_budget() -> float:
    return HTTP_BUDGET_SEC - (time.monotonic() - _CYCLE_STARTED)


def _is_geckoterminal(url: str) -> bool:
    return GT_HOST in url


def _source_name(url: str) -> str:
    if _is_geckoterminal(url):
        return "geckoterminal"
    if "api.dexscreener.com" in url:
        return "dexscreener"
    if "api.rugcheck.xyz" in url:
        return "rugcheck"
    return "other"


def _throttle_source(url: str) -> bool:
    source = _source_name(url)
    if source == "geckoterminal":
        return _throttle_window(url, _GT_CALL_TIMES, _gt_limit())
    if source == "dexscreener":
        return _throttle_window(url, _DEX_CALL_TIMES, DEX_MAX_CALLS_PER_MIN)
    if source == "rugcheck":
        return _throttle_window(url, _RUG_CALL_TIMES, RUG_MAX_CALLS_PER_MIN)
    return True


def _gt_limit() -> int:
    if _PRIORITY:
        return GT_MAX_CALLS_PER_MIN
    return max(1, GT_MAX_CALLS_PER_MIN - GT_OHLCV_RESERVE)


def _throttle_window(url: str, stamps: list[float], limit: int) -> bool:
    now = time.monotonic()
    cutoff = now - 60.0
    while stamps and stamps[0] < cutoff:
        stamps.pop(0)
    if len(stamps) >= limit:
        wait = 60.0 - (now - stamps[0]) + 0.05
        remaining = _remaining_budget()
        if not _PRIORITY:
            remaining -= SCREEN_RESERVE_SEC
        if wait > remaining:
            log.warning(
                "%s rate limit: need %.1fs but only %.1fs remain; skipping %s",
                _source_name(url),
                wait,
                max(0.0, remaining),
                url,
            )
            _STATS["failures"] += 1
            return False
        log.warning("%s rate limit: sleeping %.1fs before %s", _source_name(url), wait, url)
        _STATS["waits"] += 1
        time.sleep(max(0.0, wait))
        now = time.monotonic()
        cutoff = now - 60.0
        while stamps and stamps[0] < cutoff:
            stamps.pop(0)
    stamps.append(time.monotonic())
    if _is_geckoterminal(url):
        _STATS["gt_calls"] += 1
    return True


def _sleep_with_budget(seconds: float, url: str, reason: str) -> bool:
    remaining = _remaining_budget()
    if not _PRIORITY:
        remaining -= SCREEN_RESERVE_SEC
    if seconds > remaining:
        log.warning(
            "%s for %s needs %.1fs but only %.1fs remain in the HTTP budget",
            reason,
            url,
            seconds,
            remaining,
        )
        return False
    log.warning("%s for %s; sleeping %.1fs", reason, url, seconds)
    _STATS["waits"] += 1
    time.sleep(max(0.0, seconds))
    return True


def _http_get_json(url: str, timeout: float = 15.0, retries: int = 2) -> Optional[Any]:
    cached = _cache_get(url)
    if cached is not None:
        if _is_geckoterminal(url):
            _STATS["gt_cache_hits"] += 1
        return cached

    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        remaining = _remaining_budget()
        if not _PRIORITY:
            remaining -= SCREEN_RESERVE_SEC
        if remaining <= 0:
            log.warning("HTTP budget exhausted; skipping %s", url)
            _STATS["failures"] += 1
            return None
        if not _throttle_source(url):
            return None
        if "api.dexscreener.com" in url:
            _STATS["dexscreener_calls"] += 1
        elif "api.rugcheck.xyz" in url:
            _STATS["rugcheck_calls"] += 1
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                payload = json.loads(raw)
                _LAST_HTTP_STATUS[url] = int(getattr(resp, "status", 200) or 200)
                if not _empty_ohlcv(url, payload):
                    _cache_put(url, payload)
                return payload
        except urllib.error.HTTPError as e:
            last_err = e
            _LAST_HTTP_STATUS[url] = int(e.code)
            retry_after = e.headers.get("Retry-After") if e.headers else None
            log.warning("HTTP %s for %s (attempt %s/%s)", e.code, url, attempt + 1, retries + 1)
            if e.code == 429:
                _STATS["http_429"] += 1
            if e.code == 429 and attempt < retries:
                # A full-minute pause does not fit a 2-minute cycle. Back off briefly, then skip.
                wait = 6.0 * (attempt + 1)
                if retry_after:
                    try:
                        wait = min(12.0, max(wait, float(retry_after)))
                    except ValueError:
                        pass
                wait = min(wait, 12.0)
                if not _sleep_with_budget(wait, url, "HTTP 429"):
                    break
                continue
            if e.code in (500, 502, 503, 504) and attempt < retries:
                if not _sleep_with_budget(1.5 * (attempt + 1), url, f"HTTP {e.code}"):
                    break
                continue
            _STATS["failures"] += 1
            return None
        except Exception as e:
            last_err = e
            log.warning("Request failed for %s (attempt %s/%s): %s", url, attempt + 1, retries + 1, e)
            if attempt < retries:
                if not _sleep_with_budget(1.0, url, "network error"):
                    break
                continue
            _STATS["failures"] += 1
            return None
    log.warning("Giving up on %s after error: %s", url, last_err)
    _STATS["failures"] += 1
    return None


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_gt_pool(item: dict[str, Any]) -> dict[str, Any]:
    attrs = item.get("attributes") or {}
    rels = item.get("relationships") or {}
    base_id = ((rels.get("base_token") or {}).get("data") or {}).get("id", "")
    quote_id = ((rels.get("quote_token") or {}).get("data") or {}).get("id", "")
    base_mint = base_id.replace("solana_", "") if base_id.startswith("solana_") else base_id
    quote_mint = quote_id.replace("solana_", "") if quote_id.startswith("solana_") else quote_id
    name = attrs.get("name") or "UNKNOWN / SOL"
    symbol = name.split("/")[0].strip() if "/" in name else name.strip()
    quote_symbol = name.split("/")[1].strip().split()[0] if "/" in name else "SOL"

    vol = attrs.get("volume_usd") or {}
    chg = attrs.get("price_change_percentage") or {}
    txns = attrs.get("transactions") or {}
    h1_tx = txns.get("h1") or {}
    m15_tx = txns.get("m15") or {}
    h24_tx = txns.get("h24") or {}

    return {
        "pool_address": attrs.get("address") or "",
        "token_mint": base_mint,
        "base_mint": base_mint,
        "quote_mint": quote_mint,
        "symbol": symbol,
        "quote_symbol": quote_symbol,
        "pool_name": name,
        "pool_created_at": attrs.get("pool_created_at"),
        "price_usd": _safe_float(attrs.get("base_token_price_usd")),
        "liquidity_usd": _safe_float(attrs.get("reserve_in_usd")),
        "fdv_usd": _safe_float(attrs.get("fdv_usd")),
        "market_cap_usd": _safe_float(attrs.get("market_cap_usd")),
        "volume_m15_usd": _safe_float(vol.get("m15")),
        "volume_h1_usd": _safe_float(vol.get("h1")),
        "volume_h6_usd": _safe_float(vol.get("h6")),
        "volume_h24_usd": _safe_float(vol.get("h24")),
        "change_m15_pct": _safe_float(chg.get("m15")),
        "change_h1_pct": _safe_float(chg.get("h1")),
        "change_h6_pct": _safe_float(chg.get("h6")),
        "change_h24_pct": _safe_float(chg.get("h24")),
        "buys_h1": int(h1_tx.get("buys") or 0),
        "sells_h1": int(h1_tx.get("sells") or 0),
        "buys_m15": int(m15_tx.get("buys") or 0),
        "sells_m15": int(m15_tx.get("sells") or 0),
        "buys_h24": int(h24_tx.get("buys") or 0),
        "sells_h24": int(h24_tx.get("sells") or 0),
        "source": "GeckoTerminal",
    }


def fetch_gt_trending_pools(page: int = 1) -> list[dict[str, Any]]:
    data = _http_get_json(f"https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page={page}")
    if not data or not isinstance(data.get("data"), list):
        log.warning("GeckoTerminal trending pools unavailable (page %s)", page)
        return []
    return [_parse_gt_pool(item) for item in data["data"]]


def fetch_gt_top_volume_pools(page: int = 1) -> list[dict[str, Any]]:
    data = _http_get_json(
        "https://api.geckoterminal.com/api/v2/networks/solana/pools"
        f"?sort=h24_volume_usd_desc&page={page}"
    )
    if not data or not isinstance(data.get("data"), list):
        log.warning("GeckoTerminal top-volume pools unavailable (page %s)", page)
        return []
    return [_parse_gt_pool(item) for item in data["data"]]


def fetch_gt_new_pools(page: int = 1) -> list[dict[str, Any]]:
    data = _http_get_json(f"https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page={page}")
    if not data or not isinstance(data.get("data"), list):
        log.warning("GeckoTerminal new pools unavailable (page %s)", page)
        return []
    return [_parse_gt_pool(item) for item in data["data"]]


def _pool_cache_key(pool_address: str) -> str:
    return f"gt-pool:{pool_address}"


def prefetch_gt_pools(pool_addresses: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch up to 30 pools in one GeckoTerminal call and cache each parsed pool."""
    unique = [addr for addr in dict.fromkeys(pool_addresses) if addr]
    found: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for addr in unique:
        cached = _cache_get(_pool_cache_key(addr))
        if isinstance(cached, dict):
            found[addr] = cached
        else:
            missing.append(addr)
    if not missing:
        return found

    for i in range(0, len(missing), 30):
        chunk = missing[i : i + 30]
        url = "https://api.geckoterminal.com/api/v2/networks/solana/pools/multi/" + ",".join(chunk)
        data = _http_get_json(url)
        if not data or not isinstance(data.get("data"), list):
            log.warning("GeckoTerminal multi-pool fetch failed for %s pool(s)", len(chunk))
            continue
        for item in data["data"]:
            parsed = _parse_gt_pool(item)
            addr = parsed.get("pool_address") or ""
            if not addr:
                continue
            _cache_put(_pool_cache_key(addr), parsed)
            found[addr] = parsed
    return found


def fetch_gt_pool(pool_address: str) -> Optional[dict[str, Any]]:
    cached = _cache_get(_pool_cache_key(pool_address))
    if isinstance(cached, dict):
        _STATS["gt_cache_hits"] += 1
        return cached
    data = _http_get_json(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool_address}")
    if not data or not isinstance(data.get("data"), dict):
        log.warning("GeckoTerminal pool unavailable: %s", pool_address)
        return None
    parsed = _parse_gt_pool(data["data"])
    _cache_put(_pool_cache_key(pool_address), parsed)
    return parsed


def _load_ohlcv_db(pool_address: str, aggregate: int, timeframe: str) -> list[dict[str, Any]]:
    try:
        from .config import DB_PATH
        from .db import get_conn
        if not DB_PATH.exists():
            return []
        conn = get_conn()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ohlcv_cache (
                    pool_address TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    aggregate INTEGER NOT NULL,
                    candles_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (pool_address, timeframe, aggregate)
                )
                """
            )
            row = conn.execute(
                "SELECT candles_json, updated_at FROM ohlcv_cache WHERE pool_address = ? AND timeframe = ? AND aggregate = ?",
                (pool_address, timeframe, aggregate),
            ).fetchone()
        finally:
            conn.close()
        if not row or time.time() - float(row["updated_at"]) > OHLCV_CACHE_TTL_SEC:
            return []
        payload = json.loads(row["candles_json"])
        return payload if isinstance(payload, list) else []
    except Exception:
        return []


def flush_ohlcv_cache(conn: Any) -> None:
    """Write cached candles with the cycle connection so a second writer cannot lock the desk DB."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ohlcv_cache (
            pool_address TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            aggregate INTEGER NOT NULL,
            candles_json TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (pool_address, timeframe, aggregate)
        )
        """
    )
    now = time.time()
    for key, value in list(_CACHE.items()):
        if not key.startswith("gt-ohlcv:") or not isinstance(value, tuple) or len(value) != 2:
            continue
        candles = value[1]
        if not isinstance(candles, list) or not candles:
            continue
        _, pool_address, timeframe, aggregate = key.split(":", 3)
        conn.execute(
            """
            INSERT INTO ohlcv_cache (pool_address, timeframe, aggregate, candles_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(pool_address, timeframe, aggregate) DO UPDATE SET
                candles_json = excluded.candles_json,
                updated_at = excluded.updated_at
            """,
            (pool_address, timeframe, int(aggregate), json.dumps(candles[-80:], separators=(",", ":")), now),
        )


def last_ohlcv_status(pool_address: str, aggregate: int = 15, timeframe: str = "minute") -> int:
    for url, status in _LAST_HTTP_STATUS.items():
        if f"/pools/{pool_address}/ohlcv/{timeframe}" in url and f"aggregate={aggregate}" in url:
            return int(status)
    return 0


def _merge_candles(old: list[dict[str, Any]], new: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    by_ts = {int(c["ts"]): c for c in old}
    for candle in new:
        by_ts[int(candle["ts"])] = candle
    merged = [by_ts[ts] for ts in sorted(by_ts)]
    return merged[-limit:] if limit > 0 else merged


def fetch_gt_ohlcv(
    pool_address: str, aggregate: int = 15, limit: int = 40, timeframe: str = "minute"
) -> Optional[list[dict[str, Any]]]:
    """Candles for the pool's BASE token in USD, sorted oldest -> newest: [{ts, o, h, l, c, v}].

    Returns None when the request failed (so callers can tell failure from "no candles").
    token=base pins the candles to the same token as the pool's base_token_price_usd.
    """
    cache_key = f"gt-ohlcv:{pool_address}:{timeframe}:{aggregate}"
    cached = _cache_get(cache_key)
    cached_candles: list[dict[str, Any]] = []
    if isinstance(cached, tuple) and len(cached) == 2 and isinstance(cached[1], list):
        cached_candles = list(cached[1])
    if not cached_candles:
        cached_candles = _load_ohlcv_db(pool_address, aggregate, timeframe)
    newest = int(cached_candles[-1]["ts"]) if cached_candles else 0
    bar_sec = aggregate * 60 if timeframe == "minute" else aggregate * 3600
    # Reuse the series until the current bar can have closed. Then fetch only the newest bars.
    if len(cached_candles) >= min(limit, 6) and newest and time.time() < newest + bar_sec:
        _STATS["gt_cache_hits"] += 1
        _cache_put(cache_key, (max(limit, len(cached_candles)), cached_candles))
        return cached_candles[-limit:] if limit > 0 else cached_candles

    fetch_limit = 4 if len(cached_candles) >= 6 else limit
    url = (
        f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool_address}/ohlcv/{timeframe}"
        f"?aggregate={aggregate}&limit={fetch_limit}&currency=usd&token=base"
    )
    data = _http_get_json(url)
    if not data or not isinstance(data, dict):
        log.warning("GeckoTerminal OHLCV unavailable: %s %s/%s", pool_address, aggregate, timeframe)
        if cached_candles:
            _STATS["gt_cache_hits"] += 1
            return cached_candles[-limit:] if limit > 0 else cached_candles
        return None
    attrs = (data.get("data") or {}).get("attributes")
    if not isinstance(attrs, dict) or not isinstance(attrs.get("ohlcv_list"), list):
        log.warning("GeckoTerminal OHLCV payload malformed: %s", pool_address)
        return None
    raw_list = attrs.get("ohlcv_list") or []
    candles = []
    for row in raw_list:
        if len(row) >= 6:
            candles.append({
                "ts": int(row[0]),
                "o": _safe_float(row[1]),
                "h": _safe_float(row[2]),
                "l": _safe_float(row[3]),
                "c": _safe_float(row[4]),
                "v": _safe_float(row[5]),
            })
    candles.sort(key=lambda x: x["ts"])
    if not candles:
        log.warning("GeckoTerminal OHLCV empty: %s %s/%s", pool_address, aggregate, timeframe)
        if cached_candles:
            return cached_candles[-limit:] if limit > 0 else cached_candles
        return []
    if cached_candles:
        candles = _merge_candles(cached_candles, candles, max(limit, len(cached_candles)))
    _cache_put(cache_key, (max(limit, len(candles)), candles))
    return candles[-limit:] if limit > 0 else candles


def fetch_gt_ohlcv_15m(pool_address: str, limit: int = 40) -> list[dict[str, Any]]:
    """15m base-token candles sorted oldest -> newest; [] on failure."""
    return fetch_gt_ohlcv(pool_address, aggregate=15, limit=limit) or []


def fetch_gt_trades(pool_address: str, min_usd: float = 0.0) -> list[dict[str, Any]]:
    cache_key = f"gt-trades:{pool_address}:{min_usd}"
    cached = _cache_get(cache_key)
    if isinstance(cached, list):
        _STATS["gt_cache_hits"] += 1
        return cached
    url = (
        f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool_address}/trades"
        f"?trade_volume_in_usd_greater_than={min_usd}"
    )
    data = _http_get_json(url)
    if not data or not isinstance(data.get("data"), list):
        log.warning("GeckoTerminal trades unavailable: %s", pool_address)
        return []
    out = []
    for item in data["data"]:
        attrs = item.get("attributes") or {}
        kind = (attrs.get("kind") or "").lower()
        price_usd = _safe_float(attrs.get("price_to_in_usd") if kind == "buy" else attrs.get("price_from_in_usd"))
        out.append({
            "tx_hash": attrs.get("tx_hash") or "",
            "timestamp": attrs.get("block_timestamp") or "",
            "kind": kind,
            "volume_usd": _safe_float(attrs.get("volume_in_usd")),
            "price_usd": price_usd,
            "wallet": attrs.get("tx_from_address") or "",
            "from_token": attrs.get("from_token_address") or "",
            "to_token": attrs.get("to_token_address") or "",
        })
    _cache_put(cache_key, out)
    return out


def _solana_mints(payload: Any) -> set[str]:
    if not isinstance(payload, list):
        return set()
    return {
        str(item.get("tokenAddress"))
        for item in payload
        if isinstance(item, dict) and item.get("chainId") == "solana" and item.get("tokenAddress")
    }


def fetch_dexscreener_boosted_mints() -> set[str]:
    """Top boosted Solana tokens on DexScreener."""
    data = _http_get_json("https://api.dexscreener.com/token-boosts/top/v1")
    if not isinstance(data, list):
        log.warning("DexScreener boosted tokens unavailable")
        return set()
    return _solana_mints(data)


def fetch_dexscreener_latest_boosts() -> set[str]:
    data = _http_get_json("https://api.dexscreener.com/token-boosts/latest/v1")
    return _solana_mints(data)


def fetch_dexscreener_latest_profiles() -> set[str]:
    data = _http_get_json("https://api.dexscreener.com/token-profiles/latest/v1")
    return _solana_mints(data)


def fetch_dexscreener_pools(mints: list[str]) -> list[dict[str, Any]]:
    """Best Solana pair per mint, shaped like a GeckoTerminal pool row."""
    out: list[dict[str, Any]] = []
    unique = [m for m in dict.fromkeys(mints) if m]
    for i in range(0, len(unique), 30):
        chunk = unique[i : i + 30]
        data = _http_get_json("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk))
        pairs = data if isinstance(data, list) else (data or {}).get("pairs") if isinstance(data, dict) else None
        if not isinstance(pairs, list):
            continue
        best: dict[str, dict[str, Any]] = {}
        for pair in pairs:
            if not isinstance(pair, dict) or pair.get("chainId") != "solana":
                continue
            base = pair.get("baseToken") or {}
            mint = str(base.get("address") or "")
            if mint not in chunk:
                continue
            liq = _safe_float((pair.get("liquidity") or {}).get("usd"))
            prev = best.get(mint)
            if prev is None or liq > float(prev.get("liquidity_usd") or 0):
                best[mint] = _parse_dex_pair(pair)
        out.extend(best.values())
    return out


def _parse_dex_pair(pair: dict[str, Any]) -> dict[str, Any]:
    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}
    vol = pair.get("volume") or {}
    chg = pair.get("priceChange") or {}
    txns = pair.get("txns") or {}
    h1 = txns.get("h1") or {}
    m5 = txns.get("m5") or {}
    created_ms = pair.get("pairCreatedAt")
    created = ""
    try:
        if created_ms:
            from datetime import datetime, timezone
            created = datetime.fromtimestamp(float(created_ms) / 1000.0, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        created = ""
    symbol = str(base.get("symbol") or "UNKNOWN")
    quote_symbol = str(quote.get("symbol") or "SOL")
    return {
        "pool_address": str(pair.get("pairAddress") or ""),
        "token_mint": str(base.get("address") or ""),
        "base_mint": str(base.get("address") or ""),
        "quote_mint": str(quote.get("address") or ""),
        "symbol": symbol,
        "quote_symbol": quote_symbol,
        "pool_name": f"{symbol} / {quote_symbol}",
        "pool_created_at": created,
        "price_usd": _safe_float(pair.get("priceUsd")),
        "liquidity_usd": _safe_float((pair.get("liquidity") or {}).get("usd")),
        "fdv_usd": _safe_float(pair.get("fdv")),
        "market_cap_usd": _safe_float(pair.get("marketCap")),
        "volume_m15_usd": _safe_float(vol.get("m5")) * 3.0,
        "volume_h1_usd": _safe_float(vol.get("h1")),
        "volume_h6_usd": _safe_float(vol.get("h6")),
        "volume_h24_usd": _safe_float(vol.get("h24")),
        "change_m15_pct": _safe_float(chg.get("m5")),
        "change_h1_pct": _safe_float(chg.get("h1")),
        "change_h6_pct": _safe_float(chg.get("h6")),
        "change_h24_pct": _safe_float(chg.get("h24")),
        "buys_h1": int(h1.get("buys") or 0),
        "sells_h1": int(h1.get("sells") or 0),
        "buys_m15": int(m5.get("buys") or 0),
        "sells_m15": int(m5.get("sells") or 0),
        "buys_h24": int((txns.get("h24") or {}).get("buys") or 0),
        "sells_h24": int((txns.get("h24") or {}).get("sells") or 0),
        "source": "DexScreener",
    }


def fetch_rugcheck_report(token_mint: str) -> Optional[dict[str, Any]]:
    report = _http_get_json(f"https://api.rugcheck.xyz/v1/tokens/{token_mint}/report")
    if not report or not isinstance(report, dict):
        log.warning("RugCheck report unavailable: %s", token_mint)
        return None
    return report
