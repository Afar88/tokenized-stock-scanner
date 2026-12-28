#!/usr/bin/env python3
"""Offline tests for the funding-carry mode (carry.py, carry paths in paper_trader / scanner / ci)."""

import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from carry import (
    CarryConfig,
    carry_exit_reason,
    conservative,
    plan_entries,
    pool_capped_size,
    scale_route,
    score_carry_route,
)
from executor import DualVenueExecutor, ExecutionLimits
from hl_info import project_funding
from paper_trader import PaperTrader
from risk_rules import RiskConfig, RiskContext
from test_review_round2 import NOW, _eq, _hl, _risk_get, _signal

CFG = CarryConfig()


def _fund(f7=8.0, f3=None, f24=None, **kw):
    f3 = f7 if f3 is None else f3
    f24 = f3 if f24 is None else f24
    d = {"fundingAprMedianPct": f7, "fundingAprTrimmedMeanPct": f7 + 0.5,
         "fundingApr3dMedianPct": f3, "fundingApr3dTrimmedMeanPct": f3 + 0.5,
         "fundingApr24hMedianPct": f24, "fundingApr24hTrimmedMeanPct": f24 + 0.5, "fundingHistoryOk": True}
    d.update(kw)
    return d


def _route(f7=8.0, f3=None, f24=None, net=-0.02, gross=0.0, **kw):
    r = _signal(netEntryPct=net, grossSpreadPct=gross, hlFeePct=0.009, gasPct=0.001, priceImpactPct=0.01,
                poolLiqUsd=2_000_000.0, totalEdgePct=0.0, fundingAprPct=f7, **_fund(f7, f3, f24))
    r.update(kw)
    return r


class TestCarryScoring(unittest.TestCase):
    def test_enterable_route_and_score(self):
        out = score_carry_route(_route(f7=8.0, net=-0.02), CFG)
        self.assertIsNone(out["carrySkip"])
        self.assertAlmostEqual(out["carryF7"], 8.0)          # lower of median 8.0 and trimmed 8.5
        rt = 0.009 + 0.001 + 0.03 + 0.02                      # fee + gas + min exit dex + entry cost
        self.assertAlmostEqual(out["carryRtPct"], rt, places=6)
        self.assertAlmostEqual(out["carryScoreApr"], 8.0 - rt * 365 / 30, places=3)
        self.assertLess(out["carryPaybackDays"], 7)

    def test_discount_gets_no_credit(self):
        a = score_carry_route(_route(net=0.30, gross=0.31), CFG)
        b = score_carry_route(_route(net=0.0, gross=0.01), CFG)
        self.assertEqual(a["carryRtPct"], b["carryRtPct"])

    def test_entry_needs_both_windows_above_threshold(self):
        self.assertIn("CARRY_FUNDING_BELOW_ENTRY", score_carry_route(_route(f7=8.0, f3=4.0), CFG)["carrySkip"])
        self.assertIn("CARRY_FUNDING_BELOW_ENTRY", score_carry_route(_route(f7=4.9, f3=9.0), CFG)["carrySkip"])

    def test_sharp_flip_blocks_entry(self):
        self.assertIn("CARRY_FUNDING_FLIP", score_carry_route(_route(f7=8, f3=6, f24=-30), CFG)["carrySkip"])

    def test_adverse_basis_cap(self):
        self.assertIn("CARRY_BASIS_ADVERSE", score_carry_route(_route(net=-0.41, gross=-0.40), CFG)["carrySkip"])
        self.assertIsNone(score_carry_route(_route(f7=20.0, net=-0.11, gross=-0.10), CFG)["carrySkip"])

    def test_payback_must_be_within_n_days(self):
        out = score_carry_route(_route(f7=5.5, net=-0.20, gross=-0.19), CFG)
        self.assertIn("CARRY_PAYBACK_SLOW", out["carrySkip"])
        self.assertGreater(out["carryPaybackDays"], 7)

    def test_missing_history_and_non_executable(self):
        self.assertEqual(score_carry_route(_route(fundingHistoryOk=False), CFG)["carrySkip"], "FUNDING_HISTORY_UNAVAILABLE")
        out = score_carry_route(_route(executable=False, skipReason="NON_EXECUTABLE_QUOTE"), CFG)
        self.assertEqual(out["carrySkip"], "NON_EXECUTABLE_QUOTE")
        self.assertIsNone(out["carryScoreApr"])

    def test_conservative_helper(self):
        self.assertEqual(conservative(3.0, None, 2.0), 2.0)
        self.assertIsNone(conservative(None, None))


