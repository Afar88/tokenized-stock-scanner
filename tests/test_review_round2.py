#!/usr/bin/env python3
"""Offline tests for review round 2: share multipliers, executable exits, AUTO_TRIM,
per-asset maintenance margin, stale data, paper leverage caps, the mediums, and the
new risk rules (earnings, weekend/holiday regime, volatility/news, ex-dividend).
Every network call is replaced by a fake."""

import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import multipliers as M
from executor import DualVenueExecutor, ExecutionLimits
from hl_info import (
    MarketHistory,
    fetch_xyz_max_leverage,
    maint_margin_rate_for,
    project_funding,
    rate_to_apr_pct,
)
from margin_guard import calc_short_liq_price, evaluate_short_margin
from paper_trader import PaperTrader
from quotes import quote_position_exit, quote_spot_vs_hl_route, walk_l2_book_qty
from risk_rules import (
    INTERIM_LEVERAGE_CAPS,
    EarningsCalendar,
    MarketCalendar,
    RiskConfig,
    RiskContext,
    discovery_bound_pct,
    exdiv_blocks,
    liq_distance_pct_at,
    min_liq_distance_pct,
    regime_leverage_cap,
    session_state,
)
from scanner import apply_risk_rules, build_exit_quotes
from signals import evaluate_exit_signal, get_market_regime

UTC = timezone.utc
REPO = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
def _hours_get(holidays=(), early=None, fail=False):
    """Fake Robinhood XNYS hours: weekdays 14:30Z-21:00Z, `holidays` closed, `early` {date: 'HH:MMZ'}."""
    early = early or {}

    def get(url):
        if fail:
            raise OSError("down")
        day = url.rstrip("/").split("/")[-1]
        d = date.fromisoformat(day)
        if d.weekday() >= 5 or day in holidays:
            return {"is_open": False, "opens_at": None, "closes_at": None}
        close = early.get(day, "21:00")
        return {"is_open": True, "opens_at": f"{day}T14:30:00Z", "closes_at": f"{day}T{close}:00Z"}
    return get


def _risk_get(earnings=None, cnbc=None, hours=None, rh_fail=(), cnbc_fail=False):
    """Route fake GETs by URL: Robinhood earnings / hours and CNBC quotes."""
    earnings = earnings or {}
    hours = hours or _hours_get()

    def get(url):
        if "marketdata/earnings" in url:
            sym = url.split("symbol=")[-1]
            if sym in rh_fail:
                raise OSError("robinhood down")
            return {"results": earnings.get(sym, [])}
        if "markets/XNYS/hours" in url:
            return hours(url)
        if "quote.cnbc.com" in url:
            if cnbc_fail:
                raise OSError("cnbc down")
            syms = url.split("symbols=")[1].split("&")[0].split("|")
            return {"FormattedQuoteResult": {"FormattedQuote": [
                {"symbol": s, "EventData": (cnbc or {}).get(s, {})} for s in syms]}}
        raise AssertionError(f"unexpected url {url}")
    return get


def _rh_event(d, timing="pm", verified=True, time=None):
    return {"report": {"date": d, "time": time, "timing": timing, "verified": verified}}


class FakeHistory:
    def __init__(self, candles=None, max_hi=None, rates=None):
        self.candles = candles or {}
        self.max_hi = max_hi
        self.rates = rates
        self.calls = []

    def recent_candles(self, coin, minutes=60):
        return self.candles.get(coin, [])

    def max_high(self, coin, start_ms, end_ms=None):
        self.calls.append(("max_high", coin, start_ms, end_ms))
        return self.max_hi

    def funding_rates(self, coin, start_ms, end_ms=None):
        self.calls.append(("funding", coin, start_ms, end_ms))
        return self.rates


def _candles(now, closes_by_min_ago):
    """1m candles: {minutes_ago: (low, high)}."""
    out = []
    for m, (lo, hi) in closes_by_min_ago.items():
        t = int(now.timestamp() * 1000) - m * 60_000
        out.append({"t": t, "o": lo, "c": hi, "h": str(hi), "l": str(lo)})
    return out


NOW = datetime(2027, 1, 5, 15, 0, tzinfo=UTC)  # Tue 10:00 ET, regular session


def _signal(**kw):
    s = {
        "ticker": "NVDA", "symbol": "NVDAx", "chain": "solana", "issuer": "xStocks",
        "address": "nvdaxaddr", "decimals": 8, "hlCoin": "xyz:NVDA", "sizeUsd": 1000.0,
        "rawQty": 7.0, "qty": 7.0, "multiplier": 1.0, "buyPx": 1000.0 / 7.0, "buyPxRaw": 1000.0 / 7.0,
        "buySource": "jupiter_lite", "quoteSource": "jupiter_lite", "executable": True,
        "gasUsd": 0.01, "hlShortVwap": 144.0, "hlFeeUsd": 0.09, "grossSpreadPct": 0.8,
        "netEntryPct": 0.7, "netEntryUsd": 7.0, "fundingAprPct": 5.5, "totalEdgePct": 0.6,
        "regime": "us_market_open", "flags": [], "skipReason": None,
        "maxLeverage": 10.0, "maintMarginRate": 0.05,
    }
    s.update(kw)
    return s


def _book(bid, ask, sz=1000):
    return {"coin": "xyz:NVDA", "bids": [{"px": str(bid), "sz": str(sz)}], "asks": [{"px": str(ask), "sz": str(sz)}]}


def _eq(sell_usd, cover, mult=1.0, raw_qty=7.0, gas=0.01):
    return {"spotSellUsd": sell_usd, "spotSellPx": sell_usd / (raw_qty * mult), "spotGasUsd": gas,
            "hlCoverPx": cover, "multiplier": mult, "rawQty": raw_qty}


def _hl(mark, oracle=None, apr=5.5, **kw):
    d = {"markPx": mark, "oraclePx": oracle or mark, "fundingAprPct": apr,
         "fundingHr": apr / 100 / 8760, "hlTakerBps": 9.0}
    d.update(kw)
    return {"xyz:NVDA": d}


class _TraderCase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.pt = PaperTrader(db_path=Path(self.td.name) / "t.db", initial_reserve_usd=0.0)

    def tearDown(self):
        self.pt.close()
        self.td.cleanup()

    def open(self, lev=1.0, t0=NOW - timedelta(hours=2), **kw):
        res = self.pt.try_open_signal(_signal(**kw), ExecutionLimits(requested_leverage=lev), now=t0)
        self.assertTrue(res["opened"], res)
        return res


