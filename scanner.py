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
            out[name] = {
                "coin": name,
                "markPx": mark,
                "oraclePx": oracle,
                "fundingHr": funding_hr,
                "fundingAprPct": round(funding_hr * 24 * 365 * 100, 2),
                "openInterestUsd": round(oi_coins * mark, 2),
                "vol24hUsd": round(vol_24h, 2),
            }
        return out
    except Exception:
        return {}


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
    hl_fee_bps: float = 4.5,
) -> list[dict[str, Any]]:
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
                    fee_pct = (fee_bps_per_leg + hl_fee_bps) / 100.0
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
    print(f"{'Ticker':<8} {'US Ref':>10} {'HL Mark':>10} {'Basis':>9} {'Fund APR':>10} {'OI ($M)':>10}")
    for t, ref in snapshot["references"].items():
        rp = ref["price"] if ref else None
        hl = snapshot["hyperliquid"].get(t)
        rp_s = f"${rp:,.2f}" if rp else "n/a"
        if hl:
            basis = ((hl["markPx"] - rp) / rp * 100.0) if rp else 0.0
            print(
                f"{t:<8} {rp_s:>10} ${hl['markPx']:>9,.2f} {basis:>+8.3f}% "
                f"{hl['fundingAprPct']:>+9.2f}% ${hl['openInterestUsd']/1e6:>8.1f}M"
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


def main() -> int:
    ap = argparse.ArgumentParser(description="Live Tokenized Stock & Hyperliquid Basis Scanner")
    ap.add_argument("--ticker", nargs="*", help="Filter to specific tickers, e.g. NVDA TSLA")
    ap.add_argument("--size", type=float, default=1000.0, help="Trade size in USD (default: 1000)")
    ap.add_argument("--fee-bps", type=float, default=5.0, help="DEX fee per leg in bps (default: 5)")
    ap.add_argument("--min-liq", type=float, default=25000.0, help="Min pool liquidity USD (default: 25000)")
    ap.add_argument("--min-vol", type=float, default=500.0, help="Min 24h volume USD (default: 500)")
    ap.add_argument("--min-side", type=float, default=5000.0, help="Min depth on EACH side USD (default: 5000)")
    ap.add_argument("--json", action="store_true", help="Output raw JSON snapshot to stdout")
    ap.add_argument("--out", type=str, help="Save JSON snapshot to file path")
    ap.add_argument("--watch", type=int, default=0, help="Re-scan every N seconds")
    args = ap.parse_args()

    tfilter = [t.upper() for t in args.ticker] if args.ticker else None

    while True:
        snap = run_scan(
            tickers_filter=tfilter,
            trade_size_usd=args.size,
            fee_bps_per_leg=args.fee_bps,
            min_liq_usd=args.min_liq,
            min_vol_usd=args.min_vol,
            min_side_usd=args.min_side,
        )
        if args.out:
            Path(args.out).write_text(json.dumps(snap, indent=2), encoding="utf-8")
        if args.json:
            print(json.dumps(snap, indent=2))
        else:
            print_report(snap)

        if args.watch <= 0:
            break
        time.sleep(args.watch)

    return 0


if __name__ == "__main__":
    sys.exit(main())
