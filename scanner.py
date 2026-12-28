#!/usr/bin/env python3
"""
Tokenized Stock Arbitrage & Basis Scanner (zero external dependencies).

Fetches live on-chain DEX pools from DexScreener strictly by verified contract
address, live stock perpetual mark/oracle/funding data from Hyperliquid HIP-3
('xyz' dex), and reference US stock prices from Yahoo Finance.

Distinguishes:
  1. Same-Issuer (executable directly on-chain / same contract)
  2. Cross-Issuer (different smart contracts; NOT directly transferable)
  3. Spot-vs-Perp Basis (buy spot token + 1x short Hyperliquid xyz perp)

Filters out one-sided/stale pools by enforcing minimum liquidity, balanced
two-sided depth (estimated quote-side USD), and minimum 24h volume.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hl_info import HL_XYZ_STANDARD_TAKER_BPS, FundingProjector, is_growth_mode, select_hl_maker_bps, select_hl_taker_bps

REGISTRY_PATH = Path(__file__).parent / "tokens.json"

DEFAULT_GAS_USD = {
    "solana": 0.02,
    "base": 0.05,
    "bsc": 0.10,
    "ethereum": 3.50,
}

STABLE_QUOTES = {"USDC", "USDT", "USD1", "USDS", "DAI", "BUSD", "FDUSD"}
MAJOR_QUOTES = STABLE_QUOTES | {"SOL", "WSOL", "WETH", "ETH", "WBNB", "BNB", "CBBTC", "WBTC"}


def http_get_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_json(url: str, payload: dict[str, Any], timeout: int = 12) -> Any:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_yahoo_price(symbol: str) -> dict[str, Any] | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1d"
    try:
        data = http_get_json(url)
        meta = data["chart"]["result"][0]["meta"]
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose")
        if not price:
            return None
        return {
            "price": float(price),
            "prevClose": float(prev) if prev else None,
            "exchange": meta.get("exchangeName"),
            "currency": meta.get("currency", "USD"),
            "marketTime": meta.get("regularMarketTime"),
        }
    except Exception:
        return None


def maker_config_from_args(args: Any) -> Any:
    from maker import MakerConfig

    return MakerConfig(
        offset_pct=args.maker_offset, take_net_pct=args.maker_take_net, size_usd=args.maker_size_usd,
        max_markets=max(1, args.maker_max_markets), max_total_usd=args.maker_max_total_usd,
        max_delta_usd=args.maker_max_delta_usd, quote_ttl_min=args.maker_quote_ttl_min,
        max_hold_hours=args.maker_max_hold_hours, leverage=max(1.0, min(float(args.leverage), 5.0)),
    )


def run_maker(
    pt: Any, verified: list[dict[str, Any]], snap: dict[str, Any], args: Any, risk_ctx: Any,
    multipliers: dict[str, dict[str, Any]] | None, changed: dict[str, float], hl_by_coin: dict[str, dict[str, Any]],
    book_cache: Any, run_now: datetime,
) -> None:
    """
    Maker mode, after legacy (gap/carry) positions were updated: run the entry
    rules on every quoted route, then one maker cycle (resolve last run's
    quotes, hedge/unwind filled legs, kill switches, post new quotes).
    """
    from hl_info import fetch_candles
    from maker import MakerBook, MakerIO, run_maker_cycle
    from quotes import fetch_dex_buy_quote, fetch_dex_sell_quote, walk_l2_book_qty
    from risk_rules import INTERIM_LEVERAGE_CAPS
    from signals import get_volatility_tier

    cfg = maker_config_from_args(args)
    for r in verified:
        r["strategy"] = "maker"
    snap["riskStats"] = apply_risk_rules(
        verified, risk_ctx, store=pt, multipliers=multipliers, changed_multipliers=changed,
        hl_by_coin=hl_by_coin, min_net_pct=-1e9,
    )
    history = risk_ctx.history

    def candles(coin: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        if start_ms >= history.now_ms() - 29 * 60_000 and end_ms >= history.now_ms() - 60_000:
            cs = history.recent_candles(coin, 30)
            return [c for c in cs if int(c.get("t") or 0) >= start_ms - 60_000]
        return fetch_candles(coin, start_ms, end_ms, "1m")

    def buy_quote(obj: dict[str, Any], size_usd: float) -> dict[str, Any] | None:
        # A route quoted this run at (about) this size is reused: it IS this run's executable quote
        if obj.get("buyPxRaw") and obj.get("executable") and abs(float(obj.get("sizeUsd") or 0) - size_usd) <= 0.05 * size_usd:
            return {"effectivePx": float(obj["buyPxRaw"]), "qty": float(obj.get("rawQty") or 0),
                    "gasUsd": float(obj.get("gasUsd") or 0), "quoteSource": obj.get("quoteSource")}
        return fetch_dex_buy_quote(obj["chain"], obj["address"], obj.get("decimals"), size_usd)

    def sell_quote(p: dict[str, Any], raw_qty: float) -> dict[str, Any] | None:
        return fetch_dex_sell_quote(p["chain"], p["address"], p.get("decimals"), raw_qty, prefer_source=p.get("quote_source"))

    def cover_px(coin: str, qty: float) -> float | None:
        book = book_cache.get(coin) if book_cache else None
        if not book or not book.get("asks"):
            return None
        w = walk_l2_book_qty(book["asks"], qty)
        return w["vwap"] if w["vwap"] > 0 and w["unfilledQty"] <= qty * 0.05 else None

    def funding(coin: str, start_ms: int, end_ms: int) -> list[float] | None:
        return history.funding_rates(coin, start_ms, end_ms)

    def lev_for(ticker: str) -> float:
        tier = get_volatility_tier(ticker or "")[0]
        return max(1.0, min(cfg.leverage, INTERIM_LEVERAGE_CAPS.get(tier, 2.0)))

    io = MakerIO(candles=candles, buy_quote=buy_quote, sell_quote=sell_quote, cover_px=cover_px, funding=funding,
                 entry_blocks=lambda r: list(r.get("riskBlocks") or []),
                 derisk=lambda t: bool(risk_ctx.in_earnings_derisk(t)) if t else False)
    book = MakerBook(pt.conn)
    capital = cfg.max_total_usd * (1.0 + 1.0 / min(cfg.leverage, 2.0))  # notional + margin at the standard-tier cap
    book.set_meta("maker_capital_usd", f"{capital:.2f}")
    plan = run_maker_cycle(book, now=run_now, cfg=cfg, hl_by_coin=hl_by_coin, routes=verified,
                           session=risk_ctx.session, io=io, leverage_for=lev_for)
    pt.conn.commit()
    snap["makerPlan"] = plan
    snap["entryStats"] = {"opened": len(plan.get("taken") or []), "executorRejects": {}}


def fetch_hyperliquid_xyz() -> dict[str, dict[str, Any]]:
    try:
        res = http_post_json(
            "https://api.hyperliquid.xyz/info",
            {"type": "metaAndAssetCtxs", "dex": "xyz"},
        )
        universe = res[0].get("universe", [])
        ctxs = res[1]
        out: dict[str, dict[str, Any]] = {}
        for u, c in zip(universe, ctxs):
            name = u.get("name", "")
            mark = float(c.get("markPx") or 0)
            oracle = float(c.get("oraclePx") or 0)
            funding_hr = float(c.get("funding") or 0)
            oi_coins = float(c.get("openInterest") or 0)
            vol_24h = float(c.get("dayNtlVlm") or 0)
            taker_bps, fee_src = select_hl_taker_bps(u)
            maker_bps, _ = select_hl_maker_bps(u)
            out[name] = {
                "coin": name,
                "markPx": mark,
                "oraclePx": oracle,
                "fundingHr": funding_hr,
                # Latest hourly reading (display + funding accrual only; entry/exit use medians)
                "fundingAprPct": round(funding_hr * 24 * 365 * 100, 2),
                "fundingAprLatestPct": round(funding_hr * 24 * 365 * 100, 2),
                "growthMode": is_growth_mode(u),
                "deployerFeeScale": u.get("deployerFeeScale"),
                "hlTakerBps": taker_bps,
                "hlFeeSource": fee_src,
                "hlMakerBps": maker_bps,
                "szDecimals": int(u["szDecimals"]) if u.get("szDecimals") is not None else None,
                "midPx": float(c["midPx"]) if c.get("midPx") else None,
                "maxLeverage": float(u["maxLeverage"]) if u.get("maxLeverage") else None,
                "onlyIsolated": bool(u.get("onlyIsolated")),
                "openInterestUsd": round(oi_coins * mark, 2),
                "vol24hUsd": round(vol_24h, 2),
            }
        return out
    except Exception:
        return {}


def apply_hl_taker_override(hl_data: dict[str, dict[str, Any]], override_bps: float | None) -> None:
    """Force one HL taker fee (bps) on every market when --hl-taker-bps is given."""
    if override_bps is None:
        return
    for info in hl_data.values():
        info["hlTakerBps"] = float(override_bps)
        info["hlFeeSource"] = "override"


def hl_taker_bps_for(hl: dict[str, Any] | None, override_bps: float | None = None) -> tuple[float, str]:
    """Per-market HL taker bps from scanned data; conservative 9 bps if unknown."""
    if override_bps is not None:
        return float(override_bps), "override"
    if hl and hl.get("hlTakerBps") is not None:
        return float(hl["hlTakerBps"]), str(hl.get("hlFeeSource") or "default")
    return HL_XYZ_STANDARD_TAKER_BPS, "default"


def fetch_dex_pools_for_token(
    ticker: str, token_entry: dict[str, Any], ref_price: float | None
) -> list[dict[str, Any]]:
    addr = token_entry["address"]
    chain = token_entry["chain"]
    issuer = token_entry["issuer"]
    url = f"https://api.dexscreener.com/latest/dex/tokens/{addr}"
    try:
        data = http_get_json(url)
    except Exception:
        return []

    pools: list[dict[str, Any]] = []
    for p in data.get("pairs") or []:
        if p.get("chainId") != chain:
            continue
        bt = p.get("baseToken") or {}
        qt = p.get("quoteToken") or {}
        if (bt.get("address") or "").lower() != addr.lower():
            continue

        quote_sym = (qt.get("symbol") or "").upper()
        if quote_sym not in MAJOR_QUOTES:
            continue

        price = float(p.get("priceUsd") or 0)
        if price <= 0:
            continue
        # Sanity band around reference price to drop broken unit/pool readings
        if ref_price and (price < ref_price * 0.80 or price > ref_price * 1.20):
            continue

        liq_obj = p.get("liquidity") or {}
        liq_usd = float(liq_obj.get("usd") or 0)
        base_amt = float(liq_obj.get("base") or 0)
        quote_amt = float(liq_obj.get("quote") or 0)
        base_usd = base_amt * price
        quote_usd = max(0.0, liq_usd - base_usd) if liq_usd > 0 else 0.0
        # For stable quotes we know exact quote USD directly
        if quote_sym in STABLE_QUOTES:
            quote_usd = quote_amt

        vol_24h = float((p.get("volume") or {}).get("h24") or 0)
        txns = p.get("txns") or {}
        tx_24h = int((txns.get("h24") or {}).get("buys") or 0) + int(
            (txns.get("h24") or {}).get("sells") or 0
        )
        labels = p.get("labels") or []
        dex_label = p.get("dexId", "dex")
        if labels:
            dex_label = f"{dex_label} ({','.join(labels)})"

        balanced_ratio = (
            min(base_usd, quote_usd) / max(base_usd, quote_usd)
            if max(base_usd, quote_usd) > 0
            else 0.0
        )

        # Estimate price deviation from reference stock price
        diff_pct = ((price - ref_price) / ref_price * 100.0) if ref_price else None

        pools.append(
            {
                "ticker": ticker,
                "issuer": issuer,
                "chain": chain,
                "dex": p.get("dexId", "dex"),
                "dexLabel": dex_label,
                "symbol": bt.get("symbol") or token_entry["symbol"],
                "quote": quote_sym,
                "isStableQuote": quote_sym in STABLE_QUOTES,
                "address": addr,
                "pairAddress": p.get("pairAddress"),
                "priceUsd": round(price, 4),
                "diffVsRefPct": round(diff_pct, 3) if diff_pct is not None else None,
                "liqUsd": round(liq_usd, 2),
                "baseUsd": round(base_usd, 2),
                "quoteUsd": round(quote_usd, 2),
                "balanceRatio": round(balanced_ratio, 3),
                "vol24hUsd": round(vol_24h, 2),
                "txns24h": tx_24h,
                "url": p.get("url"),
                "isHealthy": (
                    liq_usd >= 25_000
                    and quote_usd >= 5_000
                    and base_usd >= 5_000
                    and vol_24h >= 500
                ),
            }
        )
    return pools


def estimate_slippage_pct(pool: dict[str, Any], trade_size_usd: float, side: str) -> float:
    """
    Conservative slippage heuristic using the limiting reserve side:
      slippage ≈ trade_size / (2 * effective_depth)
    CLMM pools concentrate liquidity so real slippage can be lower inside the
    active tick, or steeper if a trade sweeps past the tick edge.
    """
    depth = pool["baseUsd"] if side == "buy" else pool["quoteUsd"]
    effective = max(depth, pool["liqUsd"] * 0.15, 1.0)
    return min(25.0, (trade_size_usd / (2.0 * effective)) * 100.0)


def compute_opportunities(
    ticker_pools: dict[str, list[dict[str, Any]]],
    hl_data: dict[str, dict[str, Any]],
    registry: dict[str, Any],
    trade_size_usd: float,
    fee_bps_per_leg: float,
    min_liq_usd: float,
    min_vol_usd: float,
    min_side_usd: float,
    hl_fee_bps: float | None = None,
) -> list[dict[str, Any]]:
    """`hl_fee_bps=None` uses each market's own HL taker fee (growth-mode aware)."""
    opps: list[dict[str, Any]] = []
    fee_pct_roundtrip = (fee_bps_per_leg * 2) / 100.0

    for ticker, pools in ticker_pools.items():
        active = [
            p
            for p in pools
            if p["liqUsd"] >= min_liq_usd
            and p["vol24hUsd"] >= min_vol_usd
            and p["quoteUsd"] >= min_side_usd
            and p["baseUsd"] >= min_side_usd
        ]
        # Sort by price to compare lowest buy vs highest sell
        if len(active) >= 2:
            # 1) Best same-issuer arb (executable directly!)
            by_issuer: dict[str, list[dict[str, Any]]] = {}
            for p in active:
                by_issuer.setdefault(p["issuer"], []).append(p)
            for issuer, ipools in by_issuer.items():
                if len(ipools) < 2:
                    continue
                ipools_sorted = sorted(ipools, key=lambda x: x["priceUsd"])
                buy = ipools_sorted[0]
                sell = ipools_sorted[-1]
                if buy["pairAddress"] == sell["pairAddress"]:
                    continue
                gross_pct = (sell["priceUsd"] - buy["priceUsd"]) / buy["priceUsd"] * 100.0
                if gross_pct <= 0.05:
                    continue
                slip_buy = estimate_slippage_pct(buy, trade_size_usd, "buy")
                slip_sell = estimate_slippage_pct(sell, trade_size_usd, "sell")
                gas = (
                    DEFAULT_GAS_USD.get(buy["chain"], 0.25)
                    if buy["chain"] == sell["chain"]
                    else DEFAULT_GAS_USD.get(buy["chain"], 0.25)
                    + DEFAULT_GAS_USD.get(sell["chain"], 0.25)
                )
                gas_pct = (gas / trade_size_usd) * 100.0
                total_cost_pct = fee_pct_roundtrip + slip_buy + slip_sell + gas_pct
                net_pct = gross_pct - total_cost_pct
                opps.append(
                    {
                        "ticker": ticker,
                        "type": "same_issuer",
                        "transferable": buy["chain"] == sell["chain"],
                        "buy": {
                            "issuer": buy["issuer"],
                            "symbol": buy["symbol"],
                            "chain": buy["chain"],
                            "dex": buy["dexLabel"],
                            "quote": buy["quote"],
                            "price": buy["priceUsd"],
                            "liqUsd": buy["liqUsd"],
                            "url": buy["url"],
                        },
                        "sell": {
                            "issuer": sell["issuer"],
                            "symbol": sell["symbol"],
                            "chain": sell["chain"],
                            "dex": sell["dexLabel"],
                            "quote": sell["quote"],
                            "price": sell["priceUsd"],
                            "liqUsd": sell["liqUsd"],
                            "url": sell["url"],
                        },
                        "grossSpreadPct": round(gross_pct, 3),
                        "feePct": round(fee_pct_roundtrip, 3),
                        "slippagePct": round(slip_buy + slip_sell, 3),
                        "gasUsd": round(gas, 2),
                        "gasPct": round(gas_pct, 3),
                        "totalCostPct": round(total_cost_pct, 3),
                        "netPct": round(net_pct, 3),
                        "netUsd": round(trade_size_usd * net_pct / 100.0, 2),
                    }
                )

            # 2) Best cross-issuer dislocation (NOT directly transferable)
            by_price = sorted(active, key=lambda x: x["priceUsd"])
            cheapest = by_price[0]
            priciest = by_price[-1]
            if cheapest["issuer"] != priciest["issuer"]:
                gross_pct = (
                    (priciest["priceUsd"] - cheapest["priceUsd"])
                    / cheapest["priceUsd"]
                    * 100.0
                )
                if gross_pct > 0.05:
                    slip_buy = estimate_slippage_pct(cheapest, trade_size_usd, "buy")
                    slip_sell = estimate_slippage_pct(priciest, trade_size_usd, "sell")
                    gas = DEFAULT_GAS_USD.get(cheapest["chain"], 0.25) + DEFAULT_GAS_USD.get(
                        priciest["chain"], 0.25
                    )
                    gas_pct = (gas / trade_size_usd) * 100.0
                    total_cost_pct = fee_pct_roundtrip + slip_buy + slip_sell + gas_pct
                    net_pct = gross_pct - total_cost_pct
                    opps.append(
                        {
                            "ticker": ticker,
                            "type": "cross_issuer",
                            "transferable": False,
                            "buy": {
                                "issuer": cheapest["issuer"],
                                "symbol": cheapest["symbol"],
                                "chain": cheapest["chain"],
                                "dex": cheapest["dexLabel"],
                                "quote": cheapest["quote"],
                                "price": cheapest["priceUsd"],
                                "liqUsd": cheapest["liqUsd"],
                                "url": cheapest["url"],
                            },
                            "sell": {
                                "issuer": priciest["issuer"],
                                "symbol": priciest["symbol"],
                                "chain": priciest["chain"],
                                "dex": priciest["dexLabel"],
                                "quote": priciest["quote"],
                                "price": priciest["priceUsd"],
                                "liqUsd": priciest["liqUsd"],
                                "url": priciest["url"],
                            },
                            "grossSpreadPct": round(gross_pct, 3),
                            "feePct": round(fee_pct_roundtrip, 3),
                            "slippagePct": round(slip_buy + slip_sell, 3),
                            "gasUsd": round(gas, 2),
                            "gasPct": round(gas_pct, 3),
                            "totalCostPct": round(total_cost_pct, 3),
                            "netPct": round(net_pct, 3),
                            "netUsd": round(trade_size_usd * net_pct / 100.0, 2),
                        }
                    )

        # 3) Spot vs Hyperliquid Perp basis (buy cheapest spot, 1x short HL xyz perp)
        hl_key = registry["tickers"][ticker].get("hyperliquid")
        if active and hl_key and hl_key in hl_data:
            hl = hl_data[hl_key]
            hl_mark = hl["markPx"]
            cheapest = min(active, key=lambda x: x["priceUsd"])
            if hl_mark > 0:
                basis_pct = (hl_mark - cheapest["priceUsd"]) / cheapest["priceUsd"] * 100.0
                if abs(basis_pct) > 0.05:
                    slip_buy = estimate_slippage_pct(cheapest, trade_size_usd, "buy")
                    hl_bps, hl_src = hl_taker_bps_for(hl, hl_fee_bps)
                    fee_pct = (fee_bps_per_leg + hl_bps) / 100.0
                    gas = DEFAULT_GAS_USD.get(cheapest["chain"], 0.25)
                    gas_pct = (gas / trade_size_usd) * 100.0
                    total_cost_pct = fee_pct + slip_buy + gas_pct
                    net_pct = basis_pct - total_cost_pct
                    opps.append(
                        {
                            "ticker": ticker,
                            "type": "spot_vs_hl_perp",
                            "transferable": False,
                            "fundingAprPct": hl["fundingAprPct"],
                            "hlFeeBps": hl_bps,
                            "hlFeeSource": hl_src,
                            "buy": {
                                "issuer": cheapest["issuer"],
                                "symbol": cheapest["symbol"],
                                "chain": cheapest["chain"],
                                "dex": cheapest["dexLabel"],
                                "quote": cheapest["quote"],
                                "price": cheapest["priceUsd"],
                                "liqUsd": cheapest["liqUsd"],
                                "url": cheapest["url"],
                            },
                            "sell": {
                                "issuer": "Hyperliquid",
                                "symbol": hl_key,
                                "chain": "hyperliquid",
                                "dex": "xyz perp (1x short)",
                                "quote": "USDC",
                                "price": hl_mark,
                                "liqUsd": hl["openInterestUsd"],
                                "url": f"https://app.hyperliquid.xyz/trade/{hl_key}",
                            },
                            "grossSpreadPct": round(basis_pct, 3),
                            "feePct": round(fee_pct, 3),
                            "slippagePct": round(slip_buy, 3),
                            "gasUsd": round(gas, 2),
                            "gasPct": round(gas_pct, 3),
                            "totalCostPct": round(total_cost_pct, 3),
                            "netPct": round(net_pct, 3),
                            "netUsd": round(trade_size_usd * net_pct / 100.0, 2),
                        }
                    )

    opps.sort(key=lambda o: o["netPct"], reverse=True)
    return opps


