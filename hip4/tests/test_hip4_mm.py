"""Offline tests for the HIP-4 paper market-maker (fake data only, no network).

    python3 -m unittest discover -s hip4/tests -v
"""
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402

CFG = dict(mc.DEFAULT_CONFIG)
T0 = datetime(2026, 12, 28, 22, 0, tzinfo=timezone.utc).timestamp()   # 8h before the 06:00 UTC daily expiry


def recurring(oid=90905, und="SOL", K=59.1, exp="20261229-0600"):
    return {"outcome": oid, "name": "Recurring",
            "description": f"class:priceBinary|underlying:{und}|expiry:{exp}|targetPrice:{K}|period:1d",
            "sideSpecs": [{"name": "Yes"}, {"name": "No"}]}


def stock(oid=87795, perp="xyz:NVDA", K=145, t="20270108-2100", venue="skew", desc_extra=""):
    return {"outcome": oid, "name": "template:binaryPrice", "venue": venue, "deployerFeeScale": "1.0",
            "description": f"perp:{perp}|priceDescription:the Hyperliquid {perp} perp trade{desc_extra}|seconds:90|threshold:{K}|time:{t}"}


class FairValue(unittest.TestCase):
    def test_atm_near_half_and_monotone(self):
        T = 8 / 24 / 365
        self.assertAlmostEqual(mc.p_above(100, 100, 0.5, T), 0.5, delta=0.01)
        self.assertGreater(mc.p_above(101, 100, 0.5, T), mc.p_above(100, 100, 0.5, T))
        self.assertGreater(mc.p_above(100, 101, 0.5, T), mc.p_above(100, 101, 0.3, T))   # OTM gains with vol
        self.assertEqual(mc.p_above(100, 99, 0.5, 0), 1.0)
        self.assertEqual(mc.p_above(98, 99, 0.5, 0), 0.0)

    def test_implied_vol_roundtrip(self):
        T = 8 / 24 / 365
        p = mc.p_above(59.5, 59.1, 0.6, T)
        self.assertAlmostEqual(mc.implied_vol(p, 59.5, 59.1, T), 0.6, places=4)
        self.assertIsNone(mc.implied_vol(0.9995, 59.5, 59.1, T))

    def test_blend_and_stock_floor(self):
        self.assertAlmostEqual(mc.blend_sigma(0.6, 0.4, False, CFG), 0.5)
        self.assertAlmostEqual(mc.blend_sigma(0.2, 0.2, True, CFG), 0.26)   # stocks: >= 1.3x realized
        self.assertAlmostEqual(mc.blend_sigma(0.2, 0.5, True, CFG), 0.35)
        self.assertEqual(mc.blend_sigma(None, 0.4, False, CFG), 0.4)
        self.assertIsNone(mc.blend_sigma(None, None, False, CFG))

    def test_realized_vol_drops_flat_hours(self):
        closes = [100 * math.exp(0.01 * ((-1) ** i)) for i in range(60)]
        flat = []
        for c in closes:
            flat += [c, c]   # every other hour flat (closed session)
        a, b = mc.realized_vol_from_closes(closes), mc.realized_vol_from_closes(flat)
        self.assertIsNotNone(a)
        # per-hour vol is measured on traded hours only, then scaled by the share of hours that traded
        self.assertAlmostEqual(b, a * math.sqrt(59 / 119), delta=a * 0.03)

    def test_band_contains_fair(self):
        fv = mc.fair_value(59.5, 59.1, 0.58, 8 / 24 / 365, CFG)
        self.assertLessEqual(fv["lo"], fv["fair"]); self.assertGreaterEqual(fv["hi"], fv["fair"])
        self.assertAlmostEqual(fv["band"], fv["hi"] - fv["lo"])