# --------------------------------------------------------------------------- #
# A1: share multipliers
# --------------------------------------------------------------------------- #
class TestMultipliers(unittest.TestCase):
    def _mint(self, cur, new, ts):
        return {"data": {"parsed": {"info": {"decimals": 8, "extensions": [
            {"extension": "scaledUiAmountConfig",
             "state": {"multiplier": str(cur), "newMultiplier": str(new), "newMultiplierEffectiveTimestamp": ts}}]}}}}

    def test_solana_new_multiplier_applies_after_effective_ts(self):
        a = M.parse_scaled_ui_config(self._mint(1.0017, 1.0028, 1000), now_s=2000)
        self.assertAlmostEqual(a["multiplier"], 1.0028)
        self.assertIsNone(a["pending"])
        b = M.parse_scaled_ui_config(self._mint(1.0017, 1.0028, 3000), now_s=2000)
        self.assertAlmostEqual(b["multiplier"], 1.0017)
        self.assertEqual(b["pending"]["effectiveTs"], 3000)

    def test_read_multipliers_all_issuers_fallback_and_unknown(self):
        toks = [
            {"issuer": "xStocks", "chain": "solana", "symbol": "AAAx", "address": "SolMint1"},
            {"issuer": "bStocks", "chain": "bsc", "symbol": "AAAB", "address": "0x" + "b" * 40},
            {"issuer": "Coinbase", "chain": "base", "symbol": "AAAc", "address": "0x" + "c" * 40},
            {"issuer": "Ondo", "chain": "ethereum", "symbol": "AAAon", "address": "0x" + "d" * 40},
            {"issuer": "Ondo", "chain": "ethereum", "symbol": "BBBon", "address": "0x" + "e" * 40, "multiplier": 1.004},
            {"issuer": "Ondo", "chain": "ethereum", "symbol": "CCCon", "address": "0x" + "f" * 40},
        ]

        def w(x):
            return format(int(round(x * 1e18)), "064x")

        def rpc(url, payload):
            if "solana" in url:
                return {"result": {"value": [self._mint(1.007261, 1.007261, 0)]}}
            out = []
            for call in payload:
                to, data = call["params"][0]["to"], call["params"][0]["data"]
                if data == "0x" + M.SEL_UI_MULTIPLIER:
                    res = "0x" + w(1.0019 if to.endswith("b" * 40) else 1.00125)
                elif data == "0x" + M.SEL_PENDING_MULTIPLIER:
                    res = "0x" + w(1.0030) + format(4000, "064x")  # pending change at t=4000
                elif data.startswith("0x" + M.SEL_GET_SVALUE):
                    res = "0x" + w(1.0118) + "0" * 64 if data.endswith("d" * 40) else None
                else:
                    res = None
                out.append({"id": call["id"], "result": res} if res else {"id": call["id"], "error": {"code": 3}})
            return out

        m = M.read_multipliers(toks, now_s=2000, rpc=rpc)
        self.assertAlmostEqual(m["solmint1"]["multiplier"], 1.007261)
        self.assertEqual(m["solmint1"]["source"], M.SRC_SOLANA)
        self.assertAlmostEqual(m["0x" + "b" * 40]["multiplier"], 1.0019)
        self.assertEqual(m["0x" + "b" * 40]["pending"]["effectiveTs"], 4000)
        self.assertAlmostEqual(m["0x" + "c" * 40]["multiplier"], 1.00125)
        self.assertAlmostEqual(m["0x" + "d" * 40]["multiplier"], 1.0118)
        self.assertEqual(m["0x" + "d" * 40]["source"], M.SRC_ONDO)
        self.assertEqual(m["0x" + "e" * 40]["source"], M.SRC_FALLBACK)
        self.assertIn("MULTIPLIER_FALLBACK", m["0x" + "e" * 40]["flags"])
        self.assertIsNone(m["0x" + "f" * 40]["multiplier"])
        self.assertIn("MULTIPLIER_UNKNOWN", m["0x" + "f" * 40]["flags"])

    def test_rpc_outage_falls_back_then_unknown(self):
        def rpc(url, payload):
            raise OSError("all rpcs down")
        toks = [{"issuer": "xStocks", "chain": "solana", "symbol": "Ax", "address": "S1", "multiplier": 1.01},
                {"issuer": "xStocks", "chain": "solana", "symbol": "Bx", "address": "S2"}]
        m = M.read_multipliers(toks, now_s=0, rpc=rpc)
        self.assertEqual(m["s1"]["source"], M.SRC_FALLBACK)
        self.assertIsNone(m["s2"]["multiplier"])

    def _route(self, mult_info):
        def quote_fn(chain, addr, dec, side, size_usd=None):
            # 1000 USDC buys 7 raw tokens -> raw price 142.857
            return {"quoteSource": "jupiter_lite", "qty": 7.0, "effectivePx": 1000 / 7, "gasUsd": 0.01,
                    "route": "x", "fallbackUsed": False}, [{"source": "jupiter_lite", "ok": True, "error": None}]

        class Cache:
            def get(self, coin):
                return {"coin": coin, "bids": [{"px": "142.0", "sz": "100"}], "asks": [{"px": "142.1", "sz": "100"}]}

        tok = {"issuer": "xStocks", "chain": "solana", "symbol": "NVDAx", "address": "A", "decimals": 8}
        return quote_spot_vs_hl_route("NVDA", tok, "xyz:NVDA", 1000.0, 0.9, 5.0, {}, "growth",
                                      hl_book_cache=Cache(), buy_quote_fn=quote_fn, multiplier_info=mult_info)

    def test_route_priced_per_share_and_hedge_sized_in_shares(self):
        r = self._route({"multiplier": 1.01, "flags": []})
        self.assertAlmostEqual(r["buyPxRaw"], 1000 / 7, places=4)
        self.assertAlmostEqual(r["buyPx"], 1000 / 7 / 1.01, places=3)
        self.assertAlmostEqual(r["rawQty"], 7.0)
        self.assertAlmostEqual(r["qty"], 7.07)  # hedge = raw x multiplier
        # raw gap is -0.6% but per share the perp is +0.4% rich
        self.assertGreater(r["grossSpreadPct"], 0.35)
        self.assertIsNone(r["skipReason"])

    def test_unknown_multiplier_blocks_route(self):
        r = self._route({"multiplier": None, "flags": ["MULTIPLIER_UNKNOWN"]})
        self.assertEqual(r["skipReason"], "MULTIPLIER_UNKNOWN")
        self.assertFalse(r["verified"])

    def test_ledger_detects_multiplier_change(self):
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=Path(td) / "m.db")
            self.assertEqual(pt.record_token_multipliers({"a": {"multiplier": 1.001, "chain": "solana"}}), {})
            self.assertEqual(pt.record_token_multipliers({"a": {"multiplier": 1.001, "chain": "solana"}}), {})
            self.assertEqual(pt.record_token_multipliers({"a": {"multiplier": 1.003, "chain": "solana"}}), {"a": 1.001})
            pt.close()

    def test_position_stores_raw_qty_and_share_hedge(self):
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=Path(td) / "p.db")
            pt.try_open_signal(_signal(rawQty=7.0, qty=7.07, multiplier=1.01), ExecutionLimits(), now=NOW)
            p = pt.list_open_positions()[0]
            self.assertAlmostEqual(p["raw_qty"], 7.0)
            self.assertAlmostEqual(p["qty"], 7.07)
            self.assertAlmostEqual(p["multiplier"], 1.01)
            pt.close()


