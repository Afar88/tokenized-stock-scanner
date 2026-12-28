#!/usr/bin/env python3
"""Unit tests for Stages 1–4 engine (offline, deterministic, stdlib unittest)."""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from executor import DualVenueExecutor, ExecutionLimits, PaperVenueAdapter
from margin_guard import calc_short_liq_price, evaluate_short_margin
from paper_trader import PaperTrader
from quotes import walk_l2_book
from signals import clamp_leverage, evaluate_exit_signal, get_market_regime, score_verified_route


class TestStage1Quotes(unittest.TestCase):
    def test_walk_l2_book_vwap_and_slippage(self):
        bids = [
            {"px": "100.00", "sz": "5"},   # $500
            {"px": "99.50", "sz": "10"},   # $995
            {"px": "99.00", "sz": "10"},   # $990
        ]
        fill = walk_l2_book(bids, 1000.0)
        self.assertEqual(fill["filledUsd"], 1000.0)
        self.assertEqual(fill["unfilledUsd"], 0.0)
        self.assertEqual(fill["levelsUsed"], 2)
        # 5 qty @ 100 + (500/99.5) qty @ 99.5
        expected_qty = 5.0 + (500.0 / 99.5)
        self.assertAlmostEqual(fill["qty"], expected_qty, places=5)
        self.assertLess(fill["vwap"], 100.0)
        self.assertGreater(fill["slippageBps"], 0.0)

    def test_walk_l2_book_partial_fill(self):
        asks = [{"px": "50.00", "sz": "4"}]  # $200 max
        fill = walk_l2_book(asks, 500.0)
        self.assertEqual(fill["filledUsd"], 200.0)
        self.assertEqual(fill["unfilledUsd"], 300.0)


class TestStage2Signals(unittest.TestCase):
    def test_leverage_clamping_by_tier(self):
        lev, tier, clamped = clamp_leverage("MSTR", 5.0)
        self.assertEqual((lev, tier, clamped), (2.0, "volatile", True))
        lev2, tier2, clamped2 = clamp_leverage("NVDA", 5.0)
        self.assertEqual((lev2, tier2, clamped2), (3.0, "standard", True))
        lev3, tier3, clamped3 = clamp_leverage("AAPL", 5.0)
        self.assertEqual((lev3, tier3, clamped3), (5.0, "bluechip", False))

    def test_market_regime_weekend_vs_open(self):
        sun = datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(get_market_regime(sun)["regime"], "weekend")
        mon_open = datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc)  # 11:00 ET
        self.assertEqual(get_market_regime(mon_open)["regime"], "us_market_open")

    def test_negative_funding_trap_flagged(self):
        route = {
            "ticker": "SOXL", "sizeUsd": 1000.0, "netEntryPct": 0.40,
            "grossSpreadPct": 0.50, "fundingAprPct": -80.0, "gasPct": 0.01,
        }
        scored = score_verified_route(route, hold_days=3.0)
        self.assertIn("NEGATIVE_FUNDING_TRAP", scored["flags"])
        self.assertEqual(scored["skipReason"], "NEGATIVE_FUNDING_TRAP")
        self.assertLess(scored["totalEdgePct"], 0.0)

    def test_exit_signal_convergence(self):
        ex, reason = evaluate_exit_signal(
            entry_spot_px=100.0, entry_hl_px=101.0,
            cur_spot_px=100.5, cur_hl_px=100.52,
            funding_apr_pct=5.0, hours_held=2.0,
        )
        self.assertTrue(ex)
        self.assertIn("CONVERGED", reason)


