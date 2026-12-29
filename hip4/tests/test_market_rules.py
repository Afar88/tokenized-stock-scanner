"""Offline tests for the market-type trading rules (hip4/market_rules.py + their use in paper_mm). No network.

    python3 -m unittest discover -s hip4/tests -v
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import market_rules as mr  # noqa: E402
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402
from test_hip4_mm import CFG, CFG1, T0, FakeFeed, fair_book, recurring, stock  # noqa: E402

ET = ZoneInfo("America/New_York")
Q = lambda *a, **k: None


def et(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=ET).timestamp()


class Session(unittest.TestCase):
    def test_regular_hours(self):
        self.assertTrue(mr.us_session(et(2027, 1, 4, 10, 0))["is_open"])
        s = mr.us_session(et(2027, 1, 4, 9, 29))
        self.assertFalse(s["is_open"]); self.assertEqual(s["reason"], "before the open")
        self.assertFalse(mr.us_session(et(2027, 1, 4, 16, 0))["is_open"])
        self.assertTrue(mr.us_session(et(2027, 1, 4, 15, 59))["is_open"])
        self.assertAlmostEqual(mr.us_session(et(2027, 1, 4, 9, 45))["minutes_since_open"], 15)

    def test_weekend_holiday_early_close(self):
        self.assertEqual(mr.us_session(et(2027, 1, 2, 12, 0))["reason"], "weekend")
        for d in [(2027, 1, 1), (2027, 1, 18), (2027, 3, 26), (2027, 6, 18), (2027, 7, 5), (2027, 11, 25), (2027, 12, 24)]:
            self.assertEqual(mr.us_session(et(*d, 12, 0))["reason"], "NYSE holiday", d)
        self.assertTrue(mr.us_session(et(2027, 11, 26, 12, 59))["is_open"])
        self.assertEqual(mr.us_session(et(2027, 11, 26, 13, 0))["reason"], "after the early close")
        self.assertTrue(mr.us_session(et(2026, 12, 31, 12, 0))["is_open"])           # New Year's Eve: normal day
        self.assertTrue(all(d.weekday() < 5 for d in mr.NYSE_HOLIDAYS))

    def test_dst_handled_by_zoneinfo(self):
        # DST starts 2027-03-14: the 09:30 ET open is 14:30 UTC before and 13:30 UTC after
        before = datetime(2027, 3, 12, 14, 29, tzinfo=timezone.utc).timestamp()
        after = datetime(2027, 3, 15, 13, 31, tzinfo=timezone.utc).timestamp()
        self.assertFalse(mr.us_session(before)["is_open"]); self.assertTrue(mr.us_session(before + 120)["is_open"])
        self.assertTrue(mr.us_session(after)["is_open"])

    def test_table_range(self):
        self.assertTrue(mr.us_session(et(2027, 6, 1, 12, 0))["known"])
        self.assertFalse(mr.us_session(et(2028, 6, 1, 12, 0))["known"])


class Classes(unittest.TestCase):
    def test_underlying_class(self):
        self.assertEqual(mr.underlying_class("BTC"), "crypto")
        self.assertEqual(mr.underlying_class("xyz:NVDA"), "single_stock")
        self.assertEqual(mr.underlying_class("xyz:XYZ100"), "index")
        self.assertEqual(mr.underlying_class("xyz:SP500"), "index")
        self.assertEqual(mr.underlying_class("xyz:SMH"), "index")             # ETF: no earnings
        self.assertEqual(mr.underlying_class("xyz:GOLD"), "other")
        self.assertEqual(mr.underlying_class("xyz:ANT"), "other")             # pre-IPO: no earnings
        self.assertEqual(mr.ticker_of("xyz:nvda"), "NVDA")


class Macro(unittest.TestCase):
    def test_table_shape(self):
        kinds = {}
        for n, ts in mr.MACRO_EVENTS:
            kinds[n] = kinds.get(n, 0) + 1
            d = datetime.fromtimestamp(ts, timezone.utc).astimezone(ET)
            self.assertLess(d.weekday(), 5, (n, d))
            self.assertIn((d.hour, d.minute), [(8, 30), (14, 0)])
        self.assertEqual(kinds, {"FOMC decision": 8, "FOMC minutes": 9, "CPI": 12, "NFP": 12, "PPI": 12, "PCE": 12,
                                 "GDP advance": 4, "Retail Sales": 12})

    def test_cpi_window(self):
        t = et(2027, 1, 13, 8, 30)
        self.assertIn("CPI", mr.macro_block(t - 30 * 60, CFG))
        self.assertIsNone(mr.macro_block(t - 31 * 60, CFG))
        self.assertIn("CPI", mr.macro_block(t + 30 * 60, CFG))
        self.assertIsNone(mr.macro_block(t + 31 * 60, CFG))

    def test_fomc_minutes_pce_gdp_retail(self):
        self.assertIn("FOMC decision", mr.macro_block(et(2027, 3, 17, 14, 10), CFG))
        self.assertIn("FOMC minutes", mr.macro_block(et(2026, 12, 30, 13, 45), CFG))
        self.assertIn("08:30", mr.macro_block(et(2027, 1, 28, 8, 40), CFG))          # PCE + GDP advance
        self.assertIn("Retail Sales", mr.macro_block(et(2027, 1, 15, 8, 30), CFG))
        self.assertIn("PPI", mr.macro_block(et(2027, 1, 14, 8, 30), CFG))
        self.assertIn("NFP", mr.macro_block(et(2027, 1, 8, 8, 30), CFG))
        self.assertIsNone(mr.macro_block(et(2027, 1, 13, 14, 0), CFG))               # nothing at 14:00 that day

    def test_configurable(self):
        t = et(2027, 1, 13, 8, 30)
        self.assertIsNone(mr.macro_block(t + 20 * 60, dict(CFG, macro_pause_after_min=10)))
        self.assertIsNone(mr.macro_block(t, dict(CFG, macro_event_kinds=["FOMC decision"])))
        self.assertIn("no 2028", mr.macro_block(et(2028, 2, 1, 12, 0), CFG))         # out of table: fail safe
        self.assertIsNone(mr.macro_block(et(2028, 2, 1, 12, 0), dict(CFG, calendar_out_of_range_blocks=False)))


def rh_payload(d, timing="pm", verified=True, time=None):
    return {"results": [{"symbol": "NVDA", "report": {"date": d, "time": time, "timing": timing, "verified": verified}}]}


def cnbc_payload(sym, ne, at="A"):
    return {"FormattedQuoteResult": {"FormattedQuote": [{"symbol": sym, "EventData": {"next_earnings_date": ne, "announce_time": at}}]}}


class Earnings(unittest.TestCase):
    def fake_get(self, rh=None, cn=None):
        def get(url):
            if "robinhood" in url:
                if isinstance(rh, Exception):
                    raise rh
                return rh
            if isinstance(cn, Exception):
                raise cn
            return cn
        return get

    def test_fetch_parses_both_sources(self):
        info = mr.fetch_earnings("NVDA", self.fake_get(rh_payload("2027-02-24", time="2027-02-24T21:20:00Z"),
                                                        cnbc_payload("NVDA", "02/23/2027(est)")))
        self.assertTrue(info["ok"]); self.assertEqual(info["sources"], ["robinhood", "cnbc"])
        rh, cn = info["events"]
        self.assertEqual(rh["date"], "2027-02-24"); self.assertTrue(rh["verified"])
        self.assertEqual(rh["time"], datetime(2027, 2, 24, 21, 20, tzinfo=timezone.utc).timestamp())
        self.assertEqual((cn["date"], cn["verified"], cn["timing"]), ("2027-02-23", False, "A"))
        bad = mr.fetch_earnings("NVDA", self.fake_get(RuntimeError("x"), RuntimeError("y")))
        self.assertFalse(bad["ok"])

    def test_window_48h_before_24h_after(self):
        info = dict(ok=True, events=[dict(date="2027-02-24", time=None, timing="pm", verified=True)])
        rep_lo, rep_hi = et(2027, 2, 24, 16, 0), et(2027, 2, 24, 17, 30)
        self.assertIn("blackout", mr.earnings_block(info, rep_lo - 48 * 3600 + 60, CFG))
        self.assertIsNone(mr.earnings_block(info, rep_lo - 48 * 3600 - 60, CFG))
        self.assertIn("blackout", mr.earnings_block(info, rep_hi + 24 * 3600 - 60, CFG))
        # after the window and no next report listed: unknown -> blocked
        self.assertIn("unknown", mr.earnings_block(info, rep_hi + 24 * 3600 + 60, CFG))
        self.assertIsNone(mr.earnings_block(info, rep_hi + 24 * 3600 + 60, dict(CFG, earnings_unknown_blocks=False)))
        self.assertIsNone(mr.earnings_block(info, rep_lo - 72 * 3600, dict(CFG, earnings_pre_hours=24)))

    def test_estimated_date_gets_slack_and_unknown_blocks(self):
        info = dict(ok=True, events=[dict(date="2027-02-23", time=None, timing="A", verified=False)])
        lo = et(2027, 2, 23, 16, 0)
        self.assertIn("est", mr.earnings_block(info, lo - 48 * 3600 - 12 * 3600, CFG))   # inside the 1-day slack
        self.assertIsNone(mr.earnings_block(info, lo - 48 * 3600 - 25 * 3600, CFG))
        self.assertIn("sources failed", mr.earnings_block(dict(ok=False, events=[]), lo, CFG))
        self.assertIn("unknown", mr.earnings_block(None, lo, CFG))
        self.assertIn("no upcoming", mr.earnings_block(dict(ok=True, events=[]), lo, CFG))


class Shock(unittest.TestCase):
    def candles(self, now, o, h, l):
        return [dict(t=int((now - 600 + 60 * i) * 1000), o=str(o), h=str(h if i == 5 else o), l=str(l if i == 7 else o),
                     c=str(o)) for i in range(10)]

    def test_perp_move(self):
        now = 1_800_000_000.0
        self.assertAlmostEqual(mr.perp_move(self.candles(now, 100, 101.2, 100), now, 10), 0.012)
        self.assertAlmostEqual(mr.perp_move(self.candles(now, 100, 100, 99.5), now, 10), 0.005)
        old = [dict(t=int((now - 3600) * 1000), o="100", h="120", l="80", c="100")]
        self.assertIsNone(mr.perp_move(old, now, 10))                          # outside the 10-min window
        self.assertEqual(mr.shock_threshold("crypto", CFG), 0.01)
        self.assertEqual(mr.shock_threshold("single_stock", CFG), 0.006)
        self.assertEqual(mr.shock_threshold("index", CFG), 0.006)

    def test_spread_jump(self):
        self.assertAlmostEqual(mr.spread_jump(0.09, [0.04, 0.04, 0.05], CFG), 2.25)
        self.assertIsNone(mr.spread_jump(0.08, [0.04, 0.04, 0.05], CFG))         # exactly 2x: not more
        self.assertIsNone(mr.spread_jump(0.20, [0.04, 0.04], CFG))               # too few samples
        self.assertIsNone(mr.spread_jump(0.09, [0.04, 0.04, 0.05], dict(CFG, shock_spread_mult=3.0)))


# ---------------------------------------------------------------- end to end
class StockFeed(FakeFeed):
    """NVDA single stock + XYZ100 index binaries expiring Fri 2027-01-08 21:00 UTC."""

    def __init__(self, now, earnings=None):
        super().__init__()
        self.now = now
        self.outcomes = [stock(87795, "xyz:NVDA", 145, "20270108-2100"), stock(91871, "xyz:XYZ100", 27911, "20270108-2100")]
        self.mid = {"xyz:NVDA": "146", "xyz:XYZ100": "27950"}
        self.vol = {"#877950": 5000.0, "#918710": 5000.0}
        e1 = mc.market_spec(self.outcomes[0])["expiry"]
        self.book = {"#877950": fair_book(146, 145, e1, now, stock=True), "#918710": fair_book(27950, 27911, e1, now, stock=True)}
        self.earn = earnings

    def earnings(self, symbol):
        return self.earn


FAR = dict(ok=True, events=[dict(date="2027-02-24", time=None, timing="pm", verified=True)], sources=["robinhood"])


class EndToEndRules(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def skips(self, d=None):
        db = sqlite3.connect(os.path.join(d or self.d, "hip4_paper.sqlite"))
        try:
            return db.execute("SELECT outcome, reason FROM skips").fetchall()
        finally:
            db.close()

    def test_stock_hours_open_width_and_closing_only_outside(self):
        cfg = dict(CFG, max_markets=1)
        t = et(2027, 1, 5, 9, 40)                                              # 10 min after the open
        f = StockFeed(t, FAR)
        r = pm.run(self.d, cfg, feed=f, now=t, log=Q)
        self.assertEqual(r["markets"], [87795]); self.assertEqual(len(r["quotes"]), 2)
        d2 = tempfile.mkdtemp()
        try:
            pm.run(d2, dict(cfg, us_open_extra_width=0.0), feed=StockFeed(t, FAR), now=t, log=Q)
            w = lambda d: sqlite3.connect(os.path.join(d, "hip4_paper.sqlite")).execute(
                "SELECT width FROM marks WHERE outcome=87795").fetchone()[0]
            self.assertAlmostEqual(w(self.d) - w(d2), 0.005)                  # +0.5c in the first 30 min
        finally:
            shutil.rmtree(d2)
        # a fill on the bid, then the close passes: only the closing quote stays
        bid = next(q for q in r["quotes"] if q["side"] == "bid")
        t2 = et(2027, 1, 5, 16, 5)
        f.now = t2
        f.trade_rows["#877950"] = [dict(px=str(bid["px"] - 0.01), sz=str(4 * bid["qty"]), time=int((t + 300) * 1000), tid=1)]
        r = pm.run(self.d, dict(cfg, max_markets=2), feed=f, now=t2, log=Q)
        self.assertEqual(r["fills"], 1)
        self.assertEqual([(q["outcome"], q["purpose"]) for q in r["quotes"]], [(87795, "reduce")])
        self.assertIn((91871, "outside US regular hours (after the close)"), self.skips())   # the flat index market
        with open(os.path.join(self.d, "reports", "latest.md")) as fh:
            latest = fh.read()
        self.assertIn("US hours: after the close", latest); self.assertIn("Trading rules", latest)

    def test_weekend_and_holiday_block_opening(self):
        for t, why in ((et(2027, 1, 9, 12, 0), "weekend"), (et(2027, 1, 18, 12, 0), "NYSE holiday")):
            d = tempfile.mkdtemp()
            try:
                f = StockFeed(t, FAR)
                f.outcomes = [stock(87795, "xyz:NVDA", 145, "20270122-2100")]
                f.book = {"#877950": fair_book(146, 145, mc.market_spec(f.outcomes[0])["expiry"], t, stock=True)}
                r = pm.run(d, CFG, feed=f, now=t, log=Q)
                self.assertEqual(r["quotes"], [])
                self.assertIn(why, " ".join(x[1] for x in self.skips(d)))
            finally:
                shutil.rmtree(d)

    def test_earnings_blackout_unknown_and_index_exempt(self):
        t = et(2027, 1, 5, 11, 0)
        soon = dict(ok=True, events=[dict(date="2027-01-06", time=None, timing="pm", verified=True)], sources=["robinhood"])
        for info, frag in ((soon, "earnings blackout"), (None, "earnings date unknown"),
                           (dict(ok=False, events=[], sources=[]), "sources failed")):
            d = tempfile.mkdtemp()
            try:
                r = pm.run(d, CFG, feed=StockFeed(t, info), now=t, log=Q)
                self.assertNotIn(87795, r["markets"])                          # NVDA blocked ...
                self.assertIn(91871, r["markets"])                             # ... the index is exempt
                self.assertIn(frag, " ".join(x[1] for x in self.skips(d) if x[0] == 87795))
            finally:
                shutil.rmtree(d)
        r = pm.run(self.d, CFG, feed=StockFeed(t, FAR), now=t, log=Q)
        self.assertIn(87795, r["markets"])
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        cache = json.loads(db.execute("SELECT value FROM state WHERE key='earnings_cache'").fetchone()[0])
        self.assertIn("NVDA", cache)                                           # cached for the next runs
        self.assertIsNone(pm.rule_check(pm.Ledger(os.path.join(self.d, "hip4_paper.sqlite")), StockFeed(t, None), CFG, 87795,
                                        mc.market_spec(stock(87795, "xyz:NVDA", 145, "20270108-2100")),
                                        None, t + 3600, Q, {})[0])             # cache hit: no unknown block

    def crypto_feed(self, now, exp="20270114-0600"):
        f = FakeFeed()
        f.now = now
        f.outcomes = [recurring(90905, "SOL", 59.1, exp), recurring(90902, "ETH", 1556.4, exp)]
        e = mc.market_spec(f.outcomes[0])["expiry"]
        f.book = {"#909050": fair_book(59.5, 59.1, e, now), "#909020": fair_book(1560, 1556.4, e, now)}
        return f

    def test_crypto_macro_pause_then_resume(self):
        cpi = et(2027, 1, 13, 8, 30)
        r = pm.run(self.d, CFG, feed=self.crypto_feed(cpi + 600), now=cpi + 600, log=Q)
        self.assertEqual(r["quotes"], []); self.assertEqual(r["status"], "NO_MARKET")
        self.assertEqual(r["skips"].get("macro: release window"), 2)
        self.assertTrue(all("CPI" in x[1] for x in self.skips()))
        r = pm.run(self.d, CFG, feed=self.crypto_feed(cpi + 1900), now=cpi + 1900, log=Q)
        self.assertEqual(r["markets"], [90905, 90902])
        # rules off: no pause
        d = tempfile.mkdtemp()
        try:
            r = pm.run(d, dict(CFG, rules_enabled=False), feed=self.crypto_feed(cpi), now=cpi, log=Q)
            self.assertEqual(len(r["markets"]), 2)
        finally:
            shutil.rmtree(d)

    def test_shock_breaker_perp_move_pauses_30_min(self):
        f = FakeFeed()
        now = T0
        f.candle_rows["SOL", "1m"] = [dict(t=int((now - 540 + 60 * i) * 1000), o="59.5", h="60.3" if i == 4 else "59.5",
                                           l="59.5", c="59.5") for i in range(9)]      # +1.34% spike
        r = pm.run(self.d, CFG1, feed=f, now=now, log=Q)
        self.assertEqual(r["market"], 90902)                                   # SOL paused, ETH quoted
        self.assertEqual(r["skips"].get("shock breaker: tripped"), 1)
        with open(os.path.join(self.d, "events.jsonl")) as fh:
            self.assertIn("shock_breaker", fh.read())
        del f.candle_rows["SOL", "1m"]
        f.now = now + 1200
        r = pm.run(self.d, CFG1, feed=f, now=now + 1200, log=Q)
        self.assertEqual(r["skips"].get("shock breaker: pause"), 1); self.assertEqual(r["market"], 90902)
        f.now = now + 1860
        r = pm.run(self.d, CFG1, feed=f, now=now + 1860, log=Q)
        self.assertEqual(r["market"], 90905)                                   # 31 min later: back
        # a 0.8% crypto move is under the 1% threshold
        d = tempfile.mkdtemp()
        try:
            f2 = FakeFeed()
            f2.candle_rows["SOL", "1m"] = [dict(t=int((now - 300) * 1000), o="59.5", h=str(59.5 * 1.008), l="59.5", c="59.5")]
            self.assertEqual(pm.run(d, CFG1, feed=f2, now=now, log=Q)["market"], 90905)
        finally:
            shutil.rmtree(d)

    def test_shock_breaker_spread_jump_and_held_market_keeps_closing(self):
        f = FakeFeed()
        r = None
        for i in range(3):                                                     # three snapshots of an 8c spread
            f.now = T0 + 600 * i
            r = pm.run(self.d, CFG1, feed=f, now=f.now, log=Q)
        bid = next(q for q in r["quotes"] if q["side"] == "bid")
        f.now = T0 + 1800
        f.book["#909050"] = dict(bid=0.53, ask=0.72)                           # 19c > 2 x 8c
        f.trade_rows["#909050"] = [dict(px=str(bid["px"] - 0.01), sz=str(4 * bid["qty"]), time=int((T0 + 1500) * 1000), tid=5)]
        r = pm.run(self.d, CFG1, feed=f, now=f.now, log=Q)
        self.assertEqual(r["fills"], 1)
        self.assertEqual([(q["outcome"], q["purpose"]) for q in r["quotes"]], [(90905, "reduce")])   # closing still allowed
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        sh = json.loads(db.execute("SELECT value FROM state WHERE key='shock_until'").fetchone()[0])
        self.assertIn("90905", sh); self.assertIn("median", sh["90905"][1])
        self.assertAlmostEqual(sh["90905"][0], T0 + 1800 + 1800)


if __name__ == "__main__":
    unittest.main()