# --------------------------------------------------------------------------- #
# A2: executable mark-to-market and exits
# --------------------------------------------------------------------------- #
class TestExecutableExits(_TraderCase):
    def test_walk_book_by_qty(self):
        asks = [{"px": "100", "sz": "2"}, {"px": "101", "sz": "10"}]
        f = walk_l2_book_qty(asks, 5)
        self.assertAlmostEqual(f["vwap"], (200 + 303) / 5)
        self.assertEqual(f["unfilledQty"], 0.0)

    def test_quote_position_exit_sells_raw_qty_on_bought_source(self):
        seen = {}

        def sell(chain, addr, dec, qty, prefer_source=None):
            seen.update(qty=qty, prefer=prefer_source)
            return {"sizeUsd": 990.0, "effectivePx": 990.0 / qty, "gasUsd": 0.02, "quoteSource": prefer_source}

        pos = {"chain": "solana", "address": "A", "decimals": 8, "qty": 7.07, "raw_qty": 7.0,
               "multiplier": 1.01, "quote_source": "raydium"}
        q = quote_position_exit(pos, _book(141.0, 141.2), 1.01, sell_quote_fn=sell)
        self.assertEqual(seen, {"qty": 7.0, "prefer": "raydium"})
        self.assertAlmostEqual(q["spotSellPx"], 990.0 / 7.0 / 1.01, places=4)
        self.assertAlmostEqual(q["hlCoverPx"], 141.2)  # asks, not the mark
        self.assertIsNone(quote_position_exit(pos, None, 1.01, sell_quote_fn=sell))

    def test_build_exit_quotes_marks_missing_leg_none(self):
        class Cache:
            def get(self, coin):
                return None
        out = build_exit_quotes([{"id": 1, "address": "A", "hl_coin": "xyz:NVDA", "chain": "solana",
                                  "qty": 7.0, "raw_qty": 7.0, "multiplier": 1.0}], Cache(),
                                sell_quote_fn=lambda *a, **k: {"sizeUsd": 1, "effectivePx": 1})
        self.assertEqual(out, {1: None})

    def test_take_profit_uses_executable_not_mid(self):
        self.open()
        pid = self.pt.list_open_positions()[0]["id"]
        # Mid/mark would show ~+0.9% (spot up, perp down) but the executable sell
        # has 1% impact and the ask is above the mark -> no TAKE_PROFIT
        acts = self.pt.update_open_positions({}, _hl(143.0), now=NOW, exec_quotes={pid: _eq(1000.5, 143.4)})
        self.assertEqual(acts, [])
        p = self.pt.list_open_positions()[0]
        self.assertEqual(p["price_source"], "executable")
        self.assertLess(p["unrealized_pnl_usd"], 6.0)

    def test_converged_needs_noise_buffer(self):
        # basis converged on executable prices but round trip below 0.10% -> hold
        ex, _ = evaluate_exit_signal(100, 101, 100.0, 100.02, 5.0, 2.0, est_roundtrip_pnl_pct=0.05)
        self.assertFalse(ex)
        ex, reason = evaluate_exit_signal(100, 101, 100.0, 100.02, 5.0, 2.0, est_roundtrip_pnl_pct=0.20)
        self.assertTrue(ex)
        self.assertIn("CONVERGED", reason)

    def test_converged_exit_on_executable_quotes(self):
        self.open(hlShortVwap=143.5)  # 0.45% entry basis -> converging pays ~0.3%, below TAKE_PROFIT
        pid = self.pt.list_open_positions()[0]["id"]
        # spot sells for $1004 (143.43/share), cover at 143.45 -> basis ~0.01%, net > 0.10%
        acts = self.pt.update_open_positions({}, _hl(143.44), now=NOW, exec_quotes={pid: _eq(1004.0, 143.45)})
        self.assertEqual(acts[0]["action"], "CLOSED")
        self.assertIn("CONVERGED", acts[0]["reason"])