class TestStage3Executor(unittest.TestCase):
    def _sample_signal(self, **overrides):
        s = {
            "ticker": "MU", "symbol": "MUon", "chain": "ethereum", "issuer": "Ondo",
            "address": "0x0000000000000000000000000000000000000001", "decimals": 18,
            "hlCoin": "xyz:MU", "sizeUsd": 1000.0, "qty": 1.35, "buyPx": 735.0,
            "buySource": "kyberswap", "gasUsd": 0.5, "hlShortVwap": 740.5,
            "hlFeeUsd": 0.45, "grossSpreadPct": 0.75, "netEntryPct": 0.65,
            "netEntryUsd": 6.5, "fundingAprPct": 5.5, "totalEdgePct": 0.58,
            "regime": "us_market_open", "flags": ["ACTIONABLE_EDGE"], "skipReason": None,
        }
        s.update(overrides)
        return s

    def test_rollback_when_hl_hedge_fails(self):
        ex = DualVenueExecutor(
            adapter=PaperVenueAdapter(simulate_hedge_fail=True),
            limits=ExecutionLimits(requested_leverage=3.0),
        )
        res = ex.execute_pair(self._sample_signal(), open_positions=[])
        self.assertFalse(res.ok)
        self.assertEqual(res.state, "ROLLED_BACK")
        self.assertIn("ROLLBACK", res.history)
        self.assertTrue(res.rollback_fill.get("ok"))

    def test_live_mode_blocked_without_env(self):
        ex = DualVenueExecutor(live_mode=True)
        res = ex.execute_pair(self._sample_signal(), open_positions=[])
        self.assertFalse(res.ok)
        self.assertEqual(res.state, "BLOCKED_LIVE")


class TestStage4MarginGuardAndPaperTrader(unittest.TestCase):
    def test_margin_guard_5x_top_up_and_trim(self):
        liq = calc_short_liq_price(100.0, 1000.0, 200.0)  # 5x short
        self.assertAlmostEqual(liq, 117.0732, places=3)

        # Price spikes to 108 -> distance < 15% -> TOP_UP with reserve
        mh_top = evaluate_short_margin(100.0, 108.0, 1000.0, 200.0, reserve_available_usd=5000.0)
        self.assertEqual(mh_top.action, "TOP_UP")
        self.assertGreater(mh_top.top_up_usd, 0.0)

        # No reserve -> AUTO_TRIM 50%
        mh_trim = evaluate_short_margin(100.0, 108.0, 1000.0, 200.0, reserve_available_usd=0.0)
        self.assertEqual(mh_trim.action, "AUTO_TRIM")
        self.assertEqual(mh_trim.trim_fraction, 0.50)

        # Price spikes past liq -> LIQUIDATED
        mh_liq = evaluate_short_margin(100.0, 120.0, 1000.0, 200.0, reserve_available_usd=0.0)
        self.assertEqual(mh_liq.status, "LIQUIDATED")

    def test_paper_trader_open_fund_close_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            pt = PaperTrader(db_path=db, initial_reserve_usd=2000.0)
            sig = {
                "ticker": "NVDA", "symbol": "NVDAx", "chain": "solana", "issuer": "xStocks",
                "address": "0xabc", "decimals": 8, "hlCoin": "xyz:NVDA", "sizeUsd": 1000.0,
                "qty": 7.142857, "buyPx": 140.0, "buySource": "jupiter", "gasUsd": 0.01,
                "hlShortVwap": 141.0, "hlFeeUsd": 0.45, "grossSpreadPct": 0.71,
                "netEntryPct": 0.66, "netEntryUsd": 6.6, "fundingAprPct": 12.0,
                "totalEdgePct": 0.60, "regime": "us_market_open", "flags": ["ACTIONABLE_EDGE"],
                "skipReason": None,
            }
            t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
            opened = pt.try_open_signal(sig, ExecutionLimits(requested_leverage=5.0), now=t0)
            self.assertTrue(opened["opened"])
            self.assertEqual(opened["leverage"], 3.0)  # NVDA clamped to standard 3x

            # Advance 24h and converge prices -> accrues positive funding & closes cleanly
            t1 = t0 + timedelta(hours=24)
            hl_live = {"xyz:NVDA": {"markPx": 140.5, "fundingAprPct": 12.0, "fundingHr": 0.12 / (24 * 365)}}
            actions = pt.update_open_positions({"0xabc": 140.48}, hl_live, now=t1)
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["action"], "CLOSED")

            rep = pt.get_report()
            self.assertEqual(rep["closedTrades"], 1)
            self.assertEqual(rep["winRatePct"], 100.0)
            self.assertGreater(rep["totalFundingAccruedUsd"], 0.25)
            self.assertGreater(rep["totalRealizedPnlUsd"], 4.0)
            pt.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