class TestCarryExit(unittest.TestCase):
    def test_hysteresis_band_holds(self):
        self.assertIsNone(carry_exit_reason(3.0, 3.0, 50, CFG))     # between exit 1% and entry 5%: hold
        self.assertIn("FUNDING_LOW", carry_exit_reason(0.5, 2.0, 50, CFG))

    def test_sharp_flip_needs_an_hour(self):
        self.assertIsNone(carry_exit_reason(4.0, -30.0, 0.5, CFG))
        self.assertIn("FUNDING_FLIP", carry_exit_reason(4.0, -30.0, 2.0, CFG))

    def test_project_funding_has_3d_window(self):
        now = 1_000 * 86_400_000
        rows = [{"time": now - h * 3_600_000, "fundingRate": (0.00001 if h < 72 else 0.0)} for h in range(1, 168)]
        p = project_funding(rows, now)
        self.assertAlmostEqual(p["fundingApr3dMedianPct"], 0.00001 * 8760 * 100, places=2)
        self.assertLess(p["fundingAprMedianPct"], p["fundingApr3dMedianPct"])


class TestCarryPlanning(unittest.TestCase):
    def _c(self, sym, coin, score, f7=None, rt=0.05):
        return {"symbol": sym, "hlCoin": coin, "carryScoreApr": score, "carryF7": f7 if f7 is not None else score + 1,
                "carryRtPct": rt}

    def test_fill_free_slots_one_per_coin(self):
        cands = [self._c("NVDAc", "xyz:NVDA", 8), self._c("NVDAx", "xyz:NVDA", 7.5), self._c("GOOGLc", "xyz:GOOGL", 7),
                 self._c("MUc", "xyz:MU", 6)]
        plan = plan_entries(cands, [], {}, {}, {}, CarryConfig(slots=2))
        self.assertEqual([c["symbol"] for c in plan["open"]], ["NVDAc", "GOOGLc"])
        self.assertIsNone(plan["rotate"])

    def test_skips_coin_already_held(self):
        held = [{"id": 1, "hl_coin": "xyz:NVDA"}]
        plan = plan_entries([self._c("NVDAx", "xyz:NVDA", 9), self._c("MUc", "xyz:MU", 6)], held, {1: 8}, {1: 0.05},
                            {1: 10}, CarryConfig(slots=3))
        self.assertEqual([c["symbol"] for c in plan["open"]], ["MUc"])

    def test_rotation_when_clearly_better(self):
        held = [{"id": 1, "hl_coin": "xyz:TSLA"}, {"id": 2, "hl_coin": "xyz:AMZN"}]
        cfg = CarryConfig(slots=2)
        cand = [self._c("NVDAc", "xyz:NVDA", 11, f7=12, rt=0.05)]
        plan = plan_entries(cand, held, {1: 2.0, 2: 6.0}, {1: 0.04, 2: 0.04}, {1: 100, 2: 100}, cfg)
        self.assertEqual(plan["rotate"]["closeId"], 1)
        self.assertIn("ROTATE -> NVDAc", plan["rotate"]["reason"])
        # too young to rotate
        plan = plan_entries(cand, held, {1: 2.0, 2: 6.0}, {1: 0.04, 2: 0.04}, {1: 10, 2: 10}, cfg)
        self.assertIsNone(plan["rotate"])
        # not better by the margin after switch costs
        plan = plan_entries([self._c("NVDAc", "xyz:NVDA", 4, f7=4.5, rt=0.05)], held, {1: 2.0, 2: 6.0},
                            {1: 0.04, 2: 0.04}, {1: 100, 2: 100}, cfg)
        self.assertIsNone(plan["rotate"])

    def test_entries_blocked_flag(self):
        self.assertEqual(plan_entries([self._c("A", "c", 9)], [], {}, {}, {}, CFG, entries_blocked=True)["open"], [])

    def test_pool_cap_and_scaling(self):
        self.assertEqual(pool_capped_size(20_000, 500_000, 2.0), 10_000)
        self.assertEqual(pool_capped_size(1_000, 500_000, 2.0), 1_000)
        self.assertEqual(pool_capped_size(1_000, None, 2.0), 1_000)
        r = scale_route(_signal(sizeUsd=1000.0, qty=7.0, rawQty=7.0, hlFeeUsd=0.09), 500.0)
        self.assertEqual(r["sizeUsd"], 500.0)
        self.assertAlmostEqual(r["qty"], 3.5)
        self.assertAlmostEqual(r["hlFeeUsd"], 0.045)

    def test_executor_one_position_per_coin(self):
        ex = DualVenueExecutor(limits=ExecutionLimits(one_position_per_coin=True, min_net_entry_pct=-1e9))
        ok, reason, *_ = ex.precheck(_signal(address="other"), [{"ticker": "NVDA", "address": "x", "hl_coin": "xyz:NVDA",
                                                                 "size_usd": 1000.0}], 0.0)
        self.assertFalse(ok)
        self.assertIn("COIN_ALREADY_OPEN", reason)