# --------------------------------------------------------------------------- #
# A3: AUTO_TRIM
# --------------------------------------------------------------------------- #
class TestAutoTrim(_TraderCase):
    def test_trim_keeps_collateral_books_slice_and_cools_down(self):
        self.open(lev=2.0, ticker="NVDA")  # 2x -> margin $500, liq ~ +42.9% at 5% MM
        p = self.pt.list_open_positions()[0]
        pid, liq0 = p["id"], p["liq_price_est"]
        mark = liq0 / 1.10  # 10% from liq -> CRITICAL, reserve 0 -> AUTO_TRIM
        acts = self.pt.update_open_positions({}, _hl(mark), now=NOW,
                                             exec_quotes={pid: _eq(7.0 * mark * 0.999, mark * 1.0005)})
        self.assertEqual(acts[0]["action"], "AUTO_TRIM")
        p1 = self.pt.list_open_positions()[0]
        self.assertAlmostEqual(p1["margin_usd"], 500.0)            # collateral kept
        self.assertAlmostEqual(p1["qty"], 3.5, places=4)            # notional halved
        self.assertGreater(p1["liq_price_est"], liq0 * 1.2)         # liq moved away
        # slice booked: half of (spot + perp) minus exit costs and half the entry costs
        exp = 0.5 * ((7.0 * mark * 0.999 - 1000.0) + (144.0 - mark * 1.0005) * 7.0) \
            - (3.5 * mark * 1.0005 * 0.0009 + 0.01) - 0.5 * (0.01 + 0.09)
        self.assertAlmostEqual(p1["realized_partial_usd"], exp, places=2)
        self.assertIsNotNone(p1["last_trim_at"])
        # still critical-ish next run inside cooldown -> no second trim
        mark2 = p1["liq_price_est"] / 1.10
        acts2 = self.pt.update_open_positions({}, _hl(mark2), now=NOW + timedelta(minutes=15),
                                              exec_quotes={pid: _eq(3.5 * mark2 * 0.999, mark2)})
        self.assertNotIn("AUTO_TRIM", [a["action"] for a in acts2])
        self.assertAlmostEqual(self.pt.list_open_positions()[0]["qty"], 3.5, places=4)

    def test_old_trim_math_did_not_move_liq(self):
        # documents the bug: scaling notional AND collateral leaves liq unchanged
        a = calc_short_liq_price(100.0, 1000.0, 500.0)
        b = calc_short_liq_price(100.0, 500.0, 250.0)
        self.assertAlmostEqual(a, b, places=3)
        c = calc_short_liq_price(100.0, 500.0, 500.0)
        self.assertGreater(c, a)


# --------------------------------------------------------------------------- #
# A4: maintenance margin per asset
# --------------------------------------------------------------------------- #
class TestMaintenanceMargin(unittest.TestCase):
    def test_rate_from_max_leverage(self):
        self.assertEqual(maint_margin_rate_for(10), (0.05, "meta"))
        self.assertEqual(maint_margin_rate_for(20), (0.025, "meta"))
        self.assertEqual(maint_margin_rate_for(None), (0.05, "fallback"))

    def test_nvda_3x_liq_distance_is_27pct(self):
        self.assertAlmostEqual(liq_distance_pct_at(3.0, 0.05), 26.98, places=1)
        mh = evaluate_short_margin(100.0, 100.0, 1000.0, 333.33, maint_margin_rate=0.05)
        self.assertAlmostEqual(mh.dist_to_liq_pct, 26.98, places=1)

    def test_fetch_max_leverage_from_meta(self):
        post = lambda p: {"universe": [{"name": "xyz:NVDA", "maxLeverage": 10}, {"name": "xyz:TSLA", "maxLeverage": 20}]}  # noqa: E731
        self.assertEqual(fetch_xyz_max_leverage(post), {"xyz:NVDA": 10.0, "xyz:TSLA": 20.0})
        self.assertEqual(fetch_xyz_max_leverage(lambda p: (_ for _ in ()).throw(OSError())), {})

    def test_position_uses_signal_mmr(self):
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=Path(td) / "p.db")
            r = pt.try_open_signal(_signal(maintMarginRate=0.025, maxLeverage=20.0), ExecutionLimits(requested_leverage=3.0), now=NOW)
            self.assertEqual(r["maintMarginRate"], 0.025)
            r2 = pt.try_open_signal(_signal(maintMarginRate=None, address="other", symbol="NVDAc"),
                                    ExecutionLimits(requested_leverage=3.0), now=NOW)
            self.assertEqual(r2["maintMarginRate"], 0.05)
            pt.close()


# --------------------------------------------------------------------------- #
# A5: stale data
# --------------------------------------------------------------------------- #
class TestStaleData(_TraderCase):
    def test_stale_freezes_then_resumes_with_history(self):
        self.open(t0=NOW - timedelta(hours=1))
        p = self.pt.list_open_positions()[0]
        pid, last = p["id"], p["last_updated_at"]
        acts = self.pt.update_open_positions({}, _hl(144.0), now=NOW, exec_quotes={pid: None})
        self.assertEqual(acts[0]["action"], "STALE")
        p1 = self.pt.list_open_positions()[0]
        self.assertEqual(p1["data_status"], "STALE")
        self.assertEqual(p1["last_updated_at"], last)          # not moved
        self.assertEqual(p1["funding_accrued_usd"], 0.0)       # no accrual
        # HL missing entirely is stale too (legacy mode)
        self.assertEqual(self.pt.update_open_positions({"nvdaxaddr": 143.0}, {}, now=NOW)[0]["action"], "STALE")
        # resume 5h later: funding = actual fundingHistory rows, candle high checked from last update
        hist = FakeHistory(max_hi=145.0, rates=[0.0001, 0.0002, -0.00005])
        self.pt.update_open_positions({}, _hl(144.0), now=NOW + timedelta(hours=4),
                                      exec_quotes={pid: _eq(1000.0, 144.05)}, market_history=hist)
        p2 = self.pt.list_open_positions()[0]
        self.assertEqual(p2["data_status"], "OK")
        self.assertAlmostEqual(p2["funding_accrued_usd"], 7.0 * 144.0 * 0.00025, places=3)
        kinds = {c[0] for c in hist.calls}
        self.assertEqual(kinds, {"max_high", "funding"})
        start_ms = int(datetime.fromisoformat(last).timestamp() * 1000)
        self.assertTrue(all(c[2] == start_ms for c in hist.calls))
        events = [r[0] for r in self.pt.conn.execute("SELECT event_type FROM events")]
        self.assertIn("STALE", events)
        self.assertIn("RESUME", events)

    def test_intra_gap_spike_liquidates(self):
        self.open(lev=2.0)
        p = self.pt.list_open_positions()[0]
        hist = FakeHistory(max_hi=p["liq_price_est"] + 1.0, rates=[])
        acts = self.pt.update_open_positions({}, _hl(144.0), now=NOW, exec_quotes={p["id"]: _eq(1000.0, 144.1)},
                                             market_history=hist)
        self.assertEqual(acts[0]["action"], "LIQUIDATED")
        row = self.pt.conn.execute("SELECT exit_reason FROM positions").fetchone()
        self.assertEqual(row[0], "SHORT_LIQUIDATED_INTRA_GAP")

    def test_market_history_helpers(self):
        def post(p):
            if p["type"] == "candleSnapshot":
                return [{"t": 1, "h": "10", "l": "9"}, {"t": 2, "h": "12", "l": "9.5"}]
            return [{"time": 5, "fundingRate": "0.0001"}, {"time": 9, "fundingRate": "0.0002"}]
        h = MarketHistory(post=post, now_ms=10)
        self.assertEqual(h.max_high("x", 0, 10), 12.0)
        self.assertEqual(h.funding_rates("x", 5, 10), [0.0002])  # (start, end]


