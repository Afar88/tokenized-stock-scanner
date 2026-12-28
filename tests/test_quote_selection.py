#!/usr/bin/env python3
"""Offline tests: executable-quote ranking, per-chain quote fallback order,
the dexscreener_estimate entry block, and HL l2Book failure handling."""

import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import quotes
from executor import DualVenueExecutor, ExecutionLimits
from paper_trader import PaperTrader
from quotes import (
    DEXSCREENER_ESTIMATE,
    QUOTE_SOURCE_ORDER,
    HLBookCache,
    HostBackoff,
    HostLimiter,
    fetch_hl_l2_book,
    fetch_quote_with_fallback,
    quote_spot_vs_hl_route,
)
from scanner import build_route_candidates, select_and_quote_routes
from signals import score_verified_route

SOL_TOKEN = {"issuer": "xStocks", "chain": "solana", "symbol": "NVDAx",
             "address": "Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh", "decimals": 8}
ETH_TOKEN = {"issuer": "Ondo", "chain": "ethereum", "symbol": "NVDAon",
             "address": "0x2D1F7226Bd1F780AF6B9A49DCC0aE00E8Df4bDEE", "decimals": 18}


def _book(bid=101.0, ask=101.1, sz=1000):
    return {"levels": [[{"px": str(bid), "sz": str(sz)}], [{"px": str(ask), "sz": str(sz)}]]}


class _FakeProjector:
    def project(self, coin, latest=None):
        return {"fundingAprPct": 10.0, "fundingHistoryOk": True}


class _FakeCache:
    def __init__(self, book):
        self.book = book

    def get(self, coin):
        return {"coin": coin, "bids": self.book["levels"][0], "asks": self.book["levels"][1]} if self.book else None


def _pool(addr, chain, px):
    return {"address": addr, "chain": chain, "priceUsd": px, "liqUsd": 100_000.0,
            "vol24hUsd": 10_000.0, "quoteUsd": 50_000.0, "baseUsd": 50_000.0, "isHealthy": True}


def _snapshot():
    toks = {
        "AAA": ("0xaaa", 99.0),   # best DexScreener basis
        "BBB": ("0xbbb", 99.5),
        "CCC": ("0xccc", 100.5),  # worst DexScreener basis
    }
    tickers, hl = {}, {}
    for t, (addr, px) in toks.items():
        tok = {"issuer": "Ondo", "chain": "ethereum", "symbol": f"{t}on", "address": addr, "decimals": 18}
        tickers[t] = {"name": t, "hyperliquid": f"xyz:{t}", "tokens": [tok], "pools": [_pool(addr, "ethereum", px)]}
        hl[t] = {"coin": f"xyz:{t}", "markPx": 100.0, "fundingAprLatestPct": 5.0,
                 "hlTakerBps": 0.9, "hlFeeSource": "growth"}
    return {
        "params": {"tradeSizeUsd": 1000.0, "minLiqUsd": 25_000, "minVolUsd": 500, "minSideUsd": 5_000},
        "hyperliquid": hl,
        "tickers": tickers,
    }


def _fake_route_fn(nets):
    """quote_route_fn stand-in: executable entry net per ticker from `nets`."""
    calls = []

    def fn(ticker, tok, hl_coin, size_usd, bps, apr, finfo, src, dex_price_estimate=None, hl_book_cache=None):
        calls.append(ticker)
        net = nets[ticker]
        return {
            "ticker": ticker, "issuer": tok["issuer"], "symbol": tok["symbol"], "chain": tok["chain"],
            "address": tok["address"], "hlCoin": hl_coin, "sizeUsd": size_usd, "qty": 10.0,
            "buyPx": 100.0, "buySource": "kyberswap", "quoteSource": "kyberswap", "executable": True,
            "fallbackUsed": False, "quoteAttempts": [{"source": "kyberswap", "ok": True, "error": None}],
            "hlShortVwap": 100.0 + net, "gasUsd": 0.1, "gasPct": 0.01, "hlFeePct": 0.009,
            "fundingAprPct": apr, "grossSpreadPct": net, "netEntryPct": net, "skipReason": None,
        }

    fn.calls = calls
    return fn