def run_scan(
    tickers_filter: list[str] | None,
    trade_size_usd: float,
    fee_bps_per_leg: float,
    min_liq_usd: float,
    min_vol_usd: float,
    min_side_usd: float,
    hl_taker_bps: float | None = None,
) -> dict[str, Any]:
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    selected = (
        {k: v for k, v in registry["tickers"].items() if k in tickers_filter}
        if tickers_filter
        else registry["tickers"]
    )

    refs: dict[str, dict[str, Any] | None] = {}
    hl_data: dict[str, dict[str, Any]] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        fut_hl = ex.submit(fetch_hyperliquid_xyz)
        fut_refs = {t: ex.submit(fetch_yahoo_price, meta["yahoo"]) for t, meta in selected.items()}
        hl_data = fut_hl.result()
        for t, fut in fut_refs.items():
            refs[t] = fut.result()
    apply_hl_taker_override(hl_data, hl_taker_bps)

    ticker_pools: dict[str, list[dict[str, Any]]] = {t: [] for t in selected}
    tasks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for t, meta in selected.items():
            ref_price = (refs.get(t) or {}).get("price")
            for tok in meta["tokens"]:
                tasks.append(ex.submit(fetch_dex_pools_for_token, t, tok, ref_price))
        for fut in concurrent.futures.as_completed(tasks):
            rows = fut.result()
            for r in rows:
                ticker_pools[r["ticker"]].append(r)

    for t in ticker_pools:
        ticker_pools[t].sort(key=lambda x: x["liqUsd"], reverse=True)

    opps = compute_opportunities(
        ticker_pools,
        hl_data,
        registry,
        trade_size_usd=trade_size_usd,
        fee_bps_per_leg=fee_bps_per_leg,
        min_liq_usd=min_liq_usd,
        min_vol_usd=min_vol_usd,
        min_side_usd=min_side_usd,
        hl_fee_bps=hl_taker_bps,
    )

    hl_subset = {}
    for t, meta in selected.items():
        hk = meta.get("hyperliquid")
        if hk and hk in hl_data:
            hl_subset[t] = hl_data[hk]
    for extra in ("xyz:SP500", "xyz:XYZ100"):
        if extra in hl_data:
            hl_subset[extra] = hl_data[extra]

    return {
        "scannedAt": datetime.now(timezone.utc).isoformat(),
        "params": {
            "tradeSizeUsd": trade_size_usd,
            "feeBpsPerLeg": fee_bps_per_leg,
            "minLiqUsd": min_liq_usd,
            "minVolUsd": min_vol_usd,
            "minSideUsd": min_side_usd,
            "hlTakerBpsOverride": hl_taker_bps,
        },
        "references": refs,
        "hyperliquid": hl_subset,
        "tickers": {
            t: {
                "name": selected[t]["name"],
                "hyperliquid": selected[t].get("hyperliquid"),
                "tokens": selected[t]["tokens"],
                "pools": ticker_pools[t],
            }
            for t in selected
        },
        "opportunities": opps,
    }