# --------------------------------------------------------------------------- #
# A6 / B5: paper leverage + interim caps
# --------------------------------------------------------------------------- #
class TestLeverageCaps(unittest.TestCase):
    def test_interim_caps(self):
        ex = DualVenueExecutor(limits=ExecutionLimits(requested_leverage=3.0, leverage_caps=dict(INTERIM_LEVERAGE_CAPS)))
        for t, want in (("MSTR", 1.0), ("NVDA", 2.0), ("AAPL", 3.0)):
            ok, _, lev, _, _ = ex.precheck(_signal(ticker=t, address=t, maintMarginRate=0.025), [], 0.0)
            self.assertTrue(ok)
            self.assertEqual(lev, want, t)

    def test_workflow_passes_real_leverage(self):
        wf = (REPO / ".github/workflows/paper-trade.yml").read_text()
        self.assertIn("--leverage 3", wf)
        self.assertNotIn("LIVE_TRADING_ENABLED=1", wf)

    def test_regime_cap_and_discovery_gate(self):
        ex = DualVenueExecutor(limits=ExecutionLimits(requested_leverage=5.0))  # long-run caps: AAPL 5x
        # MSFT: 20x max, 2 discovery resets -> bound 15.8% + 5% buffer > 17.1% liq distance at 5x
        ok, reason, *_ = ex.precheck(_signal(ticker="MSFT", address="a", maintMarginRate=0.025,
                                             minLiqDistPct=min_liq_distance_pct("MSFT", 20)), [], 0.0)
        self.assertFalse(ok)
        self.assertIn("LIQ_DIST_BELOW_DISCOVERY_BOUND", reason)
        ok, _, lev, _, clamped = ex.precheck(_signal(ticker="AAPL", address="a", maintMarginRate=0.025,
                                                     regimeLeverageCap=1.5), [], 0.0)
        self.assertTrue(ok)
        self.assertEqual((lev, clamped), (1.5, True))


# --------------------------------------------------------------------------- #
# Mediums
# --------------------------------------------------------------------------- #
class TestMediums(_TraderCase):
    def test_no_reentry_on_open_route(self):
        self.open()
        res = self.pt.try_open_signal(_signal(), ExecutionLimits(), now=NOW)
        self.assertFalse(res["opened"])
        self.assertIn("ROUTE_ALREADY_OPEN", res["reason"])
        # a different token for the same ticker is a different route
        self.assertTrue(self.pt.try_open_signal(_signal(address="other", symbol="NVDAc"), ExecutionLimits(), now=NOW)["opened"])

    def test_pool_depth_cap(self):
        lim = ExecutionLimits(max_pool_share_pct=2.0)
        res = self.pt.try_open_signal(_signal(poolLiqUsd=30_000.0), lim, now=NOW)
        self.assertIn("POOL_DEPTH", res["reason"])
        self.assertTrue(self.pt.try_open_signal(_signal(poolLiqUsd=60_000.0), lim, now=NOW)["opened"])

    def test_top_up_returns_to_reserve_on_close(self):
        self.pt.set_reserve_usd(2000.0)
        self.open(lev=2.0)
        p = self.pt.list_open_positions()[0]
        mark = p["liq_price_est"] / 1.10
        q = _eq(7 * mark - 10.0, mark)  # executable round trip still negative -> stays open
        acts = self.pt.update_open_positions({}, _hl(mark), now=NOW, exec_quotes={p["id"]: q})
        self.assertEqual([a["action"] for a in acts], ["TOP_UP"])
        topped = acts[0]["usd"]
        self.assertAlmostEqual(self.pt.get_reserve_usd(), 2000.0 - topped, places=1)
        # funding flips hard -> close; buffer goes back to the reserve
        acts = self.pt.update_open_positions({}, _hl(mark, apr=-900.0, fundingApr24hMedianPct=-80.0),
                                             now=NOW + timedelta(hours=2), exec_quotes={p["id"]: q})
        self.assertEqual(acts[-1]["action"], "CLOSED")
        self.assertAlmostEqual(self.pt.get_reserve_usd(), 2000.0, places=1)

    def test_funding_reports_mean_and_uses_conservative(self):
        now_ms = 1_800_000_000_000
        base = 0.0000063
        # long tail of negative prints: trimmed mean < median -> projection = trimmed mean
        rates = [base] * 120 + [-0.00002] * 48
        rows = [{"time": now_ms - (len(rates) - 1 - i) * 3_600_000, "fundingRate": str(r)} for i, r in enumerate(rates)]
        proj = project_funding(rows, now_ms)
        self.assertEqual(proj["fundingProjectionBasis"], "trimmed_mean")
        self.assertAlmostEqual(proj["fundingAprMedianPct"], round(rate_to_apr_pct(base), 2))
        self.assertLess(proj["fundingAprPct"], proj["fundingAprMedianPct"])
        self.assertEqual(proj["fundingAprPct"], proj["fundingAprTrimmedMeanPct"])
        self.assertIsNotNone(proj["fundingAprMeanPct"])

    def test_schema_migration_from_v1_ledger(self):
        db = Path(self.td.name) / "v1.db"
        con = sqlite3.connect(db)
        from paper_trader import SCHEMA
        con.executescript(SCHEMA)
        con.execute("""INSERT INTO positions (ticker, symbol, chain, issuer, address, decimals, hl_coin, size_usd, qty,
            leverage, volatility_tier, margin_usd, entry_spot_px, entry_hl_px, entry_spread_pct, entry_gas_usd,
            entry_hl_fee_usd, liq_price_est, last_spot_px, last_hl_px, opened_at, last_updated_at)
            VALUES ('NVDA','NVDAx','solana','xStocks','a',8,'xyz:NVDA',1000,7,1,'standard',1000,142.8,144,0.7,0.01,0.09,
            270,142.8,144,'2027-01-05T12:00:00+00:00','2027-01-05T12:00:00+00:00')""")
        con.commit()
        con.close()
        pt = PaperTrader(db_path=db)
        p = pt.list_open_positions()[0]
        self.assertEqual(p["multiplier"], 1.0)
        self.assertEqual(p["raw_qty"], 7.0)
        self.assertEqual(p["maint_margin_rate"], 0.05)
        self.assertEqual(p["data_status"], "OK")
        self.assertEqual(pt.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "2")
        pt.close()
        PaperTrader(db_path=db).close()  # idempotent