class QuoteWidth(unittest.TestCase):
    def test_width_rules(self):
        self.assertAlmostEqual(mc.half_width(0.01, 0.0, CFG), 0.015)        # floor 1.5c
        self.assertAlmostEqual(mc.half_width(0.10, 0.0, CFG), 0.04)         # 0.4 x spread
        self.assertAlmostEqual(mc.half_width(0.02, 0.12, CFG), 0.06)        # half the band

    def test_never_cross_and_max_improve(self):
        bid, ask = mc.quote_prices(0.60, 0.015, 0.55, 0.65, CFG)
        self.assertLessEqual(bid, 0.551 + 1e-9)    # at most 0.1c better than the best bid
        self.assertGreaterEqual(ask, 0.649 - 1e-9)
        bid, ask = mc.quote_prices(0.70, 0.015, 0.55, 0.65, CFG)  # fair above the ask
        self.assertLess(bid, 0.65)                  # never crosses the ask
        self.assertGreater(ask, 0.55)
        bid, ask = mc.quote_prices(0.60, 0.05, 0.55, 0.65, CFG)  # wide: stays behind the book
        self.assertAlmostEqual(bid, 0.55); self.assertAlmostEqual(ask, 0.65)

    def test_sizes_are_whole_min_orders(self):
        self.assertEqual(mc.shares_for(0.596, CFG), 17)   # 17 x 0.596 = 10.13
        self.assertEqual(mc.shares_for(0.5, CFG), 20)
        self.assertGreaterEqual(mc.shares_for(0.307, CFG) * 0.307, 10)


class Fills(unittest.TestCase):
    def orders(self):
        return [dict(id=1, side="bid", px=0.60, remaining=17, placed_ms=1000),
                dict(id=2, side="ask", px=0.70, remaining=34, placed_ms=1000)]

    def test_touch_does_not_fill(self):
        tr = [dict(px="0.60", sz="100", time=2000, tid=1), dict(px="0.70", sz="100", time=2001, tid=2)]
        self.assertEqual(mc.match_fills(self.orders(), tr, CFG), [])

    def test_earlier_print_does_not_fill(self):
        tr = [dict(px="0.50", sz="100", time=900, tid=1), dict(px="0.50", sz="100", time=1000, tid=2)]
        self.assertEqual(mc.match_fills(self.orders(), tr, CFG), [])

    def test_through_fills_half_size_rounded_down(self):
        o = self.orders()
        f = mc.match_fills(o, [dict(px="0.59", sz="9", time=2000, tid=1)], CFG)
        self.assertEqual(len(f), 1); self.assertEqual(f[0]["qty"], 4); self.assertEqual(f[0]["px"], 0.60)
        self.assertEqual(o[0]["remaining"], 13)
        f = mc.match_fills(o, [dict(px="0.71", sz="1", time=2000, tid=2)], CFG)   # half of 1 rounds to 0
        self.assertEqual(f, [])

    def test_capped_at_remaining(self):
        o = self.orders()
        f = mc.match_fills(o, [dict(px="0.75", sz="1000", time=2000, tid=1)], CFG)
        self.assertEqual(f[0]["qty"], 34); self.assertEqual(o[1]["remaining"], 0)


class Expiry(unittest.TestCase):
    def test_daily_cutoff_60min(self):
        s = mc.market_spec(recurring())
        self.assertEqual(s["expiry"] - mc.quote_cutoff(s, CFG), 3600)

    def test_stock_cutoff_before_us_close(self):
        s = mc.market_spec(stock())            # 21:00 UTC expiry = 16:00 New York in January
        cut = mc.quote_cutoff(s, CFG)
        self.assertLessEqual(cut, s["expiry"] - 2 * 3600)
        s2 = mc.market_spec(stock(t="20270108-2300"))   # expiry after the close: guard caps it at 15:55 NY
        self.assertLess(mc.quote_cutoff(s2, CFG), mc.us_close_utc(s2["expiry"]))

    def test_skip_types(self):
        self.assertEqual(mc.market_skip_reason({"outcome": 1, "name": "template:priceTouch", "description": ""}), "type touch")
        self.assertIn("sports", mc.market_skip_reason({"outcome": 1, "name": "template:sportsContestWinner", "description": ""}))
        self.assertEqual(mc.market_skip_reason(stock(venue="fox")), "averaged-price settlement")
        self.assertEqual(mc.market_skip_reason(stock(desc_extra=" 1h VWAP")), "averaged-price settlement")
        self.assertIn("range", mc.market_skip_reason({"outcome": 1, "name": "template:scalarPrice", "description": ""}))

    def test_eligibility_filters(self):
        s = mc.market_spec(recurring())
        b = dict(bid=0.60, ask=0.68)
        self.assertIsNone(mc.eligibility(s, None, b, 1000, T0, CFG))
        self.assertIn("expiry", mc.eligibility(s, None, b, 1000, s["expiry"] - 5 * 3600, CFG))
        self.assertIn("volume", mc.eligibility(s, None, b, 100, T0, CFG))
        self.assertIn("mid", mc.eligibility(s, None, dict(bid=0.90, ask=0.95), 1000, T0, CFG))
        self.assertIsNone(mc.eligibility(s, None, b, 100, s["expiry"] - 3 * 3600, CFG, held=True))

    def test_priority_sol_eth_btc_then_stocks(self):
        specs = [mc.market_spec(recurring(1, "BTC", 48000)), mc.market_spec(stock()),
                 mc.market_spec(recurring(2, "ETH", 1556)), mc.market_spec(recurring(3, "SOL", 59))]
        order = sorted(specs, key=lambda s: mc.candidate_rank(s, 1000, CFG))
        self.assertEqual([s["underlying"] for s in order], ["SOL", "ETH", "BTC", "xyz:NVDA"])


