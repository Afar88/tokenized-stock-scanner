#!/usr/bin/env python3
"""
Stage 1 — Executable Quote Verification & Hyperliquid L2 Order-Book Walker.

Zero external dependencies (Python stdlib only):
  - Hyperliquid `l2Book` VWAP fill simulator (bids for short entry, asks for cover),
    retried once on failure, cached per coin per scan
  - Executable aggregator quotes with an ordered fallback chain per network:
        solana            : jupiter_lite -> raydium -> lifi
        ethereum/base/bsc : kyberswap    -> velora  -> lifi
    Every quote records `quoteSource`. If every executable source fails, the
    caller may fall back to a DexScreener price, but that route is marked
    `quoteSource="dexscreener_estimate"`, `executable=False` and can never be
    entered (paper or live).
  - Simple per-host throttling (minimum interval) and backoff on HTTP 429/5xx,
    so a thread pool can quote every eligible route without hammering one API.

All sources are free and keyless (verified live 2026-12-28; see README).
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

# Canonical stablecoins used as input/output for executable aggregator quotes
STABLES: dict[str, dict[str, Any]] = {
    "solana": {
        "symbol": "USDC",
        "address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "decimals": 6,
    },
    "base": {
        "symbol": "USDC",
        "address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "decimals": 6,
    },
    "ethereum": {
        "symbol": "USDC",
        "address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
        "decimals": 6,
    },
    "bsc": {
        "symbol": "USDT",
        "address": "0x55d398326f99059fF775485246999027B3197955",
        "decimals": 18,
    },
}

DEFAULT_DECIMALS = {
    "solana": 8,
    "base": 8,
    "ethereum": 18,
    "bsc": 18,
}

EVM_CHAIN_IDS = {"ethereum": 1, "bsc": 56, "base": 8453}
LIFI_CHAIN_KEYS = {"solana": "SOL", "ethereum": "1", "bsc": "56", "base": "8453"}
SOLANA_GAS_USD = 0.01
# Fallback gas estimate (USD) when a source returns no gas figure
DEFAULT_GAS_USD = {"solana": 0.02, "base": 0.05, "bsc": 0.10, "ethereum": 3.50}

JUPITER_QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote"
RAYDIUM_QUOTE_URL = "https://transaction-v1.raydium.io/compute/swap-base-in"
VELORA_PRICES_URL = "https://api.paraswap.io/prices"
LIFI_QUOTE_URL = "https://li.quest/v1/quote"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
KYBERSWAP_CLIENT_ID = "tokenized-stock-scanner"
# LI.FI needs a sender address to build a quote; a burn address is enough for pricing.
LIFI_EVM_FROM = "0x000000000000000000000000000000000000dEaD"
LIFI_SOL_FROM = "11111111111111111111111111111111"

# Ordered fallback chains per network (first source that returns a quote wins)
QUOTE_SOURCE_ORDER: dict[str, list[str]] = {
    "solana": ["jupiter_lite", "raydium", "lifi"],
    "ethereum": ["kyberswap", "velora", "lifi"],
    "base": ["kyberswap", "velora", "lifi"],
    "bsc": ["kyberswap", "velora", "lifi"],
}

DEXSCREENER_ESTIMATE = "dexscreener_estimate"
HTTP_TIMEOUT_S = 8


# --------------------------------------------------------------------------- #
# HTTP with per-host throttle + backoff
# --------------------------------------------------------------------------- #
class HostBackoff(Exception):
    """Raised instead of calling a host that is cooling down after 429/5xx."""


class HostLimiter:
    """
    Per-host minimum spacing between requests plus exponential backoff after
    HTTP 429/5xx. A host in backoff is skipped immediately (HostBackoff) so the
    caller moves on to the next fallback source instead of sleeping.
    """

    DEFAULT_INTERVALS = {
        "lite-api.jup.ag": 1.0,          # Jupiter Lite: ~60 req/min free tier
        "transaction-v1.raydium.io": 0.3,
        "aggregator-api.kyberswap.com": 0.5,   # 0.25s drew HTTP 429s in a live run
        "api.paraswap.io": 0.5,
        "li.quest": 1.0,                  # keyless LI.FI is tightly rate limited
        "api.hyperliquid.xyz": 0.1,
    }

    def __init__(self, intervals: dict[str, float] | None = None, max_backoff_s: float = 30.0,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.intervals = dict(self.DEFAULT_INTERVALS)
        if intervals:
            self.intervals.update(intervals)
        self.max_backoff_s = max_backoff_s
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_slot: dict[str, float] = {}
        self._backoff_until: dict[str, float] = {}
        self._backoff_len: dict[str, float] = {}

    def acquire(self, host: str) -> None:
        with self._lock:
            now = self._clock()
            if self._backoff_until.get(host, 0.0) > now:
                raise HostBackoff(host)
            slot = max(now, self._next_slot.get(host, 0.0))
            self._next_slot[host] = slot + self.intervals.get(host, 0.2)
            wait = slot - now
        if wait > 0:
            self._sleep(wait)

    def penalize(self, host: str) -> float:
        with self._lock:
            length = min(self.max_backoff_s, max(2.0, self._backoff_len.get(host, 0.0) * 2))
            self._backoff_len[host] = length
            self._backoff_until[host] = self._clock() + length
            return length

    def reward(self, host: str) -> None:
        with self._lock:
            self._backoff_len.pop(host, None)


LIMITER = HostLimiter()


def _request_json(req: urllib.request.Request, timeout: int) -> Any:
    host = urllib.parse.urlparse(req.full_url).hostname or ""
    LIMITER.acquire(host)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429 or e.code >= 500:
            LIMITER.penalize(host)
        raise
    LIMITER.reward(host)
    return data


def _http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = HTTP_TIMEOUT_S) -> Any:
    hdrs = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    return _request_json(urllib.request.Request(url, headers=hdrs), timeout)


def _http_post_json(url: str, payload: dict[str, Any], timeout: int = HTTP_TIMEOUT_S) -> Any:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    return _request_json(req, timeout)


# --------------------------------------------------------------------------- #
# Hyperliquid l2Book
# --------------------------------------------------------------------------- #
def walk_l2_book(
    levels: list[dict[str, Any]], size_usd: float
) -> dict[str, Any]:
    """
    Walk one side of an L2 order book to simulate a market/IOC fill of `size_usd`.

    Each level has string keys: `px` (price), `sz` (base asset quantity).
    Returns VWAP fill price, base quantity filled, slippage vs top-of-book (bps),
    and any unfilled USD amount.
    """
    if not levels or size_usd <= 0:
        return {
            "vwap": 0.0,
            "bestPx": 0.0,
            "qty": 0.0,
            "filledUsd": 0.0,
            "unfilledUsd": max(0.0, size_usd),
            "slippageBps": 0.0,
            "levelsUsed": 0,
        }

    best_px = float(levels[0]["px"])
    remaining_usd = float(size_usd)
    total_qty = 0.0
    total_usd = 0.0
    used = 0

    for lvl in levels:
        px = float(lvl["px"])
        sz = float(lvl["sz"])
        if px <= 0 or sz <= 0:
            continue
        lvl_usd = px * sz
        used += 1
        if lvl_usd >= remaining_usd:
            take_qty = remaining_usd / px
            total_qty += take_qty
            total_usd += remaining_usd
            remaining_usd = 0.0
            break
        total_qty += sz
        total_usd += lvl_usd
        remaining_usd -= lvl_usd

    vwap = (total_usd / total_qty) if total_qty > 0 else 0.0
    slippage_bps = (abs(vwap - best_px) / best_px * 10_000.0) if (best_px > 0 and vwap > 0) else 0.0

    return {
        "vwap": round(vwap, 6),
        "bestPx": round(best_px, 6),
        "qty": round(total_qty, 8),
        "filledUsd": round(total_usd, 2),
        "unfilledUsd": round(remaining_usd, 2),
        "slippageBps": round(slippage_bps, 2),
        "levelsUsed": used,
    }


def walk_l2_book_qty(levels: list[dict[str, Any]], qty: float) -> dict[str, Any]:
    """
    Walk one side of an L2 book for a base-asset quantity (e.g. covering a short
    of `qty` shares on the asks). Returns VWAP, filled/unfilled qty, USD cost.
    """
    if not levels or qty <= 0:
        return {"vwap": 0.0, "bestPx": 0.0, "qty": 0.0, "filledUsd": 0.0,
                "unfilledQty": max(0.0, qty), "slippageBps": 0.0, "levelsUsed": 0}
    best_px = float(levels[0]["px"])
    remaining = float(qty)
    got = usd = 0.0
    used = 0
    for lvl in levels:
        px, sz = float(lvl["px"]), float(lvl["sz"])
        if px <= 0 or sz <= 0:
            continue
        used += 1
        take = min(sz, remaining)
        got += take
        usd += take * px
        remaining -= take
        if remaining <= 1e-12:
            remaining = 0.0
            break
    vwap = usd / got if got > 0 else 0.0
    slip = (abs(vwap - best_px) / best_px * 10_000.0) if (best_px > 0 and vwap > 0) else 0.0
    return {"vwap": round(vwap, 6), "bestPx": round(best_px, 6), "qty": round(got, 8),
            "filledUsd": round(usd, 2), "unfilledQty": round(remaining, 8),
            "slippageBps": round(slip, 2), "levelsUsed": used}


def fetch_hl_l2_book(
    coin: str,
    retries: int = 1,
    post_fn: Callable[[str, dict[str, Any]], Any] | None = None,
    retry_delay_s: float = 0.5,
) -> dict[str, Any] | None:
    """
    Fetch the raw Hyperliquid `l2Book` for `coin` ({"bids": [...], "asks": [...]}).
    A failed or one-sided book is retried `retries` times; returns None if it
    still fails (callers then skip the route with HL_L2BOOK_UNAVAILABLE).
    """
    post = post_fn or _http_post_json
    for attempt in range(retries + 1):
        try:
            book = post(HL_INFO_URL, {"type": "l2Book", "coin": coin})
            levels = (book or {}).get("levels") or [[], []]
            bids = levels[0] if len(levels) > 0 else []
            asks = levels[1] if len(levels) > 1 else []
            if bids and asks:
                return {"coin": coin, "bids": bids, "asks": asks, "attempts": attempt + 1}
        except Exception:
            pass
        if attempt < retries and retry_delay_s > 0:
            time.sleep(retry_delay_s)
    return None


def hl_fill_from_book(book: dict[str, Any], side: str, size_usd: float) -> dict[str, Any]:
    bids, asks = book["bids"], book["asks"]
    best_bid = float(bids[0]["px"])
    best_ask = float(asks[0]["px"])
    mid = (best_bid + best_ask) / 2.0
    spread_bps = ((best_ask - best_bid) / mid * 10_000.0) if mid > 0 else 0.0
    fill = walk_l2_book(bids if side == "sell" else asks, size_usd)
    return {
        "source": "hl_l2Book",
        "coin": book["coin"],
        "side": side,
        "bestBid": best_bid,
        "bestAsk": best_ask,
        "mid": round(mid, 6),
        "spreadBps": round(spread_bps, 2),
        **fill,
    }


def fetch_hl_l2_fill(coin: str, side: str, size_usd: float, retries: int = 1,
                     post_fn: Callable[[str, dict[str, Any]], Any] | None = None) -> dict[str, Any] | None:
    """
    Fetch live Hyperliquid `l2Book` for `coin` (retry once) and compute true fill price.
    side='sell' (short entry) walks bids; side='buy' (cover short) walks asks.
    """
    book = fetch_hl_l2_book(coin, retries=retries, post_fn=post_fn)
    return hl_fill_from_book(book, side, size_usd) if book else None


class HLBookCache:
    """Fetch each coin's l2Book at most once per scan (with one retry)."""

    def __init__(self, retries: int = 1, post_fn: Callable[[str, dict[str, Any]], Any] | None = None,
                 retry_delay_s: float = 0.5):
        self.retries = retries
        self.post_fn = post_fn
        self.retry_delay_s = retry_delay_s
        self._books: dict[str, dict[str, Any] | None] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, coin: str) -> dict[str, Any] | None:
        with self._guard:
            lock = self._locks.setdefault(coin, threading.Lock())
        with lock:
            if coin not in self._books:
                self._books[coin] = fetch_hl_l2_book(
                    coin, retries=self.retries, post_fn=self.post_fn, retry_delay_s=self.retry_delay_s
                )
            return self._books[coin]