class _CarryTrader(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.pt = PaperTrader(db_path=Path(self.td.name) / "c.db", initial_reserve_usd=1000.0)
        self.pt.set_meta("carry_budget_usd", "5000")

    def tearDown(self):
        self.pt.close()
        self.td.cleanup()

    def open_carry(self, t0=NOW - timedelta(days=2), lev=2.0, **kw):
        res = self.pt.try_open_signal(_signal(strategy="carry", netEntryPct=-0.02, **kw),
                                      ExecutionLimits(requested_leverage=lev, min_net_entry_pct=-1e9,
                                                      min_total_edge_pct=-1e9), now=t0)
        self.assertTrue(res["opened"], res)
        return self.pt.list_open_positions()[-1]


class TestCarryLedger(_CarryTrader):
    def test_no_take_profit_holds_on_good_funding(self):
        p = self.open_carry()
        self.assertEqual(p["strategy"], "carry")
        # big executable profit (+2%) that would trigger the gap TAKE_PROFIT: carry keeps holding
        acts = self.pt.update_open_positions({}, _hl(140.0, **_fund(8.0)), now=NOW,
                                             exec_quotes={p["id"]: _eq(1015.0, 140.0)})
        self.assertFalse([a for a in acts if a["action"] == "CLOSED"])
        q = self.pt.list_open_positions()[0]
        self.assertAlmostEqual(q["spot_pnl_usd"], 15.0, places=3)
        self.assertAlmostEqual(q["perp_pnl_usd"], (144.0 - 140.0) * 7.0, places=3)
        self.assertGreater(q["fees_usd"], 0.09)

    def test_funding_low_exit_and_report(self):
        p = self.open_carry()
        hl = _hl(144.0, **_fund(6.0, f3=0.4))
        acts = self.pt.update_open_positions({}, hl, now=NOW, exec_quotes={p["id"]: _eq(1000.0, 144.0)})
        self.assertEqual(acts[-1]["action"], "CLOSED")
        self.assertIn("FUNDING_LOW", acts[-1]["reason"])
        rep = self.pt.carry_report(now=NOW)
        self.assertEqual(rep["closedCount"], 1)
        pos = rep["positions"][0]
        # net = funding + spot + perp - fees (+ other, here 0)
        self.assertAlmostEqual(pos["netUsd"], pos["fundingUsd"] + pos["spotPnlUsd"] + pos["perpPnlUsd"]
                               - pos["feesUsd"] + pos["otherUsd"], places=2)
        self.assertAlmostEqual(pos["otherUsd"], 0.0, places=2)
        self.assertGreater(pos["fundingUsd"], 0.0)   # rate x hours over 2 days at 6% APR
        self.assertEqual(rep["totalCapitalUsd"], 5000.0 + 1000.0)   # budget + initial reserve (no open margin)
        self.assertIsNotNone(rep["aprOnCapitalPct"])
        self.assertIn("carry", self.pt.get_report())

    def test_sharp_flip_exit(self):
        p = self.open_carry()
        acts = self.pt.update_open_positions({}, _hl(144.0, **_fund(6.0, f3=3.0, f24=-40.0)), now=NOW,
                                             exec_quotes={p["id"]: _eq(1000.0, 144.0)})
        self.assertIn("FUNDING_FLIP", acts[-1]["reason"])

    def test_gap_positions_keep_gap_exits(self):
        self.pt.try_open_signal(_signal(), ExecutionLimits(), now=NOW - timedelta(hours=2))
        p = self.pt.list_open_positions()[0]
        self.assertEqual(p["strategy"], "gap")
        acts = self.pt.update_open_positions({}, _hl(140.0, **_fund(8.0)), now=NOW,
                                             exec_quotes={p["id"]: _eq(1015.0, 140.0)})
        self.assertIn("TAKE_PROFIT", acts[-1]["reason"])

    def test_forced_rotation_close_only_touches_that_position(self):
        a = self.open_carry()
        b = self.open_carry(address="b", symbol="NVDAc")
        hl = _hl(144.0, **_fund(8.0))
        acts = self.pt.update_open_positions({}, hl, now=NOW, exec_quotes={a["id"]: _eq(1000.0, 144.0),
                                                                          b["id"]: _eq(1000.0, 144.0)},
                                             force_exits={a["id"]: "ROTATE -> X"}, only_ids={a["id"]})
        self.assertEqual(acts, [{"positionId": a["id"], "ticker": "NVDA", "action": "CLOSED", "reason": "ROTATE -> X",
                                 "pnlUsd": acts[0]["pnlUsd"]}])
        self.assertEqual([p["id"] for p in self.pt.list_open_positions()], [b["id"]])
        self.assertEqual(self.pt.carry_report(now=NOW)["rotations"], 1)

    def test_multiplier_change_rehedges_instead_of_closing(self):
        p = self.open_carry(rawQty=7.0, qty=7.0, multiplier=1.0)
        acts = self.pt.update_open_positions({}, _hl(144.0, **_fund(8.0)), now=NOW,
                                             exec_quotes={p["id"]: _eq(1000.0, 144.0, mult=1.01)},
                                             current_multipliers={"nvdaxaddr": 1.01})
        self.assertEqual(acts[0]["action"], "REHEDGE")
        q = self.pt.list_open_positions()[0]
        self.assertAlmostEqual(q["qty"], 7.07, places=6)
        self.assertAlmostEqual(q["raw_qty"], 7.0, places=6)
        self.assertAlmostEqual(q["multiplier"], 1.01)
        self.assertEqual(q["rehedge_count"], 1)
        self.assertLess(q["realized_partial_usd"], 0.0)  # the taker fee on the added 0.07 shares
        # blended entry price: 7 @ 144.0 + 0.07 @ 144.0 = 144.0
        self.assertAlmostEqual(q["entry_hl_px"], 144.0, places=6)
        # same multiplier next run: nothing to do
        acts = self.pt.update_open_positions({}, _hl(144.0, **_fund(8.0)), now=NOW + timedelta(hours=1),
                                             exec_quotes={p["id"]: _eq(1000.0, 144.0, mult=1.01)},
                                             current_multipliers={"nvdaxaddr": 1.01})
        self.assertFalse([a for a in acts if a["action"] == "REHEDGE"])


class TestRunCarryEntries(_CarryTrader):
    def _args(self, **kw):
        a = dict(size=1000.0, max_pool_share_pct=2.0, trim_cooldown_hours=4.0, leverage=3.0, leverage_caps="interim")
        a.update(kw)
        return SimpleNamespace(**a)

    def _ctx(self, now):
        return RiskContext(now, RiskConfig(vol_enabled=False, earnings_enabled=False, confirm_runs=2),
                           get=_risk_get(), tickers=["NVDA", "GOOGL"])

    def _routes(self):
        return [
            _route(f7=9.0, net=-0.01, ticker="NVDA", symbol="NVDAc", address="nvdac", hlCoin="xyz:NVDA"),
            _route(f7=8.5, net=-0.01, ticker="NVDA", symbol="NVDAx", address="nvdax", hlCoin="xyz:NVDA"),
            _route(f7=3.0, net=0.05, ticker="GOOGL", symbol="GOOGLc", address="googlc", hlCoin="xyz:GOOGL"),
            _route(f7=8.0, net=-0.01, ticker="GOOGL", symbol="GOOGLx", address="googlx", hlCoin="xyz:GOOGL",
                   poolLiqUsd=10_000.0),
        ]

    def test_confirmation_then_one_entry_per_coin(self):
        from scanner import run_carry_entries

        hl = {"xyz:NVDA": {"markPx": 144.0, "oraclePx": 144.0, "hlTakerBps": 0.9, "maxLeverage": 10.0, **_fund(9.0)},
              "xyz:GOOGL": {"markPx": 290.0, "oraclePx": 290.0, "hlTakerBps": 0.9, "maxLeverage": 10.0, **_fund(3.0)}}
        cfg = CarryConfig(slots=5)
        snap: dict = {}
        r1 = self._routes()
        run_carry_entries(self.pt, r1, snap, self._args(), cfg, self._ctx(NOW), {}, {}, hl, {}, lambda p: (None, None),
                          {}, NOW)
        self.assertEqual(snap["entryStats"]["opened"], 0)       # first sighting awaits the 2nd-run confirmation
        self.assertEqual(snap["riskStats"]["awaitingConfirmation"], 2)
        snap = {}
        t2 = NOW + timedelta(minutes=15)
        run_carry_entries(self.pt, self._routes(), snap, self._args(), cfg, self._ctx(t2), {}, {}, hl, {},
                          lambda p: (None, None), {}, t2)
        self.assertEqual(snap["carryPlan"]["opened"], ["NVDAc"])  # best NVDA pair only; GOOGL funding too low
        reasons = snap["carryPlan"]["skipReasons"]
        self.assertIn("CARRY_FUNDING_BELOW_ENTRY", reasons)
        self.assertIn("CARRY_POOL_TOO_SMALL", reasons)            # $10k pool x 2% = $200 < 25% of a $1k slot
        p = self.pt.list_open_positions()
        self.assertEqual(len(p), 1)
        self.assertEqual((p[0]["symbol"], p[0]["strategy"], p[0]["leverage"]), ("NVDAc", "carry", 2.0))
        self.assertIsNotNone(self.pt.get_meta("carry_started_at"))


class TestDailyReportConversion(unittest.TestCase):
    def test_old_table_rows_are_kept_in_new_columns(self):
        from ci.paper_run import DAILY_COLUMNS, ensure_daily_file

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "2026-12-28.md"
            f.write_text(
                "# Paper trading runs, 2026-12-28 (UTC)\n\n"
                "| Time (UTC) | Status | Routes quoted | Best executable net | Best route | Opened | Closed | Open positions | Unrealized PnL | Realized PnL | Note |\n"
                "| :--- | :--- | ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: | :--- |\n"
                "| 17:53 | OK | 53 | +0.009% | AMZNc xyz:AMZN | 0 | 0 | 0 | $+0.00 | $+0.00 | workflow_dispatch |\n",
                encoding="utf-8")
            ensure_daily_file(f, "2026-12-28")
            lines = f.read_text(encoding="utf-8").splitlines()
            self.assertEqual(sum(1 for ln in lines if ln.startswith("| Time")), 1)
            row = [ln for ln in lines if ln.startswith("| 17:53")][0]
            cells = [c.strip() for c in row.strip("|").split("|")]
            self.assertEqual(len(cells), len(DAILY_COLUMNS))
            self.assertEqual(cells[DAILY_COLUMNS.index("Mode")], "gap")
            self.assertEqual(cells[DAILY_COLUMNS.index("Best route")], "AMZNc xyz:AMZN")
            ensure_daily_file(f, "2026-12-28")   # idempotent
            self.assertEqual(f.read_text(encoding="utf-8").splitlines(), lines)


if __name__ == "__main__":
    unittest.main()
