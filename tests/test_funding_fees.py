#!/usr/bin/env python3
"""Offline tests: trailing-median funding projection, funding entry gate, per-market HL fee."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hl_info import (
    HL_XYZ_STANDARD_TAKER_BPS,
    FundingProjector,
    fetch_funding_history,
    hip3_taker_bps,
    median_funding_apr_pct,
    project_funding,
    rate_to_apr_pct,
    select_hl_taker_bps,
)
import tempfile
from datetime import datetime, timedelta, timezone

from executor import ExecutionLimits
from paper_trader import PaperTrader
from scanner import compute_opportunities, hl_taker_bps_for
from signals import funding_entry_gate, score_verified_route

HOUR_MS = 3_600_000
NOW_MS = 1_800_000_000_000


def _rows(rates, coin="xyz:NVDA", now_ms=NOW_MS):
    """Hourly rows ending at now_ms (oldest first)."""
    n = len(rates)
    return [
        {"coin": coin, "fundingRate": str(r), "premium": "0", "time": now_ms - (n - 1 - i) * HOUR_MS}
        for i, r in enumerate(rates)
    ]


def _base_route(**kw):
    r = {
        "ticker": "NVDA", "sizeUsd": 1000.0, "netEntryPct": 0.40,
        "grossSpreadPct": 0.50, "gasPct": 0.01, "hlFeePct": 0.09,
        "fundingAprPct": 5.5, "fundingHistoryOk": True,
    }
    r.update(kw)
    return r


class TestMedianProjection(unittest.TestCase):
    def test_median_ignores_spikes(self):
        base = 0.0000063  # ~5.5% APR
        rates = [base] * 160 + [0.0012, -0.0013] * 4  # huge +/- spikes
        proj = project_funding(_rows(rates), NOW_MS, lookback_days=7)
        self.assertTrue(proj["fundingHistoryOk"])
        self.assertAlmostEqual(proj["fundingAprPct"], round(rate_to_apr_pct(base), 2), places=2)
        # Latest print is a spike, kept separately for display only
        self.assertAlmostEqual(proj["fundingAprLatestPct"], round(rate_to_apr_pct(-0.0013), 2), places=2)
        self.assertLess(proj["fundingAprLatestPct"], -1000)

    def test_lookback_window_and_24h_median(self):
        # 10 days of data: first 7 days positive, last 3 days negative
        rates = [0.00001] * (7 * 24) + [-0.00002] * (3 * 24)
        proj = project_funding(_rows(rates), NOW_MS, lookback_days=2, short_window_hours=24)
        self.assertLess(proj["fundingAprPct"], 0)  # only last 2 days counted
        self.assertLessEqual(proj["fundingSamples"], 2 * 24 + 1)
        self.assertAlmostEqual(proj["fundingApr24hMedianPct"], round(rate_to_apr_pct(-0.00002), 2), places=2)

    def test_empty_history_falls_back_to_zero_and_flags(self):
        proj = project_funding([], NOW_MS, lookback_days=7, latest_apr_pct=50.0)
        self.assertFalse(proj["fundingHistoryOk"])
        self.assertEqual(proj["fundingAprPct"], 0.0)
        self.assertIsNone(proj["fundingApr24hMedianPct"])
        self.assertEqual(proj["fundingAprLatestPct"], 50.0)
        self.assertIsNone(median_funding_apr_pct([]))

    def test_projector_caches_per_coin_and_handles_errors(self):
        calls = []

        def fake_post(payload):
            calls.append(payload)
            if payload["coin"] == "xyz:BAD":
                raise OSError("network down")
            return _rows([0.00001] * 48, coin=payload["coin"])

        fp = FundingProjector(lookback_days=7, post=fake_post, now_ms=NOW_MS)
        a = fp.project("xyz:NVDA")
        b = fp.project("xyz:NVDA")
        self.assertEqual(a, b)
        self.assertEqual(len([c for c in calls if c["coin"] == "xyz:NVDA"]), 1)
        self.assertEqual(calls[0]["type"], "fundingHistory")
        self.assertEqual(calls[0]["startTime"], NOW_MS - 7 * 86_400_000)
        bad = fp.project("xyz:BAD")
        self.assertFalse(bad["fundingHistoryOk"])
        self.assertEqual(bad["fundingAprPct"], 0.0)

    def test_fetch_paginates_past_500_rows(self):
        full = _rows([0.00001] * 700)

        def fake_post(payload):
            start = payload["startTime"]
            return [r for r in full if r["time"] >= start][:500]

        rows = fetch_funding_history("xyz:NVDA", full[0]["time"], post=fake_post)
        self.assertEqual(len(rows), 700)


class TestFundingEntryGate(unittest.TestCase):
    def test_gate_function(self):
        self.assertIsNone(funding_entry_gate(5.5, True, 0.0))
        self.assertEqual(funding_entry_gate(0.0, True, 0.0), "FUNDING_BELOW_MIN")
        self.assertEqual(funding_entry_gate(-3.0, True, 0.0), "FUNDING_BELOW_MIN")
        self.assertEqual(funding_entry_gate(4.0, True, 5.0), "FUNDING_BELOW_MIN")
        self.assertEqual(funding_entry_gate(99.0, False, 0.0), "FUNDING_HISTORY_UNAVAILABLE")

    def test_positive_median_passes(self):
        s = score_verified_route(_base_route(fundingAprPct=5.5))
        self.assertIsNone(s["skipReason"])
        self.assertIn("ACTIONABLE_EDGE", s["flags"])

    def test_mildly_negative_median_blocked(self):
        # Old rule only skipped at <= -20% APR; new rule blocks anything <= min (0.0)
        s = score_verified_route(_base_route(fundingAprPct=-2.0))
        self.assertEqual(s["skipReason"], "FUNDING_BELOW_MIN")
        self.assertNotIn("ACTIONABLE_EDGE", s["flags"])

    def test_configurable_min(self):
        s = score_verified_route(_base_route(fundingAprPct=5.5), min_funding_apr=8.0)
        self.assertEqual(s["skipReason"], "FUNDING_BELOW_MIN")

    def test_missing_history_treated_as_zero_and_flagged(self):
        s = score_verified_route(_base_route(fundingAprPct=40.0, fundingHistoryOk=False))
        self.assertEqual(s["fundingAprPct"], 0.0)
        self.assertEqual(s["expectedFundingPct"], 0.0)
        self.assertIn("FUNDING_HISTORY_UNAVAILABLE", s["flags"])
        self.assertEqual(s["skipReason"], "FUNDING_HISTORY_UNAVAILABLE")


class TestHlFeeSelection(unittest.TestCase):
    def test_formula(self):
        self.assertAlmostEqual(hip3_taker_bps(False, 1.0), 9.0)
        self.assertAlmostEqual(hip3_taker_bps(True, 1.0), 0.9)
        self.assertAlmostEqual(hip3_taker_bps(False, 0.0), 4.5)
        self.assertAlmostEqual(hip3_taker_bps(False, 3.0), 27.0)
        self.assertAlmostEqual(hip3_taker_bps(True, 3.01), 2.709)

    def test_select_from_meta(self):
        growth = {"name": "xyz:NVDA", "growthMode": "enabled", "deployerFeeScale": "1.0"}
        std = {"name": "xyz:MSTR", "deployerFeeScale": "1.0"}  # growthMode absent
        self.assertEqual(select_hl_taker_bps(growth), (0.9, "growth"))
        self.assertEqual(select_hl_taker_bps(std), (9.0, "standard"))
        self.assertEqual(select_hl_taker_bps(None), (HL_XYZ_STANDARD_TAKER_BPS, "default"))
        self.assertEqual(select_hl_taker_bps(growth, override_bps=9.0), (9.0, "override"))

    def test_scanner_helper_and_entry_cost(self):
        self.assertEqual(hl_taker_bps_for(None), (9.0, "default"))
        self.assertEqual(hl_taker_bps_for({"hlTakerBps": 0.9, "hlFeeSource": "growth"}), (0.9, "growth"))
        self.assertEqual(hl_taker_bps_for({"hlTakerBps": 0.9}, 9.0), (9.0, "override"))

        pool = {
            "ticker": "NVDA", "issuer": "xStocks", "chain": "solana", "dexLabel": "raydium",
            "symbol": "NVDAx", "quote": "USDC", "priceUsd": 100.0, "liqUsd": 1e6,
            "baseUsd": 5e5, "quoteUsd": 5e5, "vol24hUsd": 1e5, "pairAddress": "p1", "url": "u",
        }
        registry = {"tickers": {"NVDA": {"hyperliquid": "xyz:NVDA"}}}

        def opp(hl_entry, override=None):
            hl = {"xyz:NVDA": {"markPx": 101.0, "fundingAprPct": 5.0, "openInterestUsd": 1e6, **hl_entry}}
            ops = compute_opportunities({"NVDA": [pool]}, hl, registry, 1000.0, 5.0, 0, 0, 0, hl_fee_bps=override)
            return next(o for o in ops if o["type"] == "spot_vs_hl_perp")

        g = opp({"hlTakerBps": 0.9, "hlFeeSource": "growth"})
        s = opp({"hlTakerBps": 9.0, "hlFeeSource": "standard"})
        o = opp({"hlTakerBps": 0.9, "hlFeeSource": "growth"}, override=9.0)
        self.assertAlmostEqual(g["feePct"], round((5.0 + 0.9) / 100.0, 3))
        self.assertAlmostEqual(s["feePct"], round((5.0 + 9.0) / 100.0, 3))
        self.assertEqual(o["hlFeeBps"], 9.0)
        self.assertEqual(o["hlFeeSource"], "override")

    def test_exit_fee_follows_route_fee(self):
        growth = score_verified_route(_base_route(hlFeePct=0.009))
        std = score_verified_route(_base_route(hlFeePct=0.09))
        legacy = score_verified_route({k: v for k, v in _base_route().items() if k != "hlFeePct"})
        self.assertAlmostEqual(growth["hlExitFeePct"], 0.009)
        self.assertAlmostEqual(std["hlExitFeePct"], 0.09)
        self.assertAlmostEqual(legacy["hlExitFeePct"], 0.09)  # conservative default
        self.assertGreater(growth["totalEdgePct"], std["totalEdgePct"])


class TestExitUses24hMedian(unittest.TestCase):
    def _open(self, pt, t0):
        sig = {
            "ticker": "NVDA", "symbol": "NVDAx", "chain": "solana", "issuer": "xStocks",
            "address": "0xabc", "decimals": 8, "hlCoin": "xyz:NVDA", "sizeUsd": 1000.0,
            "qty": 7.142857, "buyPx": 140.0, "buySource": "jupiter", "gasUsd": 0.01,
            "hlShortVwap": 141.0, "hlFeeUsd": 0.09, "grossSpreadPct": 0.71,
            "netEntryPct": 0.66, "netEntryUsd": 6.6, "fundingAprPct": 5.5,
            "totalEdgePct": 0.60, "regime": "us_market_open", "flags": ["ACTIONABLE_EDGE"],
            "skipReason": None,
        }
        self.assertTrue(pt.try_open_signal(sig, ExecutionLimits(requested_leverage=1.0), now=t0)["opened"])

    def _run(self, median_24h):
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=Path(td) / "t.db", initial_reserve_usd=2000.0)
            t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
            self._open(pt, t0)
            # Basis still wide (no convergence); one hourly print is a -900% APR spike
            hl_live = {"xyz:NVDA": {
                "markPx": 141.0, "fundingAprPct": -900.0, "fundingHr": -9.0 / (24 * 365),
                "fundingApr24hMedianPct": median_24h, "hlTakerBps": 0.9,
            }}
            actions = pt.update_open_positions({"0xabc": 140.0}, hl_live, now=t0 + timedelta(hours=2))
            pt.close()
            return actions

    def test_single_spike_does_not_force_exit(self):
        self.assertEqual(self._run(median_24h=6.0), [])

    def test_sustained_negative_24h_median_exits(self):
        actions = self._run(median_24h=-40.0)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["action"], "CLOSED")
        self.assertIn("FUNDING_FLIP", actions[0]["reason"])


if __name__ == "__main__":
    unittest.main()