# --------------------------------------------------------------------------- #
# B1: earnings
# --------------------------------------------------------------------------- #
class TestEarnings(unittest.TestCase):
    def ctx(self, now, **kw):
        return RiskContext(now, RiskConfig(vol_enabled=False), get=_risk_get(**kw), tickers=["NVDA"])

    def _block(self, ctx, ticker="NVDA"):
        return apply_one(ctx, ticker)[0]

    def test_confirmed_report_window(self):
        ev = {"NVDA": [_rh_event("2027-01-07", "pm", True, "2027-01-07T21:20:00Z")]}
        # 48h + 1 day slack before a confirmed report -> blocked; 4 days before -> clear
        self.assertIn("EARNINGS_BLACKOUT", self._block(self.ctx(NOW, earnings=ev)))
        early = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
        self.assertNotIn("EARNINGS_BLACKOUT", self._block(self.ctx(early, earnings=ev)))
        # 24h after (+1 day slack) still blocked, 3 days after clear
        self.assertIn("EARNINGS_BLACKOUT", self._block(self.ctx(datetime(2027, 1, 9, 12, tzinfo=UTC), earnings=ev)))
        self.assertNotIn("EARNINGS_BLACKOUT", self._block(self.ctx(datetime(2027, 1, 10, 12, tzinfo=UTC), earnings=ev)))

    def test_unconfirmed_uses_72h(self):
        ev = {"NVDA": [_rh_event("2027-01-09", "am", False)]}
        # Tue 15:00Z vs Sat ~12:00Z report, -1 day slack, -72h -> window opens Tue ~12:00Z
        self.assertIn("EARNINGS_BLACKOUT", self._block(self.ctx(NOW, earnings=ev)))
        ev2 = {"NVDA": [_rh_event("2027-01-09", "am", True, "2027-01-09T12:00:00Z")]}
        self.assertNotIn("EARNINGS_BLACKOUT", self._block(self.ctx(NOW, earnings=ev2)))

    def test_cnbc_fallback_and_fail_safe(self):
        cn = {"NVDA": {"next_earnings_date": "01/06/2027(est)", "announce_time": "A"}}
        c = self.ctx(NOW, cnbc=cn, rh_fail=("NVDA",))
        self.assertIn("EARNINGS_BLACKOUT", self._block(c))
        self.assertEqual(c.earnings_window("NVDA")["sources"], ["cnbc"])
        dead = self.ctx(NOW, rh_fail=("NVDA",), cnbc_fail=True)
        self.assertIn("EARNINGS_UNKNOWN", self._block(dead))
        allow = RiskContext(NOW, RiskConfig(vol_enabled=False, earnings_unknown_blocks=False),
                            get=_risk_get(rh_fail=("NVDA",), cnbc_fail=True), tickers=["NVDA"])
        self.assertNotIn("EARNINGS_UNKNOWN", apply_one(allow, "NVDA")[0])

    def test_etfs_skip_earnings(self):
        c = RiskContext(NOW, RiskConfig(vol_enabled=False), get=_risk_get(rh_fail=("SPY",), cnbc_fail=True), tickers=["SPY"])
        self.assertNotIn("EARNINGS_UNKNOWN", apply_one(c, "SPY")[0])

    def test_derisk_cap_and_paper_action(self):
        ev = {"NVDA": [_rh_event("2027-01-05", "pm", True, "2027-01-05T19:00:00Z")]}  # report in 4h
        c = self.ctx(NOW, earnings=ev)
        self.assertEqual(c.position_leverage_cap("NVDA", "standard", 10), (1.0, "EARNINGS_DERISK"))
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=Path(td) / "e.db", initial_reserve_usd=0.0)
            pt.try_open_signal(_signal(), ExecutionLimits(requested_leverage=2.0), now=NOW - timedelta(hours=3))
            pid = pt.list_open_positions()[0]["id"]
            acts = pt.update_open_positions({}, _hl(144.0), now=NOW, exec_quotes={pid: _eq(1000.0, 144.05)},
                                            risk_caps=lambda pos: c.position_leverage_cap(pos["ticker"], "standard", 10))
            self.assertEqual(acts[-1]["action"], "CLOSED")
            self.assertIn("EARNINGS_DERISK", acts[-1]["reason"])
            # with reserve: cut to 1x with a top-up instead of closing
            pt.set_reserve_usd(1000.0)
            pt.try_open_signal(_signal(address="b", symbol="NVDAc"), ExecutionLimits(requested_leverage=2.0),
                               now=NOW - timedelta(hours=3))
            pid2 = pt.list_open_positions()[0]["id"]
            acts = pt.update_open_positions({}, _hl(144.0), now=NOW, exec_quotes={pid2: _eq(1000.0, 144.05)},
                                            risk_caps=lambda pos: c.position_leverage_cap(pos["ticker"], "standard", 10))
            self.assertEqual(acts[0]["action"], "DELEVER_TOPUP")
            p = pt.list_open_positions()[0]
            self.assertLessEqual(p["size_usd"] / (p["margin_usd"] + p["buffer_usd"]), 1.0 + 1e-6)
            pt.close()


def apply_one(ctx, ticker="NVDA", route_kw=None, hl=None, mult=None, changed=None, store=None):
    r = {"ticker": ticker, "chain": "solana", "address": "addr" + ticker, "hlCoin": f"xyz:{ticker}",
         "executable": True, "netEntryPct": 0.5, "grossSpreadPct": 0.6, "maxLeverage": 10.0,
         "skipReason": None, "flags": []}
    r.update(route_kw or {})
    stats = apply_risk_rules([r], ctx, store=store, multipliers=mult, changed_multipliers=changed,
                             hl_by_coin=hl or {}, min_net_pct=0.15)
    return r.get("riskBlocks") or [], r, stats