# --------------------------------------------------------------------------- #
# Raw aggregator sources. Each returns (out_raw:int, gas_usd:float|None,
# route:str, impact_pct:float|None) for an exact-in swap, or raises.
# --------------------------------------------------------------------------- #
RawQuote = tuple[int, "float | None", str, "float | None"]


def _src_jupiter_lite(chain: str, token_in: str, token_out: str, amount_raw: int) -> RawQuote:
    if chain != "solana":
        raise ValueError("jupiter_lite is solana-only")
    params = urllib.parse.urlencode(
        {"inputMint": token_in, "outputMint": token_out, "amount": amount_raw, "slippageBps": 50}
    )
    q = _http_get_json(f"{JUPITER_QUOTE_URL}?{params}")
    routes = [(r.get("swapInfo") or {}).get("label", "dex") for r in (q.get("routePlan") or [])]
    impact = q.get("priceImpactPct")
    return (
        int(q.get("outAmount") or 0),
        SOLANA_GAS_USD,
        " -> ".join(dict.fromkeys(routes)) if routes else "jupiter",
        float(impact) * 100.0 if impact not in (None, "") else None,
    )


def _src_raydium(chain: str, token_in: str, token_out: str, amount_raw: int) -> RawQuote:
    if chain != "solana":
        raise ValueError("raydium is solana-only")
    params = urllib.parse.urlencode(
        {"inputMint": token_in, "outputMint": token_out, "amount": amount_raw,
         "slippageBps": 50, "txVersion": "V0"}
    )
    res = _http_get_json(f"{RAYDIUM_QUOTE_URL}?{params}")
    if not res.get("success"):
        raise ValueError(f"raydium: {res.get('msg') or 'no route'}")
    d = res.get("data") or {}
    impact = d.get("priceImpactPct")
    return int(d.get("outputAmount") or 0), SOLANA_GAS_USD, "raydium", float(impact) if impact is not None else None