class Inventory(unittest.TestCase):
    def test_flat_two_sided_min_orders(self):
        s = mc.market_spec(recurring())
        want, _ = mc.desired_orders(s, mc.empty_position(1), 0.64, 0.03, dict(bid=0.60, ask=0.68), 30, CFG)
        self.assertEqual([w["side"] for w in want], ["bid", "ask"])
        for w in want:
            px = w["px"] if w["side"] == "bid" else 1 - w["px"]
            self.assertGreaterEqual(w["qty"] * px, 10); self.assertLess((w["qty"] - 1) * px, 10)

    def test_after_fill_only_reducing_side(self):
        s = mc.market_spec(recurring())
        p = dict(outcome=1, side="YES", qty=17, avg=0.60)
        want, _ = mc.desired_orders(s, p, 0.64, 0.02, dict(bid=0.60, ask=0.68), 20, CFG)
        self.assertEqual(len(want), 1); self.assertEqual(want[0]["side"], "ask"); self.assertEqual(want[0]["qty"], 17)
        p = dict(outcome=1, side="NO", qty=30, avg=0.33)
        want, _ = mc.desired_orders(s, p, 0.64, 0.02, dict(bid=0.60, ask=0.68), 20, CFG)
        self.assertEqual([(w["side"], w["purpose"]) for w in want], [("bid", "reduce")])

    def test_partial_below_min_topup_within_cap(self):
        s = mc.market_spec(recurring())
        p = dict(outcome=1, side="YES", qty=4, avg=0.60)   # $2.4: cannot post a $10 reducing order
        want, notes = mc.desired_orders(s, p, 0.64, 0.02, dict(bid=0.60, ask=0.68), 27, CFG)
        self.assertEqual([(w["side"], w["purpose"]) for w in want], [("bid", "topup")])
        p = dict(outcome=1, side="YES", qty=16, avg=0.70)  # $11.2 held, top-up would pass $20
        want, notes = mc.desired_orders(s, p, 0.40, 0.02, dict(bid=0.38, ask=0.46), 20, CFG)
        self.assertEqual(want, []); self.assertTrue(any("exposure" in n for n in notes))

    def test_exposure_cap_and_cash(self):
        s = mc.market_spec(recurring())
        cfg = dict(CFG, max_exposure_usd=5)
        want, notes = mc.desired_orders(s, mc.empty_position(1), 0.64, 0.03, dict(bid=0.60, ask=0.68), 30, cfg)
        self.assertEqual(want, [])
        want, notes = mc.desired_orders(s, mc.empty_position(1), 0.64, 0.03, dict(bid=0.60, ask=0.68), 12, CFG)
        self.assertEqual(want, []); self.assertTrue(any("cash" in n for n in notes))

    def test_fill_accounting_open_free_close_maker_fee(self):
        p = mc.empty_position(1)
        r = mc.apply_fill(p, "bid", 0.60, 17, 1.0, CFG)
        self.assertEqual(r["fee"], 0); self.assertAlmostEqual(r["cash"], -10.2)
        self.assertEqual((p["side"], p["qty"]), ("YES", 17))
        r = mc.apply_fill(p, "ask", 0.66, 17, 2.0, CFG)          # deployer market: fee x2
        fee = 17 * 0.66 * 0.0004 * 2
        self.assertAlmostEqual(r["fee"], fee); self.assertAlmostEqual(r["realized"], 17 * 0.06 - fee)
        self.assertEqual(p["qty"], 0)
        r = mc.apply_fill(p, "ask", 0.70, 34, 1.0, CFG)          # flat ask = buy NO at 30c
        self.assertEqual((p["side"], p["qty"]), ("NO", 34)); self.assertAlmostEqual(p["avg"], 0.30)