# --------------------------------------------------------------------------- #
# B2: weekend / holiday regime
# --------------------------------------------------------------------------- #
class TestSessions(unittest.TestCase):
    def state(self, et_str, **kw):
        et = datetime.fromisoformat(et_str).replace(tzinfo=__import__("zoneinfo").ZoneInfo("America/New_York"))
        return session_state(et.astimezone(UTC), MarketCalendar(_hours_get(**kw)))

    def test_regular_day(self):
        s = self.state("2027-01-05 10:00")
        self.assertEqual(s["session"], "regular")
        self.assertFalse(s["leverageRestricted"])
        self.assertFalse(s["internalPricing"])

    def test_friday_windows(self):
        s = self.state("2027-01-08 15:30")
        self.assertEqual(s["restrictReason"], "WEEKEND")
        self.assertFalse(s["internalPricing"])
        s = self.state("2027-01-08 20:30")
        self.assertEqual(s["internalReason"], "WEEKEND_INTERNAL")
        self.assertTrue(self.state("2027-01-10 19:00")["internalPricing"])        # Sun before 20:05
        self.assertFalse(self.state("2027-01-10 20:10")["internalPricing"])       # Sun after 20:05

    def test_holiday_early_close_and_eve(self):
        s = self.state("2026-12-25 10:00", holidays=("2026-12-25",))
        self.assertTrue(s["isHoliday"])
        self.assertEqual(s["internalReason"], "HOLIDAY_INTERNAL")
        self.assertEqual(s["restrictReason"], "HOLIDAY")
        s = self.state("2026-12-24 12:00", holidays=("2026-12-25",), early={"2026-12-24": "18:00"})
        self.assertEqual(s["restrictReason"], "EARLY_CLOSE_DAY")
        self.assertFalse(s["internalPricing"])
        s = self.state("2026-12-24 14:00", holidays=("2026-12-25",), early={"2026-12-24": "18:00"})
        self.assertEqual(s["internalReason"], "AFTER_EARLY_CLOSE")
        s = self.state("2026-12-31 15:30", holidays=("2027-01-01",))
        self.assertEqual(s["restrictReason"], "HOLIDAY_EVE")
        self.assertFalse(s["internalPricing"])
        self.assertEqual(self.state("2026-12-31 20:30", holidays=("2027-01-01",))["internalReason"],
                         "HOLIDAY_EVE_OVERNIGHT_CLOSED")
        self.assertEqual(self.state("2027-01-05 20:02")["internalReason"], "DAILY_MAINTENANCE")

    def test_calendar_failure_blocks_entries(self):
        s = self.state("2027-01-05 10:00", fail=True)
        self.assertFalse(s["calendarOk"])
        ctx = RiskContext(NOW, RiskConfig(vol_enabled=False, earnings_enabled=False),
                          get=_risk_get(hours=_hours_get(fail=True)), tickers=["NVDA"])
        self.assertIn("CALENDAR_UNKNOWN", apply_one(ctx)[0])

    def test_caps_and_bounds(self):
        restricted = {"leverageRestricted": True}
        self.assertEqual(regime_leverage_cap(restricted, "bluechip", 20), 1.5)
        self.assertEqual(regime_leverage_cap(restricted, "bluechip", 10), 1.0)
        self.assertEqual(regime_leverage_cap(restricted, "standard", 20), 1.0)
        self.assertIsNone(regime_leverage_cap({"leverageRestricted": False}, "standard", 10))
        self.assertAlmostEqual(discovery_bound_pct(10, 1), 21.0, places=1)
        self.assertAlmostEqual(discovery_bound_pct(20, 2), 15.76, places=1)
        self.assertAlmostEqual(min_liq_distance_pct("NVDA", 10), 26.0, places=1)

    def test_internal_pricing_blocks_and_regime_reports_holiday(self):
        fri_night = datetime(2027, 1, 9, 2, 0, tzinfo=UTC)  # Fri 21:00 ET
        ctx = RiskContext(fri_night, RiskConfig(vol_enabled=False, earnings_enabled=False), get=_risk_get(), tickers=["NVDA"])
        blocks, r, _ = apply_one(ctx)
        self.assertIn("INTERNAL_PRICING", blocks)
        self.assertEqual(r["regimeLeverageCap"], 1.0)
        xmas = datetime(2026, 12, 25, 15, 0, tzinfo=UTC)
        ses = session_state(xmas, MarketCalendar(_hours_get(holidays=("2026-12-25",))))
        self.assertEqual(get_market_regime(xmas, ses)["regime"], "holiday")
        self.assertEqual(get_market_regime(xmas)["regime"], "us_market_open")  # old model, for contrast

    def test_weekend_window_delevers_open_position(self):
        sat = datetime(2027, 1, 9, 15, 0, tzinfo=UTC)
        ctx = RiskContext(sat, RiskConfig(earnings_enabled=False), get=_risk_get(), tickers=["NVDA"])
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=Path(td) / "w.db", initial_reserve_usd=100.0)
            pt.try_open_signal(_signal(), ExecutionLimits(requested_leverage=2.0), now=sat - timedelta(hours=30))
            pid = pt.list_open_positions()[0]["id"]
            acts = pt.update_open_positions({}, _hl(144.0), now=sat, exec_quotes={pid: _eq(1000.0, 144.05)},
                                            risk_caps=lambda pos: ctx.position_leverage_cap("NVDA", "standard", 10))
            self.assertEqual(acts[0]["action"], "DELEVER_TRIM")
            p = pt.list_open_positions()[0]
            self.assertAlmostEqual(p["size_usd"] / (p["margin_usd"] + p["buffer_usd"]), 1.0, places=4)
            self.assertEqual(pt.get_reserve_usd(), 0.0)
            pt.close()