def _src_kyberswap(chain: str, token_in: str, token_out: str, amount_raw: int) -> RawQuote:
    if chain not in EVM_CHAIN_IDS:
        raise ValueError("kyberswap is EVM-only")
    params = urllib.parse.urlencode({"tokenIn": token_in, "tokenOut": token_out, "amountIn": str(amount_raw)})
    res = _http_get_json(
        f"https://aggregator-api.kyberswap.com/{chain}/api/v1/routes?{params}",
        headers={"x-client-id": KYBERSWAP_CLIENT_ID},
    )
    rs = ((res.get("data") or {}).get("routeSummary")) or {}
    dexes = [step.get("exchange") for hop in (rs.get("route") or []) for step in hop if step.get("exchange")]
    gas = rs.get("gasUsd")
    return (
        int(rs.get("amountOut") or 0),
        float(gas) if gas not in (None, "") else None,
        " -> ".join(dict.fromkeys(dexes)) if dexes else "kyberswap",
        None,
    )


def _src_velora(chain: str, token_in: str, token_out: str, amount_raw: int,
                in_decimals: int = 18, out_decimals: int = 18) -> RawQuote:
    if chain not in EVM_CHAIN_IDS:
        raise ValueError("velora is EVM-only")
    params = urllib.parse.urlencode(
        {"srcToken": token_in, "destToken": token_out, "amount": str(amount_raw),
         "srcDecimals": in_decimals, "destDecimals": out_decimals, "side": "SELL",
         "network": EVM_CHAIN_IDS[chain], "version": "6.2"}
    )
    pr = (_http_get_json(f"{VELORA_PRICES_URL}?{params}") or {}).get("priceRoute") or {}
    if pr.get("maxImpactReached"):
        raise ValueError("velora: max impact reached")
    dexes = [
        se.get("exchange")
        for br in (pr.get("bestRoute") or [])
        for sw in (br.get("swaps") or [])
        for se in (sw.get("swapExchanges") or [])
        if se.get("exchange")
    ]
    gas = pr.get("gasCostUSD")
    return (
        int(pr.get("destAmount") or 0),
        float(gas) if gas not in (None, "") else None,
        " -> ".join(dict.fromkeys(dexes)) if dexes else "velora",
        None,
    )