def print_report(snapshot: dict[str, Any], top_n: int = 18) -> None:
    p = snapshot["params"]
    print(f"\n=== Tokenized Stock Arbitrage & Hyperliquid Basis Scanner ===")
    print(f"Scanned at : {snapshot['scannedAt']}")
    print(
        f"Parameters : size=${p['tradeSizeUsd']:,.0f} | DEX fee={p['feeBpsPerLeg']} bps/leg "
        f"| min liq=${p['minLiqUsd']:,.0f} | min vol=${p['minVolUsd']:,.0f} | min side=${p['minSideUsd']:,.0f}"
    )

    total_pools = sum(len(v["pools"]) for v in snapshot["tickers"].values())
    healthy_pools = sum(
        1 for v in snapshot["tickers"].values() for pool in v["pools"] if pool["isHealthy"]
    )
    print(f"Pools      : {total_pools} verified pools ({healthy_pools} healthy two-sided)")

    print("\n--- Reference Stock vs Hyperliquid (xyz) Perpetuals ---")
    print(f"{'Ticker':<8} {'US Ref':>10} {'HL Mark':>10} {'Basis':>9} {'Fund last':>10} {'OI ($M)':>10} {'HL fee':>8}")
    for t, ref in snapshot["references"].items():
        rp = ref["price"] if ref else None
        hl = snapshot["hyperliquid"].get(t)
        rp_s = f"${rp:,.2f}" if rp else "n/a"
        if hl:
            basis = ((hl["markPx"] - rp) / rp * 100.0) if rp else 0.0
            print(
                f"{t:<8} {rp_s:>10} ${hl['markPx']:>9,.2f} {basis:>+8.3f}% "
                f"{hl['fundingAprPct']:>+9.2f}% ${hl['openInterestUsd']/1e6:>8.1f}M "
                f"{hl.get('hlTakerBps', HL_XYZ_STANDARD_TAKER_BPS):>5.2f}bp"
            )
        else:
            print(f"{t:<8} {rp_s:>10} {'—':>10} {'—':>9} {'—':>10} {'—':>10}")

    print(f"\n--- Top {top_n} Ranked Opportunities (after estimated fees, slippage & gas) ---")
    print(
        f"{'Ticker':<6} {'Type':<14} {'Buy Route':<26} {'Sell Route':<26} "
        f"{'Gross':>7} {'Cost':>7} {'Net':>8} {'Est $':>9}"
    )
    print("-" * 112)
    for o in snapshot["opportunities"][:top_n]:
        tag = {
            "same_issuer": "SAME-ISSUER",
            "cross_issuer": "CROSS-ISSUER*",
            "spot_vs_hl_perp": "SPOT/HL PERP",
        }[o["type"]]
        buy_s = f"{o['buy']['symbol']} ({o['buy']['chain'][:3]}) ${o['buy']['price']:.2f}"
        sell_s = f"{o['sell']['symbol']} ({o['sell']['chain'][:3]}) ${o['sell']['price']:.2f}"
        print(
            f"{o['ticker']:<6} {tag:<14} {buy_s:<26} {sell_s:<26} "
            f"{o['grossSpreadPct']:>+6.2f}% {o['totalCostPct']:>6.2f}% "
            f"{o['netPct']:>+7.2f}% ${o['netUsd']:>+8.2f}"
        )
    print("\n* CROSS-ISSUER tokens are different smart contracts and CANNOT be bridged directly.")
    print("  SPOT/HL PERP = buy discounted spot + 1x short Hyperliquid xyz perp (mind funding APR).\n")