class Settlement(unittest.TestCase):
    def test_settle_yes_and_no(self):
        p = dict(outcome=1, side="YES", qty=17, avg=0.60)
        r = mc.settle_position(p, 1.0, 1.0, CFG)
        self.assertAlmostEqual(r["fee"], 17 * 0.0007); self.assertAlmostEqual(r["realized"], 17 - 17 * 0.0007 - 10.2)
        self.assertEqual(p["qty"], 0)
        p = dict(outcome=1, side="NO", qty=34, avg=0.30)
        r = mc.settle_position(p, 1.0, 2.0, CFG)                 # NO loses: no payout, no fee
        self.assertEqual(r["payout"], 0); self.assertAlmostEqual(r["realized"], -10.2)

    def test_settle_price_from_expiry_candle(self):
        spec = mc.market_spec(recurring())
        exp_ms = int(spec["expiry"] * 1000)
        feed = FakeFeed(); feed.candle_rows["SOL", "1m"] = [dict(t=exp_ms - 60000, o="58", c="58.5"), dict(t=exp_ms, o="59.2", c="59.0")]
        y, px, src = pm.settle_yes(feed, spec, spec["expiry"] + 300)
        self.assertEqual((y, px), (1.0, 59.2))


class Drawdown(unittest.TestCase):
    def test_pause_and_resume(self):
        st = dict(peak_equity=30.0, pause_until=0)
        self.assertEqual(mc.drawdown_check(st, 26.0, 0, CFG), "ok")
        self.assertEqual(mc.drawdown_check(st, 24.0, 100, CFG), "triggered")
        self.assertEqual(st["pause_until"], 100 + 24 * 3600)
        self.assertEqual(mc.drawdown_check(st, 30.0, 200, CFG), "paused")
        self.assertEqual(mc.drawdown_check(st, 24.5, 100 + 24 * 3600, CFG), "resumed")
        self.assertEqual(st["peak_equity"], 24.5)

    def test_from_peak(self):
        st = dict(peak_equity=30.0, pause_until=0)
        mc.drawdown_check(st, 33.0, 0, CFG)
        self.assertEqual(mc.drawdown_check(st, 27.0, 1, CFG), "triggered")