def _src_lifi(chain: str, token_in: str, token_out: str, amount_raw: int) -> RawQuote:
    if chain not in LIFI_CHAIN_KEYS:
        raise ValueError("lifi: unsupported chain")
    key = LIFI_CHAIN_KEYS[chain]
    params = urllib.parse.urlencode(
        {"fromChain": key, "toChain": key, "fromToken": token_in, "toToken": token_out,
         "fromAmount": str(amount_raw),
         "fromAddress": LIFI_SOL_FROM if chain == "solana" else LIFI_EVM_FROM}
    )
    q = _http_get_json(f"{LIFI_QUOTE_URL}?{params}")
    est = q.get("estimate") or {}
    gas_usd = sum(float(g.get("amountUSD") or 0) for g in (est.get("gasCosts") or []))
    # LI.FI's fixed fee is "included" in toAmount, so the quote is already net of it.
    return (
        int(est.get("toAmount") or 0),
        gas_usd if est.get("gasCosts") else None,
        f"lifi:{q.get('tool') or 'route'}",
        None,
    )


SOURCES: dict[str, Callable[..., RawQuote]] = {
    "jupiter_lite": _src_jupiter_lite,
    "raydium": _src_raydium,
    "kyberswap": _src_kyberswap,
    "velora": _src_velora,
    "lifi": _src_lifi,
}