# --------------------------------------------------------------------------- #
# B3: volatility / news filter + confirmation
# --------------------------------------------------------------------------- #
class TestVolatilityFilter(unittest.TestCase):
    def ctx(self, candles=None, cnbc=None):
        return RiskContext(NOW, RiskConfig(earnings_enabled=False), get=_risk_get(cnbc=cnbc),
                           market_history=FakeHistory(candles={"xyz:NVDA": candles or [], "xyz:AAPL": candles or []}),
                           tickers=["NVDA"])

    def test_one_hour_and_15m_ranges(self):
        quiet = _candles(NOW, {50: (100.0, 100.5), 5: (100.2, 100.6)})
        self.assertEqual([b for b in apply_one(self.ctx(quiet))[0] if b.startswith("VOL")], [])
        hour = _candles(NOW, {50: (100.0, 100.2), 30: (103.5, 103.6)})   # 3.6% in the hour, standard tier 3%
        self.assertIn("VOL_1H", apply_one(self.ctx(hour))[0])
        fast = _candles(NOW, {10: (100.0, 100.2), 2: (101.0, 101.3)})     # 1.3% in 15 min
        self.assertIn("VOL_15M", apply_one(self.ctx(fast))[0])
        self.assertIn("VOL_DATA_UNAVAILABLE", apply_one(self.ctx([]))[0])

    def test_tier_thresholds(self):
        c = _candles(NOW, {50: (100.0, 100.1), 30: (102.0, 102.1)})       # 2.1%
        self.assertIn("VOL_1H", apply_one(self.ctx(c), "AAPL")[0])        # bluechip 1.25%
        self.assertNotIn("VOL_1H", apply_one(self.ctx(c), "NVDA")[0])     # standard 3%

    def test_mark_oracle_gap_and_halt(self):
        q = _candles(NOW, {30: (100.0, 100.1)})
        hl = {"xyz:NVDA": {"markPx": 100.8, "oraclePx": 100.0}}
        self.assertIn("MARK_ORACLE_GAP", apply_one(self.ctx(q), hl=hl)[0])
        self.assertIn("HALTED", apply_one(self.ctx(q, cnbc={"NVDA": {"is_halted": "Y"}}))[0])

    def test_spread_jump_and_two_run_confirmation(self):
        q = _candles(NOW, {30: (100.0, 100.1)})
        with tempfile.TemporaryDirectory() as td:
            pt = PaperTrader(db_path=Path(td) / "c.db")
            blocks, r, stats = apply_one(self.ctx(q), store=pt)
            self.assertEqual(blocks, ["AWAIT_CONFIRMATION"])
            self.assertEqual(stats["awaitingConfirmation"], 1)
            ctx2 = self.ctx(q)
            ctx2.now = NOW + timedelta(minutes=15)
            blocks, r, _ = apply_one(ctx2, store=pt)
            self.assertEqual(blocks, [])
            self.assertEqual(r["signalRuns"], 2)
            # spread jumps 0.6 -> 1.0 pts: blocked, and the confirmation count resets
            ctx3 = self.ctx(q)
            ctx3.now = NOW + timedelta(minutes=30)
            blocks, r, _ = apply_one(ctx3, route_kw={"grossSpreadPct": 1.0}, store=pt)
            self.assertIn("SPREAD_JUMP", blocks)
            self.assertEqual(r["signalRuns"], 0)
            # a state older than 45 min is not compared and does not confirm
            ctx4 = self.ctx(q)
            ctx4.now = NOW + timedelta(hours=3)
            blocks, r, _ = apply_one(ctx4, store=pt)
            self.assertEqual(blocks, ["AWAIT_CONFIRMATION"])
            pt.close()


# --------------------------------------------------------------------------- #
# B4: ex-dividend / multiplier change
# --------------------------------------------------------------------------- #
class TestExDividend(unittest.TestCase):
    def test_exdiv_dates(self):
        tue = datetime(2027, 1, 5, 15, 0, tzinfo=UTC)
        self.assertTrue(exdiv_blocks(date(2027, 1, 5), tue))     # on
        self.assertTrue(exdiv_blocks(date(2027, 1, 6), tue))     # day before
        self.assertFalse(exdiv_blocks(date(2027, 1, 7), tue))
        self.assertFalse(exdiv_blocks(date(2027, 1, 4), tue))    # already past
        fri = datetime(2027, 1, 8, 15, 0, tzinfo=UTC)
        self.assertTrue(exdiv_blocks(date(2027, 1, 11), fri))    # Monday ex-date, Friday before
        self.assertFalse(exdiv_blocks(None, tue))

    def test_rules_block_exdiv_and_multiplier_events(self):
        ctx = RiskContext(NOW, RiskConfig(earnings_enabled=False, vol_enabled=False),
                          get=_risk_get(cnbc={"NVDA": {"div_ex_date": "01/06/2027"}}), tickers=["NVDA"])
        self.assertIn("EX_DIVIDEND", apply_one(ctx)[0])
        ctx2 = RiskContext(NOW, RiskConfig(earnings_enabled=False, vol_enabled=False), get=_risk_get(), tickers=["NVDA"])
        pending = {"addrnvda": {"multiplier": 1.0, "pending": {"multiplier": 1.01, "effectiveTs": NOW.timestamp() + 3600}}}
        self.assertIn("MULTIPLIER_CHANGE_PENDING", apply_one(ctx2, mult=pending)[0])
        self.assertIn("MULTIPLIER_CHANGED", apply_one(ctx2, changed={"addrNVDA": 1.0})[0])
        far = {"addrnvda": {"multiplier": 1.0, "pending": {"multiplier": 1.01, "effectiveTs": NOW.timestamp() + 5 * 86400}}}
        self.assertFalse([b for b in apply_one(ctx2, mult=far)[0] if b.startswith("MULTIPLIER")])


class TestRuleStats(unittest.TestCase):
    def test_counts_every_rule_and_first_block(self):
        ctx = RiskContext(datetime(2027, 1, 9, 2, 0, tzinfo=UTC), RiskConfig(vol_enabled=False),
                          get=_risk_get(rh_fail=("NVDA",), cnbc_fail=True), tickers=["NVDA"])
        blocks, r, stats = apply_one(ctx)
        self.assertEqual(set(stats["ruleBlocks"]), {"EARNINGS_UNKNOWN", "INTERNAL_PRICING"})
        self.assertEqual(stats["firstBlock"], {r["skipReason"]: 1})
        self.assertIn("RISK_BLOCKED", r["flags"])

    def test_earnings_calendar_caches_per_run(self):
        calls = []

        def get(url):
            calls.append(url)
            return {"results": []}
        cal = EarningsCalendar(get, cnbc={})
        cal.window("NVDA", NOW)
        cal.window("NVDA", NOW)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