# ---------------------------------------------------------------- end-to-end with a fake feed
class FakeFeed:
    def __init__(self):
        self.outcomes = [recurring(), recurring(90902, "ETH", 1556.4), {"outcome": 5, "name": "template:priceTouch", "description": ""}]
        self.vol = {"#909050": 600.0, "#909051": 500.0, "#909020": 900.0}
        self.mid = {"SOL": "59.5", "ETH": "1560"}
        self.book = {"#909050": dict(bid=0.60, ask=0.68), "#909020": dict(bid=0.50, ask=0.60)}
        self.book_age_ms = 0
        self.now = T0
        self.trade_rows = {}
        self.candle_rows = {}

    def meta(self):
        return {"outcomes": self.outcomes, "questions": []}

    def ctx(self):
        return [{}, [{"coin": k, "dayNtlVlm": str(v)} for k, v in self.vol.items()]]

    def mids(self):
        return dict(self.mid)

    def books(self, coins):
        return {c: (dict(self.book[c], time=int(self.now * 1000) - self.book_age_ms) if c in self.book else None) for c in coins}

    def trades(self, coin):
        return self.trade_rows.get(coin, [])

    def candles(self, coin, interval, s, e):
        if (coin, interval) in self.candle_rows:
            return self.candle_rows[coin, interval]
        if interval == "1h":
            base = float(self.mid.get(coin, 100))
            return [dict(t=s + i * 3600000, c=str(base * math.exp(0.006 * ((-1) ** i)))) for i in range(168)]
        return []


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_quote_fill_reduce_settle(self):
        f = FakeFeed()
        r = pm.run(self.d, CFG, feed=f, now=T0, log=lambda *a: None)
        self.assertEqual(r["status"], "OK"); self.assertEqual(r["market"], 90905)   # SOL first
        self.assertEqual(len(r["quotes"]), 2)
        bid = next(q for q in r["quotes"] if q["side"] == "bid")
        # a print through our bid 10 minutes later fills half its size
        f.now = T0 + 600
        f.trade_rows["#909050"] = [dict(px=str(bid["px"] - 0.01), sz="60", time=int((T0 + 300) * 1000), tid=7),
                                   dict(px=str(bid["px"]), sz="60", time=int((T0 + 310) * 1000), tid=8)]   # touch: no fill
        r = pm.run(self.d, CFG, feed=f, now=T0 + 600, log=lambda *a: None)
        self.assertEqual(r["fills"], 1)
        self.assertEqual([q["side"] for q in r["quotes"]], ["ask"])                 # only the reducing side
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        self.assertEqual(db.execute("SELECT side, qty FROM positions").fetchone(), ("YES", bid["qty"]))
        # past the 60-min cutoff: no quotes, hold
        f.trade_rows = {}
        exp = mc.market_spec(recurring())["expiry"]
        f.now = exp - 1800
        r = pm.run(self.d, CFG, feed=f, now=exp - 1800, log=lambda *a: None)
        self.assertEqual(r["quotes"], []); self.assertEqual(r["market"], 90905)
        # settlement after expiry from the 06:00 candle
        f.now = exp + 600
        f.outcomes = [o for o in f.outcomes if o["outcome"] != 90905]      # delisted after settling
        f.candle_rows["SOL", "1m"] = [dict(t=int(exp * 1000), o="60.0", c="60.1")]
        r = pm.run(self.d, CFG, feed=f, now=exp + 600, log=lambda *a: None)
        row = db.execute("SELECT yes_settle, qty, realized FROM settlements").fetchone()
        self.assertEqual(row[0], 1.0); self.assertEqual(row[1], bid["qty"])
        self.assertAlmostEqual(row[2], bid["qty"] * (1 - bid["px"]) - bid["qty"] * 0.0007, places=6)
        self.assertIsNone(db.execute("SELECT * FROM positions").fetchone())
        with open(os.path.join(self.d, "reports", "2026-12-28.md")) as fh:
            day = fh.read()
        self.assertIn("What we'd have earned", day)
        self.assertTrue(os.path.exists(os.path.join(self.d, "reports", "latest.md")))
        with open(os.path.join(self.d, "events.jsonl")) as fh:
            self.assertGreater(len(fh.readlines()), 5)

    def test_stale_book_cancels_everything(self):
        f = FakeFeed()
        pm.run(self.d, CFG, feed=f, now=T0, log=lambda *a: None)
        f.book_age_ms = 5 * 60 * 1000
        r = pm.run(self.d, CFG, feed=f, now=T0 + 600, log=lambda *a: None)
        self.assertEqual(r["status"], "STALE"); self.assertEqual(r["quotes"], [])
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM orders WHERE status='open'").fetchone()[0], 0)

    def test_missing_mark_is_stale(self):
        f = FakeFeed(); f.mid = {}
        r = pm.run(self.d, CFG, feed=f, now=T0, log=lambda *a: None)
        self.assertEqual(r["status"], "STALE")

    def test_model_gap_skips_to_next_market(self):
        f = FakeFeed(); f.book["#909050"] = dict(bid=0.20, ask=0.28)   # SOL book far from the model
        r = pm.run(self.d, CFG, feed=f, now=T0, log=lambda *a: None)
        self.assertEqual(r["market"], 90902)                         # falls through to ETH

    def test_no_data(self):
        f = FakeFeed(); f.meta = lambda: None
        r = pm.run(self.d, CFG, feed=f, now=T0, log=lambda *a: None)
        self.assertEqual(r["status"], "NO_DATA")

    def test_drawdown_pause_blocks_quotes(self):
        f = FakeFeed()
        pm.run(self.d, CFG, feed=f, now=T0, log=lambda *a: None)
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        db.execute("UPDATE state SET value='23.5' WHERE key='cash'"); db.commit(); db.close()
        r = pm.run(self.d, CFG, feed=f, now=T0 + 600, log=lambda *a: None)
        self.assertEqual(r["status"], "PAUSED"); self.assertEqual(r["quotes"], [])
        r = pm.run(self.d, CFG, feed=f, now=T0 + 1200, log=lambda *a: None)
        self.assertEqual(r["status"], "PAUSED")


if __name__ == "__main__":
    unittest.main()