def _call_source(name: str, fn: Callable[..., RawQuote], chain: str, token_in: str, token_out: str,
                 amount_raw: int, in_dec: int, out_dec: int) -> RawQuote:
    if name == "velora":
        return fn(chain, token_in, token_out, amount_raw, in_dec, out_dec)
    return fn(chain, token_in, token_out, amount_raw)


def _err_text(e: Exception) -> str:
    if isinstance(e, HostBackoff):
        return "host_backoff"
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return f"{type(e).__name__}: {str(e)[:80]}"


def fetch_quote_with_fallback(
    chain: str,
    token_address: str,
    token_decimals: int | None,
    side: str,
    size_usd: float | None = None,
    qty: float | None = None,
    sources: list[tuple[str, Callable[..., RawQuote]]] | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """
    Executable quote with ordered fallback. side='buy': stable(size_usd) -> token;
    side='sell': token(qty) -> stable. Returns (quote|None, attempts) where each
    attempt is {"source", "ok", "error"} in the order tried.
    """
    if chain not in STABLES:
        return None, [{"source": "-", "ok": False, "error": f"unsupported chain {chain}"}]
    stable = STABLES[chain]
    dec = token_decimals if token_decimals is not None else DEFAULT_DECIMALS.get(chain, 18)
    if side == "buy":
        token_in, token_out = stable["address"], token_address
        in_dec, out_dec = stable["decimals"], dec
        amount_raw = int(round(float(size_usd or 0) * (10 ** in_dec)))
    else:
        token_in, token_out = token_address, stable["address"]
        in_dec, out_dec = dec, stable["decimals"]
        amount_raw = int(round(float(qty or 0) * (10 ** in_dec)))
    if amount_raw <= 0:
        return None, [{"source": "-", "ok": False, "error": "zero amount"}]

    chain_sources = sources if sources is not None else [
        (n, SOURCES[n]) for n in QUOTE_SOURCE_ORDER.get(chain, [])
    ]
    attempts: list[dict[str, Any]] = []
    for name, fn in chain_sources:
        try:
            out_raw, gas_usd, route, impact = _call_source(
                name, fn, chain, token_in, token_out, amount_raw, in_dec, out_dec
            )
            if int(out_raw) <= 0:
                raise ValueError("no output amount")
        except Exception as e:  # noqa: BLE001 - any failure moves to the next source
            attempts.append({"source": name, "ok": False, "error": _err_text(e)})
            continue
        attempts.append({"source": name, "ok": True, "error": None})
        in_amt = amount_raw / (10 ** in_dec)
        out_amt = int(out_raw) / (10 ** out_dec)
        if side == "buy":
            eff_px, q_qty, usd_amt = in_amt / out_amt, out_amt, in_amt
        else:
            eff_px, q_qty, usd_amt = out_amt / in_amt, in_amt, out_amt
        gas = float(gas_usd) if gas_usd is not None else DEFAULT_GAS_USD.get(chain, 0.25)
        return (
            {
                "source": name,
                "quoteSource": name,
                "executable": True,
                "chain": chain,
                "side": side,
                "stable": stable["symbol"],
                "sizeUsd": round(usd_amt, 2),
                "qty": round(q_qty, 8),
                "effectivePx": round(eff_px, 6),
                "gasUsd": round(gas, 4),
                "gasEstimated": gas_usd is None,
                "priceImpactPct": round(impact, 4) if impact is not None else None,
                "route": route,
                "fallbackUsed": len(attempts) > 1,
            },
            attempts,
        )
    return None, attempts


def fetch_dex_buy_quote(chain: str, token_address: str, token_decimals: int | None,
                        size_usd: float) -> dict[str, Any] | None:
    """Executable BUY quote (stable -> token) with per-chain fallback."""
    q, _ = fetch_quote_with_fallback(chain, token_address, token_decimals, "buy", size_usd=size_usd)
    return q


def fetch_dex_sell_quote(chain: str, token_address: str, token_decimals: int | None,
                         qty: float, prefer_source: str | None = None) -> dict[str, Any] | None:
    """
    Executable SELL quote (token -> stable) with per-chain fallback. `qty` is the
    RAW token amount. `prefer_source` (the aggregator the position was bought
    through) is tried first so the exit is priced on the same route family.
    """
    order = list(QUOTE_SOURCE_ORDER.get(chain, []))
    if prefer_source in order:
        order.remove(prefer_source)
        order.insert(0, prefer_source)
    sources = [(n, SOURCES[n]) for n in order if n in SOURCES]
    q, _ = fetch_quote_with_fallback(chain, token_address, token_decimals, "sell", qty=qty,
                                     sources=sources or None)
    return q


def quote_position_exit(
    position: dict[str, Any],
    book: dict[str, Any] | None,
    multiplier: float | None = None,
    sell_quote_fn: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """
    Executable exit quote for one open paper position:
      - spot leg: sell the RAW token qty through the aggregator it was bought on
        (fallbacks after), so price impact is charged on the way out too;
      - perp leg: cover the short (share qty) by walking the HL l2Book ASKS.
    Returns None when either leg cannot be priced (the caller treats the
    position as STALE and freezes exits and funding accrual).
    """
    sell_fn = sell_quote_fn or fetch_dex_sell_quote
    mult = float(multiplier or position.get("multiplier") or 1.0)
    raw_qty = float(position.get("raw_qty") or 0.0) or (float(position["qty"]) / mult)
    share_qty = float(position["qty"])
    try:
        sq = sell_fn(position["chain"], position["address"], position.get("decimals"), raw_qty,
                     prefer_source=position.get("quote_source"))
    except TypeError:  # simple fakes without prefer_source
        sq = sell_fn(position["chain"], position["address"], position.get("decimals"), raw_qty)
    except Exception:
        sq = None
    if not sq or float(sq.get("sizeUsd") or 0) <= 0 or not book or not book.get("asks"):
        return None
    cover = walk_l2_book_qty(book["asks"], share_qty)
    if cover["vwap"] <= 0 or cover["unfilledQty"] > share_qty * 0.05:
        return None
    sell_usd = float(sq["sizeUsd"])
    return {
        "spotSellUsd": round(sell_usd, 4),
        "spotSellPxRaw": float(sq["effectivePx"]),
        "spotSellPx": round(float(sq["effectivePx"]) / mult, 6),   # per share
        "spotGasUsd": float(sq.get("gasUsd") or 0.0),
        "spotSource": sq.get("quoteSource"),
        "spotImpactPct": sq.get("priceImpactPct"),
        "hlCoverPx": cover["vwap"],
        "hlCoverSlippageBps": cover["slippageBps"],
        "multiplier": mult,
        "rawQty": raw_qty,
    }


# --------------------------------------------------------------------------- #
# Route verification
# --------------------------------------------------------------------------- #
def quote_spot_vs_hl_route(
    ticker: str,
    token_entry: dict[str, Any],
    hl_coin: str,
    size_usd: float,
    hl_fee_bps: float = 9.0,
    funding_apr_pct: float = 0.0,
    funding_info: dict[str, Any] | None = None,
    hl_fee_source: str = "default",
    dex_price_estimate: float | None = None,
    hl_book_cache: HLBookCache | None = None,
    buy_quote_fn: Callable[..., tuple[dict[str, Any] | None, list[dict[str, Any]]]] | None = None,
    multiplier_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Price a Spot-Buy + Hyperliquid-Short route from executable data:
      1) Executable buy quote, primary then fallbacks (see QUOTE_SOURCE_ORDER)
      2) Hyperliquid `l2Book` VWAP short fill (retried once)

    Share multiplier: aggregators price RAW tokens, the perp is per SHARE. With
    `multiplier_info={"multiplier": m, ...}` the route carries
      buyPxRaw = raw aggregator price, buyPx = buyPxRaw / m (per share),
      rawQty = raw tokens bought,  qty = rawQty * m (shares = hedge size),
    and the gross spread is computed per share. When `multiplier_info` is given
    but its multiplier is unknown the route is priced at m=1 for display and
    blocked with MULTIPLIER_UNKNOWN. Without `multiplier_info` (legacy callers)
    m=1 is assumed silently.

    Always returns a route dict. Non-enterable routes carry `skipReason`:
      - NON_EXECUTABLE_QUOTE: every executable source failed; priced from the
        DexScreener estimate (`quoteSource=dexscreener_estimate`, executable=False)
        or not priced at all when no estimate was available
      - HL_L2BOOK_UNAVAILABLE / HL_L2BOOK_THIN: no usable short fill
    """
    chain = token_entry["chain"]
    quote_fn = buy_quote_fn or fetch_quote_with_fallback
    dex_q, attempts = quote_fn(chain, token_entry["address"], token_entry.get("decimals"), "buy",
                               size_usd=size_usd)

    base: dict[str, Any] = {
        "ticker": ticker,
        "issuer": token_entry["issuer"],
        "symbol": token_entry["symbol"],
        "chain": chain,
        "address": token_entry["address"],
        "decimals": token_entry.get("decimals", DEFAULT_DECIMALS.get(chain, 18)),
        "hlCoin": hl_coin,
        "sizeUsd": round(size_usd, 2),
        "quoteAttempts": attempts,
        "hlFeeBps": round(hl_fee_bps, 4),
        "hlFeePct": round(hl_fee_bps / 100.0, 4),
        "hlFeeUsd": round(size_usd * hl_fee_bps / 10_000.0, 4),
        "hlFeeSource": hl_fee_source,
        "fundingAprPct": round(funding_apr_pct, 2),
        **(funding_info or {}),
    }
    skip: str | None = None

    mult = 1.0
    if multiplier_info is not None:
        m = multiplier_info.get("multiplier")
        if m and float(m) > 0:
            mult = float(m)
        base["multiplierFlags"] = list(multiplier_info.get("flags") or [])
        base["multiplierSource"] = multiplier_info.get("source")
    base["multiplier"] = round(mult, 12)

    if dex_q and dex_q.get("effectivePx", 0) > 0:
        base.update({
            "quoteSource": dex_q["quoteSource"],
            "executable": True,
            "fallbackUsed": bool(dex_q.get("fallbackUsed")),
            "rawQty": dex_q["qty"],
            "qty": round(float(dex_q["qty"]) * mult, 8),
            "buyPxRaw": round(dex_q["effectivePx"], 6),
            "buyPx": round(dex_q["effectivePx"] / mult, 4),
            "priceImpactPct": dex_q.get("priceImpactPct"),
            "buySource": dex_q["quoteSource"],
            "buyRoute": dex_q["route"],
            "gasUsd": round(dex_q["gasUsd"], 4),
        })
    elif dex_price_estimate and dex_price_estimate > 0:
        gas = DEFAULT_GAS_USD.get(chain, 0.25)
        base.update({
            "quoteSource": DEXSCREENER_ESTIMATE,
            "executable": False,
            "fallbackUsed": True,
            "rawQty": round(size_usd / dex_price_estimate, 8),
            "qty": round(size_usd / dex_price_estimate * mult, 8),
            "buyPxRaw": round(dex_price_estimate, 6),
            "buyPx": round(dex_price_estimate / mult, 4),
            "buySource": DEXSCREENER_ESTIMATE,
            "buyRoute": "dexscreener mid (not executable)",
            "gasUsd": gas,
        })
        skip = "NON_EXECUTABLE_QUOTE"
    else:
        base.update({"quoteSource": None, "executable": False, "fallbackUsed": True,
                     "buyPx": None, "buySource": None, "gasUsd": None})
        skip = "NON_EXECUTABLE_QUOTE"

    book = (hl_book_cache.get(hl_coin) if hl_book_cache else fetch_hl_l2_book(hl_coin))
    hl_fill = hl_fill_from_book(book, "sell", size_usd) if book else None
    if not hl_fill or hl_fill["vwap"] <= 0:
        skip = skip or "HL_L2BOOK_UNAVAILABLE"
        hl_fill = None
    elif hl_fill["unfilledUsd"] > size_usd * 0.05:
        skip = skip or "HL_L2BOOK_THIN"

    if hl_fill:
        base.update({
            "hlShortVwap": round(hl_fill["vwap"], 4),
            "hlBestBid": hl_fill["bestBid"],
            "hlBestAsk": hl_fill["bestAsk"],
            "hlSpreadBps": hl_fill["spreadBps"],
            "hlSlippageBps": hl_fill["slippageBps"],
            "hlLevelsUsed": hl_fill["levelsUsed"],
        })
    else:
        base["hlShortVwap"] = None

    if base.get("buyPx") and hl_fill:
        buy_px = float(base["buyPx"])
        gross_pct = (hl_fill["vwap"] - buy_px) / buy_px * 100.0
        gas_pct = (float(base["gasUsd"]) / size_usd) * 100.0
        # DEX swap fee & price impact are already baked into an executable effectivePx
        total_cost_pct = base["hlFeePct"] + gas_pct
        net = gross_pct - total_cost_pct
        base.update({
            "gasPct": round(gas_pct, 3),
            "grossSpreadPct": round(gross_pct, 3),
            "totalCostPct": round(total_cost_pct, 3),
            "netEntryPct": round(net, 3),
            "netEntryUsd": round(size_usd * net / 100.0, 2),
        })
    else:
        base.update({"gasPct": None, "grossSpreadPct": None, "totalCostPct": None,
                     "netEntryPct": None, "netEntryUsd": None})

    if multiplier_info is not None and not multiplier_info.get("multiplier"):
        skip = skip or "MULTIPLIER_UNKNOWN"

    base["verified"] = base["executable"] and skip is None
    base["skipReason"] = skip
    return base


def verify_spot_vs_hl_route(
    ticker: str,
    token_entry: dict[str, Any],
    hl_coin: str,
    size_usd: float,
    hl_fee_bps: float = 9.0,
    funding_apr_pct: float = 0.0,
    funding_info: dict[str, Any] | None = None,
    hl_fee_source: str = "default",
) -> dict[str, Any] | None:
    """Back-compat wrapper: only fully executable, HL-filled routes (else None)."""
    r = quote_spot_vs_hl_route(ticker, token_entry, hl_coin, size_usd, hl_fee_bps,
                               funding_apr_pct, funding_info, hl_fee_source)
    return r if r["verified"] else None
