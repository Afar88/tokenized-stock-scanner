#!/usr/bin/env python3
"""
Stage 1 — Executable Quote Verification & Hyperliquid L2 Order-Book Walker.

Zero external dependencies (Python stdlib only):
  - Hyperliquid `l2Book` VWAP fill simulator (bids for short entry, asks for cover)
  - Jupiter Lite Quote API (Solana: USDC <-> xStocks)
  - KyberSwap Aggregator API (Ethereum/Base/BSC: USDC/USDT <-> tokenized stock)
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Any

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

JUPITER_QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote"
KYBERSWAP_CLIENT_ID = "tokenized-stock-scanner"


def _http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = 10) -> Any:
    hdrs = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, payload: dict[str, Any], timeout: int = 10) -> Any:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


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


def fetch_hl_l2_fill(coin: str, side: str, size_usd: float) -> dict[str, Any] | None:
    """
    Fetch live Hyperliquid `l2Book` for `coin` and compute true fill price.
    side='sell' (short entry) walks bids; side='buy' (cover short) walks asks.
    """
    try:
        book = _http_post_json(
            "https://api.hyperliquid.xyz/info",
            {"type": "l2Book", "coin": coin},
        )
        levels = book.get("levels") or [[], []]
        bids = levels[0] if len(levels) > 0 else []
        asks = levels[1] if len(levels) > 1 else []
        if not bids or not asks:
            return None
        best_bid = float(bids[0]["px"])
        best_ask = float(asks[0]["px"])
        mid = (best_bid + best_ask) / 2.0
        spread_bps = ((best_ask - best_bid) / mid * 10_000.0) if mid > 0 else 0.0

        fill = walk_l2_book(bids if side == "sell" else asks, size_usd)
        return {
            "source": "hl_l2Book",
            "coin": coin,
            "side": side,
            "bestBid": best_bid,
            "bestAsk": best_ask,
            "mid": round(mid, 6),
            "spreadBps": round(spread_bps, 2),
            **fill,
        }
    except Exception:
        return None


def fetch_jupiter_buy_quote(
    token_address: str,
    token_decimals: int,
    size_usd: float,
    slippage_bps: int = 50,
) -> dict[str, Any] | None:
    """Executable Solana BUY quote: USDC -> tokenized stock via Jupiter Lite."""
    stable = STABLES["solana"]
    amount_in_raw = int(round(size_usd * (10 ** stable["decimals"])))
    params = urllib.parse.urlencode(
        {
            "inputMint": stable["address"],
            "outputMint": token_address,
            "amount": amount_in_raw,
            "slippageBps": slippage_bps,
        }
    )
    try:
        q = _http_get_json(f"{JUPITER_QUOTE_URL}?{params}")
        out_raw = int(q.get("outAmount") or 0)
        if out_raw <= 0:
            return None
        qty = out_raw / (10 ** token_decimals)
        eff_px = size_usd / qty if qty > 0 else 0.0
        impact_pct = float(q.get("priceImpactPct") or 0) * 100.0
        routes = [
            (r.get("swapInfo") or {}).get("label", "dex")
            for r in (q.get("routePlan") or [])
        ]
        return {
            "source": "jupiter",
            "chain": "solana",
            "side": "buy",
            "stable": stable["symbol"],
            "sizeUsd": round(size_usd, 2),
            "qty": round(qty, 8),
            "effectivePx": round(eff_px, 6),
            "gasUsd": 0.01,
            "priceImpactPct": round(impact_pct, 4),
            "route": " -> ".join(dict.fromkeys(routes)) if routes else "jupiter",
        }
    except Exception:
        return None


def fetch_jupiter_sell_quote(
    token_address: str,
    token_decimals: int,
    qty: float,
    slippage_bps: int = 50,
) -> dict[str, Any] | None:
    """Executable Solana SELL quote: tokenized stock -> USDC via Jupiter Lite."""
    stable = STABLES["solana"]
    amount_in_raw = int(round(qty * (10 ** token_decimals)))
    if amount_in_raw <= 0:
        return None
    params = urllib.parse.urlencode(
        {
            "inputMint": token_address,
            "outputMint": stable["address"],
            "amount": amount_in_raw,
            "slippageBps": slippage_bps,
        }
    )
    try:
        q = _http_get_json(f"{JUPITER_QUOTE_URL}?{params}")
        out_raw = int(q.get("outAmount") or 0)
        if out_raw <= 0:
            return None
        out_usd = out_raw / (10 ** stable["decimals"])
        eff_px = out_usd / qty if qty > 0 else 0.0
        impact_pct = float(q.get("priceImpactPct") or 0) * 100.0
        return {
            "source": "jupiter",
            "chain": "solana",
            "side": "sell",
            "stable": stable["symbol"],
            "sizeUsd": round(out_usd, 2),
            "qty": round(qty, 8),
            "effectivePx": round(eff_px, 6),
            "gasUsd": 0.01,
            "priceImpactPct": round(impact_pct, 4),
            "route": "jupiter",
        }
    except Exception:
        return None


def fetch_kyberswap_quote(
    chain: str,
    token_in: str,
    token_out: str,
    amount_in_raw: int,
    in_decimals: int,
    out_decimals: int,
    side: str,
) -> dict[str, Any] | None:
    """Executable EVM aggregator quote (Ethereum/Base/BSC) via KyberSwap."""
    if chain not in ("ethereum", "base", "bsc") or amount_in_raw <= 0:
        return None
    params = urllib.parse.urlencode(
        {
            "tokenIn": token_in,
            "tokenOut": token_out,
            "amountIn": str(amount_in_raw),
        }
    )
    url = f"https://aggregator-api.kyberswap.com/{chain}/api/v1/routes?{params}"
    try:
        res = _http_get_json(url, headers={"x-client-id": KYBERSWAP_CLIENT_ID})
        rs = ((res.get("data") or {}).get("routeSummary")) or {}
        out_raw = int(rs.get("amountOut") or 0)
        if out_raw <= 0:
            return None
        in_amt = amount_in_raw / (10 ** in_decimals)
        out_amt = out_raw / (10 ** out_decimals)
        gas_usd = float(rs.get("gasUsd") or 0.0)

        if side == "buy":
            eff_px = (in_amt / out_amt) if out_amt > 0 else 0.0
            qty = out_amt
            usd_amt = in_amt
        else:
            eff_px = (out_amt / in_amt) if in_amt > 0 else 0.0
            qty = in_amt
            usd_amt = out_amt

        dexes = []
        for hop in (rs.get("route") or []):
            for step in hop:
                ex = step.get("exchange")
                if ex:
                    dexes.append(ex)

        return {
            "source": "kyberswap",
            "chain": chain,
            "side": side,
            "stable": STABLES[chain]["symbol"],
            "sizeUsd": round(usd_amt, 2),
            "qty": round(qty, 8),
            "effectivePx": round(eff_px, 6),
            "gasUsd": round(gas_usd, 4),
            "priceImpactPct": None,
            "route": " -> ".join(dict.fromkeys(dexes)) if dexes else "kyberswap",
        }
    except Exception:
        return None


def fetch_dex_buy_quote(
    chain: str,
    token_address: str,
    token_decimals: int | None,
    size_usd: float,
) -> dict[str, Any] | None:
    """Dispatch executable BUY quote by chain."""
    dec = token_decimals if token_decimals is not None else DEFAULT_DECIMALS.get(chain, 18)
    if chain == "solana":
        return fetch_jupiter_buy_quote(token_address, dec, size_usd)
    if chain in ("ethereum", "base", "bsc"):
        stable = STABLES[chain]
        amt_raw = int(round(size_usd * (10 ** stable["decimals"])))
        return fetch_kyberswap_quote(
            chain=chain,
            token_in=stable["address"],
            token_out=token_address,
            amount_in_raw=amt_raw,
            in_decimals=stable["decimals"],
            out_decimals=dec,
            side="buy",
        )
    return None


def fetch_dex_sell_quote(
    chain: str,
    token_address: str,
    token_decimals: int | None,
    qty: float,
) -> dict[str, Any] | None:
    """Dispatch executable SELL quote by chain."""
    dec = token_decimals if token_decimals is not None else DEFAULT_DECIMALS.get(chain, 18)
    if chain == "solana":
        return fetch_jupiter_sell_quote(token_address, dec, qty)
    if chain in ("ethereum", "base", "bsc"):
        stable = STABLES[chain]
        amt_raw = int(round(qty * (10 ** dec)))
        return fetch_kyberswap_quote(
            chain=chain,
            token_in=token_address,
            token_out=stable["address"],
            amount_in_raw=amt_raw,
            in_decimals=dec,
            out_decimals=stable["decimals"],
            side="sell",
        )
    return None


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
    """
    Fully verify a Spot-Buy + Hyperliquid-Short-Hedge route using:
      1) Real executable DEX aggregator quote (Jupiter or KyberSwap)
      2) Real Hyperliquid `l2Book` VWAP short fill price

    `hl_fee_bps` is the per-market HL taker fee (9 bps standard xyz, 0.9 bps in
    growth mode; see hl_info.select_hl_taker_bps). `funding_info` is the
    trailing-median projection from hl_info.FundingProjector; when absent,
    `funding_apr_pct` is used as the projection.
    """
    dex_q = fetch_dex_buy_quote(
        chain=token_entry["chain"],
        token_address=token_entry["address"],
        token_decimals=token_entry.get("decimals"),
        size_usd=size_usd,
    )
    if not dex_q or dex_q["effectivePx"] <= 0:
        return None

    hl_fill = fetch_hl_l2_fill(hl_coin, side="sell", size_usd=size_usd)
    if not hl_fill or hl_fill["vwap"] <= 0 or hl_fill["unfilledUsd"] > size_usd * 0.05:
        return None

    buy_px = dex_q["effectivePx"]
    short_px = hl_fill["vwap"]
    gross_pct = (short_px - buy_px) / buy_px * 100.0
    hl_fee_pct = hl_fee_bps / 100.0
    gas_pct = (dex_q["gasUsd"] / size_usd) * 100.0
    # Note: DEX swap fee & price impact are already baked into executable effectivePx!
    total_cost_pct = hl_fee_pct + gas_pct
    net_entry_pct = gross_pct - total_cost_pct

    return {
        "ticker": ticker,
        "issuer": token_entry["issuer"],
        "symbol": token_entry["symbol"],
        "chain": token_entry["chain"],
        "address": token_entry["address"],
        "decimals": token_entry.get("decimals", DEFAULT_DECIMALS.get(token_entry["chain"], 18)),
        "hlCoin": hl_coin,
        "sizeUsd": round(size_usd, 2),
        "qty": dex_q["qty"],
        "buyPx": round(buy_px, 4),
        "buySource": dex_q["source"],
        "buyRoute": dex_q["route"],
        "gasUsd": round(dex_q["gasUsd"], 4),
        "gasPct": round(gas_pct, 3),
        "hlShortVwap": round(short_px, 4),
        "hlBestBid": hl_fill["bestBid"],
        "hlBestAsk": hl_fill["bestAsk"],
        "hlSpreadBps": hl_fill["spreadBps"],
        "hlSlippageBps": hl_fill["slippageBps"],
        "hlLevelsUsed": hl_fill["levelsUsed"],
        "hlFeeUsd": round(size_usd * hl_fee_pct / 100.0, 4),
        "hlFeePct": round(hl_fee_pct, 4),
        "hlFeeBps": round(hl_fee_bps, 4),
        "hlFeeSource": hl_fee_source,
        "fundingAprPct": round(funding_apr_pct, 2),
        **(funding_info or {}),
        "grossSpreadPct": round(gross_pct, 3),
        "totalCostPct": round(total_cost_pct, 3),
        "netEntryPct": round(net_entry_pct, 3),
        "netEntryUsd": round(size_usd * net_entry_pct / 100.0, 2),
        "verified": True,
    }