class TestExecutableRanking(unittest.TestCase):
    def test_ranks_by_executable_net_not_dexscreener(self):
        snap = _snapshot()
        # DexScreener says AAA > BBB > CCC; executable quotes say the opposite
        fn = _fake_route_fn({"AAA": -0.5, "BBB": 0.1, "CCC": 0.4})
        routes, stats = select_and_quote_routes(
            snap, rank_by="executable", max_quotes=10, projector=_FakeProjector(),
            quote_route_fn=fn, hl_book_cache=object(),
        )
        self.assertEqual([r["ticker"] for r in routes], ["CCC", "BBB", "AAA"])
        self.assertEqual(sorted(fn.calls), ["AAA", "BBB", "CCC"])  # every eligible route quoted
        self.assertEqual(stats["quoted"], 3)
        self.assertEqual(stats["sourcesByChain"], {"ethereum": {"kyberswap": 3}})

    def test_quote_cap_and_dexscreener_mode(self):
        snap = _snapshot()
        fn = _fake_route_fn({"AAA": -0.5, "BBB": 0.1, "CCC": 0.4})
        routes, stats = select_and_quote_routes(
            snap, rank_by="executable", max_quotes=2, projector=_FakeProjector(),
            quote_route_fn=fn, hl_book_cache=object(),
        )
        # cap keeps the two best DexScreener bases, then ranks them by executable net
        self.assertEqual(sorted(fn.calls), ["AAA", "BBB"])
        self.assertEqual([r["ticker"] for r in routes], ["BBB", "AAA"])
        fn2 = _fake_route_fn({"AAA": -0.5, "BBB": 0.1, "CCC": 0.4})
        _, stats2 = select_and_quote_routes(
            snap, rank_by="dexscreener", max_verify=1, projector=_FakeProjector(),
            quote_route_fn=fn2, hl_book_cache=object(),
        )
        self.assertEqual(fn2.calls, ["AAA"])
        self.assertEqual(stats2["rankBy"], "dexscreener")

    def test_prefilter_sanity_band_and_health(self):
        snap = _snapshot()
        snap["tickers"]["AAA"]["pools"][0]["priceUsd"] = 80.0       # 20% off HL mark
        snap["tickers"]["BBB"]["pools"][0]["liqUsd"] = 1_000.0      # unhealthy pool
        eligible, excluded = build_route_candidates(snap, sanity_band_pct=5.0)
        self.assertEqual([c["ticker"] for c in eligible], ["CCC"])
        reasons = {e["ticker"]: e["reason"].split(" ")[0] for e in excluded}
        self.assertEqual(reasons, {"AAA": "OUTSIDE_SANITY_BAND", "BBB": "NO_HEALTHY_POOL"})