def build_route_candidates(
    snapshot: dict[str, Any],
    sanity_band_pct: float = 5.0,
    multipliers: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Cheap pre-filter for Spot-buy + HL-short routes (no quote calls).

    A (ticker, token) route is eligible when the ticker has a live HL xyz perp,
    the token has at least one pool passing the scan's health filters
    (min liquidity / volume / per-side depth), and the cheapest such pool's
    DexScreener price sits within a loose `sanity_band_pct` of the HL mark.
    DexScreener prices are only used here and to order routes if the quote cap
    bites; ranking uses executable quotes.
    Returns (eligible, excluded) where excluded rows carry a `reason`.
    """
    p = snapshot["params"]
    hl_by_ticker = snapshot["hyperliquid"]
    eligible: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for t, tinfo in snapshot["tickers"].items():
        hl_coin = tinfo.get("hyperliquid")
        hl = hl_by_ticker.get(t)
        for tok in tinfo["tokens"]:
            row = {"ticker": t, "symbol": tok["symbol"], "chain": tok["chain"], "hlCoin": hl_coin}
            if not hl_coin or not hl or float(hl.get("markPx") or 0) <= 0:
                excluded.append({**row, "reason": "NO_HL_PERP"})
                continue
            pools = [
                pl for pl in tinfo["pools"]
                if pl["address"].lower() == tok["address"].lower()
                and pl["chain"] == tok["chain"]
                and pl["liqUsd"] >= p["minLiqUsd"]
                and pl["vol24hUsd"] >= p["minVolUsd"]
                and pl["quoteUsd"] >= p["minSideUsd"]
                and pl["baseUsd"] >= p["minSideUsd"]
            ]
            if not pools:
                excluded.append({**row, "reason": "NO_HEALTHY_POOL"})
                continue
            dex_px_raw = min(float(pl["priceUsd"]) for pl in pools)
            m = ((multipliers or {}).get(tok["address"].lower()) or {}).get("multiplier") or 1.0
            dex_px = dex_px_raw / float(m)  # DexScreener prices raw tokens; compare per share
            mark = float(hl["markPx"])
            dev_pct = (dex_px - mark) / mark * 100.0
            if abs(dev_pct) > sanity_band_pct:
                excluded.append({**row, "reason": f"OUTSIDE_SANITY_BAND ({dev_pct:+.2f}% vs HL mark)"})
                continue
            eligible.append({
                **row,
                "token": tok,
                "dexPx": dex_px_raw,
                "dexPxPerShare": round(dex_px, 6),
                "poolLiqUsd": round(sum(float(pl["liqUsd"]) for pl in pools), 2),
                "hlMark": mark,
                "dsBasisPct": round((mark - dex_px) / dex_px * 100.0, 3),
            })
    return eligible, excluded


def _exec_rank_key(r: dict[str, Any]) -> tuple[int, int, float, float]:
    """Executable + priced first, then entry net desc, then total edge desc."""
    net = r.get("netEntryPct")
    edge = r.get("totalEdgePct")
    return (
        1 if r.get("executable") else 0,
        1 if net is not None else 0,
        float(net) if net is not None else float("-inf"),
        float(edge) if edge is not None else float("-inf"),
    )


def select_and_quote_routes(
    snapshot: dict[str, Any],
    rank_by: str = "executable",
    max_quotes: int = 60,
    max_verify: int = 12,
    hold_days: float = 3.0,
    hl_fee_bps: float | None = None,
    min_funding_apr: float = 0.0,
    funding_lookback_days: float = 7.0,
    projector: FundingProjector | None = None,
    sanity_band_pct: float = 5.0,
    workers: int = 8,
    quote_route_fn: Any = None,
    hl_book_cache: Any = None,
    multipliers: dict[str, dict[str, Any]] | None = None,
    session: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Stage 1 & 2: select Spot-buy + HL-short routes and price them from
    executable data.

    rank_by="executable" (default): quote EVERY eligible route (capped at
    `max_quotes`) through the per-chain fallback chain and rank by executable
    entry net (buy quote vs HL l2Book short VWAP, minus per-market HL fee and gas).
    rank_by="dexscreener": legacy mode; order by DexScreener basis + projected
    carry and quote only the top `max_verify`.

    Returns (routes, stats). Routes priced from a DexScreener estimate are
    `executable=False` and carry skipReason NON_EXECUTABLE_QUOTE.
    """
    from quotes import HLBookCache, quote_spot_vs_hl_route
    from signals import score_verified_route

    quote_route_fn = quote_route_fn or quote_spot_vs_hl_route
    hl_book_cache = hl_book_cache or HLBookCache(retries=1)
    projector = projector or FundingProjector(lookback_days=funding_lookback_days)
    size_usd = float(snapshot["params"]["tradeSizeUsd"])
    hl_by_coin = {info["coin"]: info for info in snapshot["hyperliquid"].values()}

    eligible, excluded = build_route_candidates(snapshot, sanity_band_pct=sanity_band_pct, multipliers=multipliers)

    coins = sorted({c["hlCoin"] for c in eligible})
    funding_by_coin: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {
            c: ex.submit(projector.project, c, (hl_by_coin.get(c) or {}).get("fundingAprLatestPct"))
            for c in coins
        }
        for c, fut in futs.items():
            funding_by_coin[c] = fut.result()

    def _proj_apr(c: dict[str, Any]) -> float:
        return float((funding_by_coin.get(c["hlCoin"]) or {}).get("fundingAprPct") or 0.0)

    # Order only matters when the cap bites: most promising DexScreener basis first.
    eligible.sort(key=lambda c: c["dsBasisPct"] + max(0.0, _proj_apr(c) * 0.01), reverse=True)
    cap = max(0, int(max_quotes if rank_by == "executable" else max_verify))
    to_quote = eligible[:cap]

    routes: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        futs_v = []
        for c in to_quote:
            finfo = funding_by_coin.get(c["hlCoin"]) or {}
            bps, src = hl_taker_bps_for(hl_by_coin.get(c["hlCoin"]), hl_fee_bps)
            kw: dict[str, Any] = {"dex_price_estimate": c["dexPx"], "hl_book_cache": hl_book_cache}
            if multipliers is not None:
                kw["multiplier_info"] = multipliers.get(c["token"]["address"].lower()) or {"multiplier": None,
                                                                                      "flags": ["MULTIPLIER_UNKNOWN"]}
            fut = ex.submit(
                quote_route_fn, c["ticker"], c["token"], c["hlCoin"], size_usd, bps,
                float(finfo.get("fundingAprPct") or 0.0), finfo, src, **kw,
            )
            futs_v.append((fut, c))
        for fut, c in futs_v:
            try:
                res = fut.result()
            except Exception as e:  # never let one route kill the scan
                res = None
                print(f"[quote] route failed: {type(e).__name__}: {e}", file=sys.stderr)
            if not res:
                continue
            hl_meta = hl_by_coin.get(c["hlCoin"]) or {}
            res.setdefault("poolLiqUsd", c.get("poolLiqUsd"))
            if hl_meta.get("maxLeverage"):
                from hl_info import maint_margin_rate_for
                res.setdefault("maxLeverage", hl_meta["maxLeverage"])
                res.setdefault("maintMarginRate", maint_margin_rate_for(hl_meta["maxLeverage"])[0])
            scored = score_verified_route(res, hold_days=hold_days, min_funding_apr=min_funding_apr, session=session)
            if res.get("netEntryPct") is None:
                scored["totalEdgePct"] = None
                scored["totalEdgeUsd"] = None
            routes.append(scored)

    if rank_by == "executable":
        routes.sort(key=_exec_rank_key, reverse=True)
    else:
        routes.sort(key=lambda r: (r.get("totalEdgePct") is not None,
                                   r.get("totalEdgePct") or 0.0), reverse=True)

    by_chain: dict[str, dict[str, int]] = {}
    fallbacks: list[dict[str, Any]] = []
    for r in routes:
        src = r.get("quoteSource") or "none"
        by_chain.setdefault(r["chain"], {})
        by_chain[r["chain"]][src] = by_chain[r["chain"]].get(src, 0) + 1
        if r.get("fallbackUsed"):
            fallbacks.append({
                "ticker": r["ticker"], "symbol": r["symbol"], "chain": r["chain"],
                "quoteSource": r.get("quoteSource"),
                "failed": [f"{a['source']} ({a['error']})" for a in r.get("quoteAttempts", []) if not a["ok"]],
            })
    stats = {
        "rankBy": rank_by,
        "eligible": len(eligible),
        "excluded": len(excluded),
        "excludedReasons": _count_reasons(excluded),
        "quoteCap": cap,
        "quoted": len(to_quote),
        "executable": sum(1 for r in routes if r.get("executable")),
        "nonExecutable": sum(1 for r in routes if not r.get("executable")),
        "hlBookFailures": sum(1 for r in routes if r.get("skipReason") == "HL_L2BOOK_UNAVAILABLE"),
        "sourcesByChain": by_chain,
        "fallbacks": fallbacks,
    }
    return routes, stats


def route_key(r: dict[str, Any]) -> str:
    return f"{r['ticker']}|{r['chain']}|{str(r.get('address') or '').lower()}"


def apply_risk_rules(
    routes: list[dict[str, Any]],
    ctx: Any,
    store: Any = None,
    multipliers: dict[str, dict[str, Any]] | None = None,
    changed_multipliers: dict[str, float] | None = None,
    hl_by_coin: dict[str, dict[str, Any]] | None = None,
    min_net_pct: float = 0.15,
) -> dict[str, Any]:
    """
    Run the entry rules (risk_rules.evaluate_entry_rules: earnings, sessions,
    volatility/news, ex-dividend, multiplier change) on every executable route,
    then the 2-consecutive-run confirmation, which needs `store` (the paper
    ledger) to persist per-route state. Mutates routes in place:
      riskBlocks       - every rule that blocks the route this run
      skipReason       - unchanged if already set, else the first risk block
      regimeLeverageCap / minLiqDistPct - consumed by the executor
    Returns stats: ruleBlocks {rule: routes blocked}, firstBlock {rule: routes
    for which it was the deciding reason}, confirmations.
    """
    from risk_rules import evaluate_entry_rules
    from signals import get_volatility_tier

    cfg = ctx.cfg
    hl_by_coin = hl_by_coin or {}
    changed = {k.lower() for k in (changed_multipliers or {})}
    max_age_s = cfg.route_state_max_age_min * 60.0
    rule_blocks: dict[str, int] = {}
    first_block: dict[str, int] = {}
    awaiting = 0
    for r in routes:
        if not r.get("executable") or r.get("netEntryPct") is None:
            continue
        tier = get_volatility_tier(r["ticker"])[0]
        hl = hl_by_coin.get(r.get("hlCoin")) or {}
        addr = str(r.get("address") or "").lower()
        key = route_key(r)
        prev = store.get_route_state(key) if store is not None else None
        if prev and prev.get("lastSeen") and (ctx.now - prev["lastSeen"]).total_seconds() > max_age_s:
            prev = None  # too old to compare against
        blocks, extras = evaluate_entry_rules(
            r, ctx, tier=tier, max_leverage=r.get("maxLeverage") or hl.get("maxLeverage"), hl_info=hl,
            mult_info=(multipliers or {}).get(addr), mult_changed=addr in changed, prev_state=prev,
        )
        r.update({k: v for k, v in extras.items() if v is not None})
        upstream = r.get("skipReason")
        qualifies = not upstream and not blocks and float(r["netEntryPct"]) >= min_net_pct
        consec = 0
        if qualifies:
            consec = (int(prev["consec"]) + 1) if prev else 1
            if consec < cfg.confirm_runs:
                blocks.append("AWAIT_CONFIRMATION")
                awaiting += 1
        r["signalRuns"] = consec
        if store is not None:
            store.set_route_state(key, r.get("grossSpreadPct"), r.get("netEntryPct"), consec, ctx.now)
        if blocks:
            r["riskBlocks"] = blocks
            for b in dict.fromkeys(blocks):
                rule_blocks[b] = rule_blocks.get(b, 0) + 1
            if not upstream:
                r["skipReason"] = blocks[0]
                first_block[blocks[0]] = first_block.get(blocks[0], 0) + 1
                r["flags"] = list(r.get("flags") or []) + ["RISK_BLOCKED"]
                if "ACTIONABLE_EDGE" in r["flags"]:
                    r["flags"].remove("ACTIONABLE_EDGE")
    if store is not None:
        store.conn.commit()
    return {"ruleBlocks": dict(sorted(rule_blocks.items())), "firstBlock": dict(sorted(first_block.items())),
            "awaitingConfirmation": awaiting, "session": ctx.session}


def build_exit_quotes(
    positions: list[dict[str, Any]],
    book_cache: Any,
    multipliers: dict[str, dict[str, Any]] | None = None,
    sell_quote_fn: Any = None,
) -> dict[int, dict[str, Any] | None]:
    """Executable exit quote per open position (None = leg unavailable -> STALE)."""
    from quotes import quote_position_exit

    out: dict[int, dict[str, Any] | None] = {}
    for p in positions:
        m = ((multipliers or {}).get(p["address"].lower()) or {}).get("multiplier") or p.get("multiplier") or 1.0
        try:
            out[p["id"]] = quote_position_exit(p, book_cache.get(p["hl_coin"]), m, sell_quote_fn=sell_quote_fn)
        except Exception as e:  # noqa: BLE001
            print(f"[exit-quote] #{p['id']} failed: {type(e).__name__}: {e}", file=sys.stderr)
            out[p["id"]] = None
    return out


def _count_reasons(rows: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        key = r["reason"].split(" ")[0]
        out[key] = out.get(key, 0) + 1
    return out


def verify_top_spot_hl_routes(
    snapshot: dict[str, Any],
    max_candidates: int = 12,
    hold_days: float = 3.0,
    hl_fee_bps: float | None = None,
    min_funding_apr: float = 0.0,
    funding_lookback_days: float = 7.0,
    projector: FundingProjector | None = None,
) -> list[dict[str, Any]]:
    """Back-compat: legacy DexScreener-ranked selection of the top `max_candidates`."""
    routes, _ = select_and_quote_routes(
        snapshot, rank_by="dexscreener", max_verify=max_candidates, hold_days=hold_days,
        hl_fee_bps=hl_fee_bps, min_funding_apr=min_funding_apr,
        funding_lookback_days=funding_lookback_days, projector=projector,
    )
    return routes


def _fmt_pct(v: Any, width: int, digits: int = 3) -> str:
    return f"{float(v):>+{width - 1}.{digits}f}%" if v is not None else f"{'n/a':>{width}}"


def print_verified_report(verified: list[dict[str, Any]], hold_days: float,
                          stats: dict[str, Any] | None = None) -> None:
    if stats:
        print(
            f"\n--- Route selection (rank-by={stats['rankBy']}) --- eligible={stats['eligible']} "
            f"excluded={stats['excluded']} {stats['excludedReasons']} | quoted={stats['quoted']}/cap {stats['quoteCap']} "
            f"| executable={stats['executable']} non-executable={stats['nonExecutable']} "
            f"| HL book failures={stats['hlBookFailures']}"
        )
        for chain, srcs in sorted(stats["sourcesByChain"].items()):
            print(f"  quote sources {chain:<9}: " + ", ".join(f"{k}={v}" for k, v in srcs.items()))
        for fb in stats["fallbacks"]:
            print(f"  fallback: {fb['symbol']} ({fb['chain']}) -> {fb['quoteSource']} after {'; '.join(fb['failed']) or '—'}")
    if not verified:
        print("\n--- Executable Quotes (Stage 1 & 2): none returned ---")
        return
    from signals import get_market_regime

    reg = get_market_regime()
    print(
        f"\n--- Stage 1 & 2 Executable Quotes "
        f"(fallback quote chain + HL l2Book | regime={reg['regime']} | hold={hold_days:g}d) ---"
    )
    print(
        f"{'Ticker':<6} {'DEX Quote':<22} {'HL L2 Short':<19} "
        f"{'Entry Net':>10} {'Fund med':>9} {'Fund last':>10} {'HL fee':>7} {'Tot Edge':>9} {'Gate':<6} {'Source / Flags'}"
    )
    print("-" * 150)
    for r in verified:
        bpx = f"${r['buyPx']:.2f}" if r.get("buyPx") else "n/a"
        dex_s = f"{r['symbol']} ({r['chain'][:3]}) {bpx}"
        hl_s = f"{r['hlCoin']} ${r['hlShortVwap']:.2f}" if r.get("hlShortVwap") else f"{r['hlCoin']} n/a"
        flags = ",".join(r["flags"]) if r.get("flags") else "—"
        last = r.get("fundingAprLatestPct")
        last_s = f"{last:>+9.2f}%" if last is not None else f"{'n/a':>10}"
        gate = "PASS" if not r.get("skipReason") else "SKIP"
        gas_s = f"gas ${r['gasUsd']:.2f}" if r.get("gasUsd") is not None else "gas n/a"
        skip_s = f" | {r['skipReason']}" if r.get("skipReason") else ""
        print(
            f"{r['ticker']:<6} {dex_s:<22} {hl_s:<19} "
            f"{_fmt_pct(r.get('netEntryPct'), 10)} {r['fundingAprPct']:>+8.2f}% {last_s} "
            f"{r.get('hlFeeBps', 0.0):>5.2f}bp {_fmt_pct(r.get('totalEdgePct'), 9)} {gate:<6} "
            f"{r.get('quoteSource') or 'none'} ({gas_s}){skip_s} | {flags}"
        )
    passed = sum(1 for r in verified if not r.get("skipReason"))
    print(f"Entry gates: {passed}/{len(verified)} routes passed "
          f"(executable quote + HL book + trailing-median APR > {verified[0].get('minFundingApr', 0.0):g}%)")
    print()


def run_carry_entries(
    pt: Any, verified: list[dict[str, Any]], snap: dict[str, Any], args: Any, carry_cfg: Any, risk_ctx: Any,
    multipliers: dict[str, dict[str, Any]] | None, changed: dict[str, float], hl_by_coin: dict[str, dict[str, Any]],
    exit_quotes: dict[int, Any], caps_fn: Any, cur_mults: dict[str, float], run_now: datetime,
) -> None:
    """
    Carry mode, after open positions were updated: score every quoted route for
    carry, run the entry rules, then fill free slots with the best pairs (one
    per HL perp) or rotate at most one held position into a clearly better pair.
    """
    from carry import est_exit_cost_pct, conservative, plan_entries, pool_capped_size, scale_route, score_carry_route
    from executor import ExecutionLimits
    from risk_rules import INTERIM_LEVERAGE_CAPS

    slot = float(args.size)
    pool_pct = args.max_pool_share_pct if args.max_pool_share_pct > 0 else None
    for r in verified:
        r["strategy"] = "carry"
        r.update(score_carry_route(r, carry_cfg))
        if not r.get("skipReason") and r.get("carrySkip"):
            r["skipReason"] = r["carrySkip"]
        if not r.get("skipReason"):
            cap = pool_capped_size(slot, r.get("poolLiqUsd"), pool_pct)
            r["carrySizeUsd"] = round(cap, 2)
            if cap < slot * carry_cfg.min_size_fraction:
                r["skipReason"] = f"CARRY_POOL_TOO_SMALL (cap ${cap:,.0f} < {carry_cfg.min_size_fraction:.0%} of ${slot:,.0f})"
    snap["riskStats"] = apply_risk_rules(
        verified, risk_ctx, store=pt, multipliers=multipliers, changed_multipliers=changed,
        hl_by_coin=hl_by_coin, min_net_pct=-1e9,
    )
    open_pos = pt.list_open_positions()
    held_f7: dict[int, float | None] = {}
    held_exit: dict[int, float] = {}
    held_hours: dict[int, float] = {}
    for p in open_pos:
        hl = hl_by_coin.get(p["hl_coin"]) or {}
        held_f7[p["id"]] = conservative(hl.get("fundingAprMedianPct"), hl.get("fundingAprTrimmedMeanPct"))
        fee_pct = float(hl["hlTakerBps"]) / 100.0 if hl.get("hlTakerBps") is not None else 0.09
        gas_pct = float(p["entry_gas_usd"]) / float(p["size_usd"]) * 100.0 if float(p["size_usd"]) > 0 else 0.0
        held_exit[p["id"]] = fee_pct + gas_pct + carry_cfg.exit_dex_min_pct
        opened = datetime.fromisoformat(p["opened_at"])
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        held_hours[p["id"]] = (run_now - opened).total_seconds() / 3600.0
    candidates = [r for r in verified if not r.get("skipReason") and r.get("executable")]
    plan = plan_entries(candidates, open_pos, held_f7, held_exit, held_hours, carry_cfg)

    rotated = None
    if plan["rotate"]:
        rot = plan["rotate"]
        acts = pt.update_open_positions(
            {}, hl_by_coin, now=run_now, exec_quotes=exit_quotes, market_history=risk_ctx.history,
            risk_caps=caps_fn, trim_cooldown_hours=args.trim_cooldown_hours, carry_cfg=carry_cfg,
            force_exits={rot["closeId"]: rot["reason"]}, only_ids={rot["closeId"]}, current_multipliers=cur_mults,
        )
        snap.setdefault("positionActions", []).extend(acts)
        if any(a.get("action") == "CLOSED" for a in acts):
            rotated = rot
    to_open = list(plan["open"]) + ([rotated["route"]] if rotated else [])

    limits = ExecutionLimits(
        max_open_positions=carry_cfg.slots,
        max_ticker_notional_usd=max(5_000.0, slot),
        requested_leverage=args.leverage,
        min_net_entry_pct=-1e9,     # the carry gate (cost payback, adverse basis) replaces the gap threshold
        min_total_edge_pct=-1e9,
        leverage_caps=dict(INTERIM_LEVERAGE_CAPS) if args.leverage_caps == "interim" else None,
        max_pool_share_pct=pool_pct,
        one_position_per_coin=True,
    )
    chosen = {id(r) for r in to_open}
    results = []
    for r in to_open:
        sig = scale_route(r, float(r.get("carrySizeUsd") or slot))
        results.append({**pt.try_open_signal(sig, limits, now=run_now), "symbol": r["symbol"]})
    for r in verified:
        if id(r) in chosen:
            continue
        reason = r.get("skipReason") or "CARRY_NOT_RANKED"
        pt.log_signal(r, f"SKIP:{reason}")
    ex_reasons: dict[str, int] = {}
    for res in results:
        if not res.get("opened"):
            k = str(res.get("reason") or "").split(" ")[0].rstrip(":")
            ex_reasons[k] = ex_reasons.get(k, 0) + 1
    carry_skips: dict[str, int] = {}
    for r in verified:
        k = str(r.get("skipReason") or "").split(" ")[0]
        if k:
            carry_skips[k] = carry_skips.get(k, 0) + 1
    snap["entryStats"] = {"opened": sum(1 for x in results if x.get("opened")), "executorRejects": ex_reasons}
    snap["carryPlan"] = {
        "slotUsd": slot, "slots": carry_cfg.slots, "candidates": len(candidates),
        "opened": [x["symbol"] for x in results if x.get("opened")],
        "rotation": ({"closeId": rotated["closeId"], "to": rotated["route"]["symbol"], "reason": rotated["reason"]}
                     if rotated else None),
        "skipReasons": dict(sorted(carry_skips.items())),
        "config": {k: getattr(carry_cfg, k) for k in ("entry_apr", "exit_apr", "flip_apr", "max_adverse_pct",
                                                      "payback_days", "hold_days", "rotate_margin_apr",
                                                      "min_hold_rotate_hours", "slots")},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Live Tokenized Stock & Hyperliquid Basis Scanner (Stages 1–4)")
    ap.add_argument("--ticker", nargs="*", help="Filter to specific tickers, e.g. NVDA TSLA")
    ap.add_argument("--size", type=float, default=1000.0, help="Trade size in USD (default: 1000)")
    ap.add_argument("--fee-bps", type=float, default=5.0, help="DEX fee per leg in bps for DexScreener scan (default: 5)")
    ap.add_argument("--min-liq", type=float, default=25000.0, help="Min pool liquidity USD (default: 25000)")
    ap.add_argument("--min-vol", type=float, default=500.0, help="Min 24h volume USD (default: 500)")
    ap.add_argument("--min-side", type=float, default=5000.0, help="Min depth on EACH side USD (default: 5000)")
    ap.add_argument("--verify-quotes", action="store_true", help="Stage 1: price Spot/HL routes from executable quotes (fallback chain per network) + HL l2Book")
    ap.add_argument("--rank-by", choices=["executable", "dexscreener"], default="executable",
                    help="Route selection: 'executable' quotes every eligible route and ranks by executable entry net (default); "
                         "'dexscreener' ranks by DexScreener basis and quotes only the top --max-verify")
    ap.add_argument("--max-quotes", type=int, default=60, help="Cap on routes sent for executable quotes in --rank-by executable (default: 60)")
    ap.add_argument("--max-verify", type=int, default=12, help="Routes to quote in --rank-by dexscreener (default: 12)")
    ap.add_argument("--quote-workers", type=int, default=8, help="Concurrent quote threads (per-host throttling still applies; default: 8)")
    ap.add_argument("--sanity-band-pct", type=float, default=5.0, help="Pre-filter: drop routes whose DexScreener price is more than this %% from the HL mark (default: 5)")
    ap.add_argument("--hold-days", type=float, default=3.0, help="Stage 2: target holding horizon in days for funding carry score (default: 3)")
    ap.add_argument("--funding-lookback-days", type=float, default=7.0, help="Trailing window (days) for the median hourly funding projection (default: 7)")
    ap.add_argument("--min-funding-apr", type=float, default=0.0, help="Entry gate: trailing-median funding APR %% must be > this (default: 0.0)")
    ap.add_argument("--hl-taker-bps", type=float, default=None, help="Override HL taker fee (bps) for every xyz market; default auto: 9 standard / 0.9 growth mode")
    ap.add_argument("--paper", action="store_true", help="Stages 1–4: run full paper-trading cycle (implies --verify-quotes)")
    ap.add_argument("--paper-report", action="store_true", help="Print SQLite paper-trading portfolio & margin guard report")
    ap.add_argument("--leverage", type=float, default=1.0, help="Target HL short leverage 1.0–5.0 (clamped by volatility tier)")
    ap.add_argument("--leverage-caps", choices=["interim", "tier"], default="interim",
                    help="Per-tier leverage caps: 'interim' = volatile 1x / standard 2x / bluechip 3x (default); "
                         "'tier' = long-run caps in signals.VOLATILITY_TIERS (2x/3x/5x)")
    ap.add_argument("--no-multipliers", action="store_true", help="Do not read share multipliers (treat 1 raw token = 1 share; NOT recommended)")
    ap.add_argument("--no-earnings-rule", action="store_true", help="Disable the earnings blackout / pre-report de-risk")
    ap.add_argument("--earnings-unknown", choices=["block", "allow"], default="block",
                    help="When every earnings source fails for a stock: block entry (default) or only flag it")
    ap.add_argument("--earnings-pre-hours", type=float, default=48.0, help="Entry blackout before a confirmed report (default 48)")
    ap.add_argument("--earnings-pre-hours-unconfirmed", type=float, default=72.0, help="Entry blackout before an unconfirmed report (default 72)")
    ap.add_argument("--earnings-post-hours", type=float, default=24.0, help="Entry blackout after a report (default 24)")
    ap.add_argument("--earnings-derisk-hours", type=float, default=6.0, help="Cut open positions to <=1x this many hours before a report (default 6)")
    ap.add_argument("--no-regime-rule", action="store_true", help="Disable the weekend/holiday leverage cap and internal-pricing entry block")
    ap.add_argument("--weekend-max-leverage", type=float, default=1.0, help="Leverage cap in the weekend/holiday window (default 1.0)")
    ap.add_argument("--weekend-max-leverage-bluechip", type=float, default=1.5, help="Same, for 20x-max bluechips (default 1.5)")
    ap.add_argument("--no-vol-filter", action="store_true", help="Disable the volatility/news entry filter and 2-run confirmation")
    ap.add_argument("--confirm-runs", type=int, default=2, help="Consecutive runs a route must signal before entry (default 2)")
    ap.add_argument("--max-spread-jump", type=float, default=0.30, help="Skip if the gross spread moved more than this many points since the last run (default 0.30)")
    ap.add_argument("--max-mark-oracle-gap", type=float, default=0.5, help="Skip if |mark - oracle| exceeds this %% (default 0.5)")
    ap.add_argument("--no-exdiv-rule", action="store_true", help="Disable the ex-dividend / multiplier-change entry guard")
    ap.add_argument("--max-pool-share-pct", type=float, default=2.0, help="Max open notional per token as %% of its healthy-pool liquidity (default 2; 0 disables)")
    ap.add_argument("--converge-noise-pct", type=float, default=0.10, help="CONVERGED exit needs executable net PnL >= this %% (default 0.10)")
    ap.add_argument("--trim-cooldown-hours", type=float, default=4.0, help="Minimum hours between AUTO_TRIMs of one position (default 4)")
    ap.add_argument("--reserve-usd", type=float, default=5000.0, help="Initial idle USDC reserve for Margin Guard auto-top-up")
    ap.add_argument("--min-net", type=float, default=0.15, help="Min verified net entry %% to open a paper position (default: 0.15)")
    ap.add_argument("--strategy", choices=["maker", "carry", "gap"], default="maker",
                    help="Paper strategy: 'maker' = rest limit orders on the HL perp around fair value and hedge with the "
                         "token once filled (default, README 'Maker mode'); 'carry' = hold spot + short perp and collect "
                         "funding; 'gap' = the original discount-gap entries")
    ap.add_argument("--maker-offset", type=float, default=0.20, help="Maker: quote distance from fair value in %% (default 0.20)")
    ap.add_argument("--maker-take-net", type=float, default=0.35, help="Maker: take liquidity (both legs at once) when the executable gap nets >= this %% (default 0.35)")
    ap.add_argument("--maker-size-usd", type=float, default=1000.0, help="Maker: notional per market (default 1000)")
    ap.add_argument("--maker-max-markets", type=int, default=5, help="Maker: max markets with a position or resting ask (default 5)")
    ap.add_argument("--maker-max-total-usd", type=float, default=5000.0, help="Maker: max open notional + resting asks (default 5000)")
    ap.add_argument("--maker-max-delta-usd", type=float, default=3000.0, help="Maker: kill switch on |unhedged delta| incl. resting asks (default 3000)")
    ap.add_argument("--maker-quote-ttl-min", type=float, default=20.0, help="Maker: longest a paper quote is assumed to rest (default 20)")
    ap.add_argument("--maker-max-hold-hours", type=float, default=120.0, help="Maker: close a hedged pair as a taker after this long (default 120)")
    ap.add_argument("--carry-budget-usd", type=float, default=5000.0, help="Carry: total spot budget, split equally over --carry-slots (default 5000)")
    ap.add_argument("--carry-slots", type=int, default=5, help="Carry: max open pairs, one per HL perp (default 5)")
    ap.add_argument("--carry-entry-apr", type=float, default=5.0, help="Carry: enter when min(7d, 3d) funding APR %% >= this (default 5)")
    ap.add_argument("--carry-exit-apr", type=float, default=1.0, help="Carry: exit when 3d funding APR %% < this (default 1)")
    ap.add_argument("--carry-flip-apr", type=float, default=-25.0, help="Carry: exit on a sharp flip, 24h funding APR %% <= this (default -25)")
    ap.add_argument("--carry-max-adverse", type=float, default=0.25, help="Carry: max %% the spot buy may sit above the perp's per-share bid (default 0.25)")
    ap.add_argument("--carry-payback-days", type=float, default=7.0, help="Carry: round-trip cost must be paid back by 7d funding within N days (default 7)")
    ap.add_argument("--carry-hold-days", type=float, default=30.0, help="Carry: expected hold used to amortise costs in the score (default 30)")
    ap.add_argument("--carry-rotate-margin", type=float, default=2.0, help="Carry: rotate when a candidate beats the weakest held F7 by this many APR points after switch costs (default 2)")
    ap.add_argument("--carry-min-hold-rotate-hours", type=float, default=72.0, help="Carry: a position must be this old before it can be rotated out (default 72)")
    ap.add_argument("--db", type=str, default="paper_trades.db", help="SQLite paper-trading database path")
    ap.add_argument("--event-log", type=str, default="", help="Optional JSONL audit log path (local alternative to alerts)")
    ap.add_argument("--json", action="store_true", help="Output raw JSON snapshot to stdout")
    ap.add_argument("--out", type=str, help="Save JSON snapshot to file path")
    ap.add_argument("--watch", type=int, default=0, help="Re-scan every N seconds")
    args = ap.parse_args()

    if args.paper_report and not (args.paper or args.verify_quotes or args.watch):
        from paper_trader import PaperTrader, print_paper_report

        pt = PaperTrader(db_path=args.db, initial_reserve_usd=args.reserve_usd)
        try:
            rep = pt.get_report()
            if args.json:
                print(json.dumps(rep, indent=2))
            else:
                print_paper_report(rep)
        finally:
            pt.close()
        return 0

    tfilter = [t.upper() for t in args.ticker] if args.ticker else None
    do_verify = args.verify_quotes or args.paper
    carry_mode = bool(args.paper and args.strategy == "carry")
    maker_mode = bool(args.paper and args.strategy == "maker")
    if maker_mode:
        args.size = float(args.maker_size_usd)  # quote every route at the maker per-market size
    carry_cfg = None
    if carry_mode:
        from carry import CarryConfig

        carry_cfg = CarryConfig(
            entry_apr=args.carry_entry_apr, exit_apr=args.carry_exit_apr, flip_apr=args.carry_flip_apr,
            max_adverse_pct=args.carry_max_adverse, payback_days=args.carry_payback_days,
            hold_days=args.carry_hold_days, rotate_margin_apr=args.carry_rotate_margin,
            min_hold_rotate_hours=args.carry_min_hold_rotate_hours, slots=max(1, args.carry_slots),
        )
        # Equal weight: every pair is quoted (and sized) at budget / slots
        args.size = round(args.carry_budget_usd / carry_cfg.slots, 2)

    while True:
        snap = run_scan(
            tickers_filter=tfilter,
            trade_size_usd=args.size,
            fee_bps_per_leg=args.fee_bps,
            min_liq_usd=args.min_liq,
            min_vol_usd=args.min_vol,
            min_side_usd=args.min_side,
            hl_taker_bps=args.hl_taker_bps,
        )
        projector = FundingProjector(lookback_days=args.funding_lookback_days)
        run_now = datetime.now(timezone.utc)

        # Share multipliers for every token in the snapshot (one batched call per chain)
        multipliers: dict[str, dict[str, Any]] | None = None
        if do_verify and not args.no_multipliers:
            from multipliers import read_multipliers

            toks = [t for tinfo in snap["tickers"].values() for t in tinfo["tokens"]]
            multipliers = read_multipliers(toks, run_now.timestamp())
            snap["multipliers"] = {
                k: {kk: v.get(kk) for kk in ("symbol", "chain", "issuer", "multiplier", "source", "pending", "paused", "flags")}
                for k, v in multipliers.items()
            }

        risk_ctx = None
        book_cache = None
        if args.paper:
            from hl_info import MarketHistory
            from quotes import HLBookCache
            from risk_rules import RiskConfig, RiskContext

            rcfg = RiskConfig(
                earnings_enabled=not args.no_earnings_rule,
                earnings_unknown_blocks=args.earnings_unknown == "block",
                earnings_pre_hours=args.earnings_pre_hours,
                earnings_pre_hours_unconfirmed=args.earnings_pre_hours_unconfirmed,
                earnings_post_hours=args.earnings_post_hours,
                earnings_derisk_hours=args.earnings_derisk_hours,
                regime_enabled=not args.no_regime_rule,
                weekend_max_leverage=args.weekend_max_leverage,
                weekend_max_leverage_bluechip_20x=args.weekend_max_leverage_bluechip,
                vol_enabled=not args.no_vol_filter,
                confirm_runs=args.confirm_runs if not args.no_vol_filter else 1,
                max_spread_jump_pts=args.max_spread_jump,
                max_mark_oracle_gap_pct=args.max_mark_oracle_gap,
                exdiv_enabled=not args.no_exdiv_rule,
            )
            history = MarketHistory()
            risk_ctx = RiskContext(run_now, rcfg, market_history=history, tickers=list(snap["tickers"].keys()))
            snap["session"] = risk_ctx.session
            book_cache = HLBookCache(retries=1)

        verified: list[dict[str, Any]] = []
        if do_verify:
            verified, quote_stats = select_and_quote_routes(
                snap,
                rank_by=args.rank_by,
                max_quotes=args.max_quotes,
                max_verify=args.max_verify,
                hold_days=args.hold_days,
                hl_fee_bps=args.hl_taker_bps,
                min_funding_apr=args.min_funding_apr,
                funding_lookback_days=args.funding_lookback_days,
                projector=projector,
                sanity_band_pct=args.sanity_band_pct,
                workers=args.quote_workers,
                hl_book_cache=book_cache,
                multipliers=multipliers,
                session=(risk_ctx.session if risk_ctx else None),
            )
            snap["verifiedQuotes"] = verified
            snap["quoteStats"] = quote_stats
            snap["fundingGate"] = {
                "minFundingApr": args.min_funding_apr,
                "lookbackDays": args.funding_lookback_days,
                "verified": len(verified),
                "passed": sum(1 for r in verified if not r.get("skipReason")),
            }

        paper_report = None
        if args.paper:
            from executor import ExecutionLimits
            from paper_trader import PaperTrader, print_paper_report

            pt = PaperTrader(
                db_path=args.db,
                initial_reserve_usd=args.reserve_usd,
                event_log_path=args.event_log or None,
            )
            try:
                from risk_rules import INTERIM_LEVERAGE_CAPS
                from signals import get_volatility_tier

                # 0) Multiplier change detection against the last stored run
                changed = pt.record_token_multipliers(multipliers or {}, run_now) if multipliers else {}
                snap["multiplierChanges"] = changed

                # 1) Mark-to-market open positions on EXECUTABLE exit quotes + HL live data
                hl_by_coin = {
                    info["coin"]: dict(info) for info in snap["hyperliquid"].values()
                }
                open_now = pt.list_open_positions()
                # Exit uses the lower of the last-24h median and trimmed mean (not one hourly print);
                # carry positions also read the 3-day and 7-day windows
                for coin in {p["hl_coin"] for p in open_now}:
                    if coin in hl_by_coin:
                        proj = projector.project(coin, hl_by_coin[coin].get("fundingAprLatestPct"))
                        for k in ("fundingApr24hMedianPct", "fundingApr24hTrimmedMeanPct", "fundingApr3dMedianPct",
                                  "fundingApr3dTrimmedMeanPct", "fundingAprMedianPct", "fundingAprTrimmedMeanPct",
                                  "fundingHistoryOk"):
                            hl_by_coin[coin][k] = proj.get(k)
                exit_quotes = build_exit_quotes(open_now, book_cache, multipliers)
                cur_mults = {a: float(v["multiplier"]) for a, v in (multipliers or {}).items() if v.get("multiplier")}
                if carry_mode:
                    pt.set_meta("carry_budget_usd", str(args.carry_budget_usd))

                def _caps(pos: dict[str, Any]) -> tuple[float | None, str | None]:
                    hl = hl_by_coin.get(pos["hl_coin"]) or {}
                    return risk_ctx.position_leverage_cap(pos["ticker"], get_volatility_tier(pos["ticker"])[0],
                                                          pos.get("max_leverage") or hl.get("maxLeverage"))

                snap["positionActions"] = pt.update_open_positions(
                    {}, hl_by_coin, now=run_now, exec_quotes=exit_quotes, market_history=risk_ctx.history,
                    risk_caps=_caps, trim_cooldown_hours=args.trim_cooldown_hours,
                    converge_noise_pct=args.converge_noise_pct, carry_cfg=carry_cfg, current_multipliers=cur_mults,
                )

                if maker_mode:
                    run_maker(pt, verified, snap, args, risk_ctx, multipliers, changed, hl_by_coin, book_cache, run_now)
                elif carry_mode:
                    run_carry_entries(
                        pt, verified, snap, args, carry_cfg, risk_ctx, multipliers, changed, hl_by_coin,
                        exit_quotes, _caps, cur_mults, run_now,
                    )
                else:
                    # 2) Entry rules (earnings, sessions, volatility/news, ex-div, multiplier change, confirmation)
                    snap["riskStats"] = apply_risk_rules(
                        verified, risk_ctx, store=pt, multipliers=multipliers, changed_multipliers=changed,
                        hl_by_coin=hl_by_coin, min_net_pct=args.min_net,
                    )

                    # 3) Run executor on verified quotes (paper mode only)
                    limits = ExecutionLimits(
                        requested_leverage=args.leverage,
                        min_net_entry_pct=args.min_net,
                        min_total_edge_pct=0.0,
                        leverage_caps=dict(INTERIM_LEVERAGE_CAPS) if args.leverage_caps == "interim" else None,
                        max_pool_share_pct=args.max_pool_share_pct if args.max_pool_share_pct > 0 else None,
                    )
                    entry_results = []
                    for sig in verified:
                        entry_results.append(pt.try_open_signal(sig, limits, now=run_now))
                    ex_reasons: dict[str, int] = {}
                    for res in entry_results:
                        if not res.get("opened"):
                            k = str(res.get("reason") or "").split(" ")[0].rstrip(":")
                            if k.startswith("SKIP_SIGNAL"):
                                continue
                            ex_reasons[k] = ex_reasons.get(k, 0) + 1
                    snap["entryStats"] = {"opened": sum(1 for r in entry_results if r.get("opened")),
                                          "executorRejects": ex_reasons}

                paper_report = pt.get_report()
                snap["paperReport"] = paper_report
            finally:
                pt.close()

        if args.out:
            Path(args.out).write_text(json.dumps(snap, indent=2), encoding="utf-8")
        if args.json:
            print(json.dumps(snap, indent=2))
        else:
            print_report(snap)
            if do_verify:
                print_verified_report(verified, args.hold_days, snap.get("quoteStats"))
            if paper_report is not None:
                from paper_trader import print_paper_report

                print_paper_report(paper_report)

        if args.watch <= 0:
            break
        time.sleep(args.watch)

    return 0


if __name__ == "__main__":
    sys.exit(main())