class TestFallbackOrder(unittest.TestCase):
    def _fake_sources(self, outcomes, log):
        def make(name):
            def fn(chain, tin, tout, amt, *extra):
                log.append(name)
                res = outcomes[name]
                if isinstance(res, Exception):
                    raise res
                return res
            return fn
        return {n: make(n) for n in outcomes}

    def test_default_order_per_chain(self):
        self.assertEqual(QUOTE_SOURCE_ORDER["solana"], ["jupiter_lite", "raydium", "lifi"])
        for chain in ("ethereum", "base", "bsc"):
            self.assertEqual(QUOTE_SOURCE_ORDER[chain], ["kyberswap", "velora", "lifi"])

    def test_solana_falls_back_to_raydium(self):
        log = []
        fakes = self._fake_sources({
            "jupiter_lite": urllib.error.HTTPError("u", 429, "rate", {}, None),
            "raydium": (7_100_000_00, 0.01, "raydium", 0.02),  # 7.1 tokens @ 8 dp
            "lifi": (1, 0.0, "lifi", None),
        }, log)
        orig = dict(quotes.SOURCES)
        quotes.SOURCES.update(fakes)
        try:
            q, att = fetch_quote_with_fallback("solana", SOL_TOKEN["address"], 8, "buy", size_usd=1000)
        finally:
            quotes.SOURCES.clear()
            quotes.SOURCES.update(orig)
        self.assertEqual(log, ["jupiter_lite", "raydium"])
        self.assertEqual(q["quoteSource"], "raydium")
        self.assertTrue(q["fallbackUsed"])
        self.assertAlmostEqual(q["effectivePx"], 1000 / 7.1, places=4)
        self.assertEqual([a["source"] for a in att], ["jupiter_lite", "raydium"])
        self.assertEqual(att[0]["error"], "HTTP 429")

    def test_evm_falls_through_to_lifi(self):
        log = []
        fakes = self._fake_sources({
            "kyberswap": ValueError("no route"),
            "velora": (0, None, "velora", None),  # zero output counts as failure
            "lifi": (7 * 10**18, 0.4, "lifi:paraswap", None),
        }, log)
        orig = dict(quotes.SOURCES)
        quotes.SOURCES.update(fakes)
        try:
            q, att = fetch_quote_with_fallback("ethereum", ETH_TOKEN["address"], 18, "buy", size_usd=1000)
        finally:
            quotes.SOURCES.clear()
            quotes.SOURCES.update(orig)
        self.assertEqual(log, ["kyberswap", "velora", "lifi"])
        self.assertEqual(q["quoteSource"], "lifi")
        self.assertAlmostEqual(q["effectivePx"], 1000 / 7, places=4)
        self.assertEqual(q["gasUsd"], 0.4)

    def test_all_sources_fail(self):
        fail = lambda *a: (_ for _ in ()).throw(ValueError("down"))  # noqa: E731
        q, att = fetch_quote_with_fallback(
            "base", "0xabc", 8, "buy", size_usd=1000,
            sources=[("kyberswap", fail), ("velora", fail), ("lifi", fail)],
        )
        self.assertIsNone(q)
        self.assertEqual([a["ok"] for a in att], [False, False, False])

    def test_host_backoff_skips_host(self):
        t = [100.0]
        lim = HostLimiter(clock=lambda: t[0], sleep=lambda s: None)
        lim.acquire("api.example")
        self.assertEqual(lim.penalize("api.example"), 2.0)
        with self.assertRaises(HostBackoff):
            lim.acquire("api.example")
        t[0] += 2.5
        lim.acquire("api.example")  # cooled down
        self.assertEqual(lim.penalize("api.example"), 4.0)  # exponential


class TestNonExecutableBlock(unittest.TestCase):
    def _estimate_route(self):
        # Every executable source failed; DexScreener mid says a juicy +1% spread
        no_quote = lambda *a, **k: (None, [{"source": "kyberswap", "ok": False, "error": "HTTP 500"}])  # noqa: E731
        r = quote_spot_vs_hl_route(
            "NVDA", ETH_TOKEN, "xyz:NVDA", 1000.0, hl_fee_bps=0.9,
            dex_price_estimate=100.0, hl_book_cache=_FakeCache(_book(bid=101.0)),
            buy_quote_fn=no_quote,
        )
        return score_verified_route(r, hold_days=3.0, min_funding_apr=-100.0)

    def test_marked_dexscreener_estimate(self):
        r = self._estimate_route()
        self.assertEqual(r["quoteSource"], DEXSCREENER_ESTIMATE)
        self.assertFalse(r["executable"])
        self.assertFalse(r["verified"])
        self.assertEqual(r["skipReason"], "NON_EXECUTABLE_QUOTE")
        self.assertGreater(r["netEntryPct"], 0.5)  # looks profitable, still blocked

    def test_executor_and_paper_refuse_entry(self):
        r = self._estimate_route()
        limits = ExecutionLimits(min_net_entry_pct=0.0, min_total_edge_pct=-100.0)
        # Even with the skipReason stripped, executable=False alone blocks entry
        stripped = dict(r, skipReason=None)
        res = DualVenueExecutor(limits=limits).execute_pair(stripped, [], 0.0)
        self.assertFalse(res.ok)
        self.assertIn("NON_EXECUTABLE_QUOTE", res.reason)
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=str(Path(td) / "p.db"))
            try:
                out = pt.try_open_signal(r, limits)
                self.assertFalse(out["opened"])
                self.assertEqual(pt.list_open_positions(), [])
            finally:
                pt.close()

    def test_executable_route_still_opens(self):
        ok_quote = lambda *a, **k: (  # noqa: E731
            {"quoteSource": "kyberswap", "source": "kyberswap", "effectivePx": 100.0, "qty": 10.0,
             "gasUsd": 0.1, "route": "uniswap", "fallbackUsed": False},
            [{"source": "kyberswap", "ok": True, "error": None}],
        )
        r = quote_spot_vs_hl_route("NVDA", ETH_TOKEN, "xyz:NVDA", 1000.0, hl_fee_bps=0.9,
                                   hl_book_cache=_FakeCache(_book(bid=101.0)), buy_quote_fn=ok_quote)
        r = score_verified_route(r, hold_days=3.0, min_funding_apr=-100.0)
        self.assertTrue(r["executable"])
        self.assertIsNone(r["skipReason"])
        limits = ExecutionLimits(min_net_entry_pct=0.0, min_total_edge_pct=-100.0)
        self.assertTrue(DualVenueExecutor(limits=limits).execute_pair(r, [], 0.0).ok)


class TestHLBookFailure(unittest.TestCase):
    def test_retry_once_then_give_up(self):
        calls = []

        def boom(url, payload):
            calls.append(payload["coin"])
            raise TimeoutError("hl down")

        self.assertIsNone(fetch_hl_l2_book("xyz:NVDA", retries=1, post_fn=boom, retry_delay_s=0))
        self.assertEqual(len(calls), 2)

    def test_retry_recovers(self):
        seq = [TimeoutError("blip"), _book()]

        def flaky(url, payload):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        book = fetch_hl_l2_book("xyz:NVDA", retries=1, post_fn=flaky, retry_delay_s=0)
        self.assertEqual(book["attempts"], 2)

    def test_route_skipped_when_book_unavailable(self):
        ok_quote = lambda *a, **k: (  # noqa: E731
            {"quoteSource": "jupiter_lite", "source": "jupiter_lite", "effectivePx": 100.0, "qty": 10.0,
             "gasUsd": 0.01, "route": "jup", "fallbackUsed": False},
            [{"source": "jupiter_lite", "ok": True, "error": None}],
        )
        cache = HLBookCache(retries=1, post_fn=lambda u, p: {"levels": [[], []]}, retry_delay_s=0)
        r = quote_spot_vs_hl_route("NVDA", SOL_TOKEN, "xyz:NVDA", 1000.0, hl_book_cache=cache,
                                   buy_quote_fn=ok_quote)
        self.assertEqual(r["skipReason"], "HL_L2BOOK_UNAVAILABLE")
        self.assertIsNone(r["netEntryPct"])
        self.assertTrue(r["executable"])  # the quote was fine, the hedge leg was not
        scored = score_verified_route(r, min_funding_apr=-100.0)
        self.assertEqual(scored["skipReason"], "HL_L2BOOK_UNAVAILABLE")
        limits = ExecutionLimits(min_net_entry_pct=-100.0, min_total_edge_pct=-100.0)
        self.assertFalse(DualVenueExecutor(limits=limits).execute_pair(scored, [], 0.0).ok)


if __name__ == "__main__":
    unittest.main()
