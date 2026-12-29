"""Offline tests for the exit guard on closing quotes (post-mortem #91871, 2026-12-29). No network.

    python3 -m unittest discover -s hip4/tests -v
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402
from test_hip4_mm import CFG, fair_book, stock  # noqa: E402
from test_market_rules import FAR, StockFeed, et  # noqa: E402

Q = lambda *a, **k: None
G = lambda side, want, prev, vol, cfg=CFG: mc.guard_exit_price(side, want, prev, vol, cfg)


def utc(hh, mm, ss=0):
    return datetime(2026, 12, 29, hh, mm, ss, tzinfo=timezone.utc).timestamp()


# #91871 XYZ100 >= 27911 (expires 2027-01-08 21:00 UTC per the stock helper; the real one was a later
# multi-day market, which does not change the guard). Fair and half-width are the values the bot logged in
# hip4-data `marks` for runs 95-100; books are the run snapshots. We held 25 NO @ 58c, so the closing quote is a bid.
INCIDENT = [  # run, time UTC, fair, half-width, book bid, book ask
    (96, utc(14, 3, 17), 0.3524, 0.0461, 0.3695, 0.38),
    (97, utc(14, 13, 15), 0.4079, 0.0294, 0.411, 0.4205),
    (98, utc(14, 23, 17), 0.3696, 0.0411, 0.385, 0.405),
    (99, utc(14, 33, 15), 0.4595, 0.0200, 0.475, 0.49),
    (100, utc(14, 43, 14), 0.5337, 0.0200, 0.5165, 0.5296),
]
RUN95_BID = 0.28        # the closing bid the bot posted at run 95 (13:53 UTC)
PRINTS_AFTER_100 = [0.42499, 0.42275, 0.42265]   # the prints that filled the 51.3c bid at run 101


class PurePrice(unittest.TestCase):
    def test_volatile_holds_previous(self):
        self.assertEqual(G("bid", 0.513, 0.328, True), (0.328, "held"))
        self.assertEqual(G("ask", 0.40, 0.45, True), (0.45, "held"))          # ask cannot go down
        self.assertEqual(G("bid", 0.30, 0.328, True), (0.30, None))           # backing off is allowed
        self.assertEqual(G("ask", 0.47, 0.45, True), (0.47, None))

    def test_step_limit_always(self):
        self.assertEqual(G("bid", 0.378, 0.306, False), (0.336, "step"))
        self.assertEqual(G("ask", 0.30, 0.40, False), (0.37, "step"))
        self.assertEqual(G("bid", 0.33, 0.306, False), (0.33, None))          # +2.4c: inside the 3c step
        self.assertEqual(G("bid", 0.10, 0.306, False), (0.10, None))          # less aggressive: unlimited
        self.assertEqual(G("ask", 0.90, 0.40, False), (0.90, None))
        self.assertEqual(G("bid", 0.378, 0.306, False, dict(CFG, exit_max_step_c=5.0)), (0.356, "step"))

    def test_no_previous_quote(self):
        self.assertEqual(G("bid", 0.439, None, True), (0.419, "wider"))       # 2c wider in a volatile window
        self.assertEqual(G("ask", 0.60, None, True), (0.62, "wider"))
        self.assertEqual(G("bid", 0.439, None, False), (0.439, None))         # calm: normal price
        self.assertEqual(G("bid", 0.01, None, True), (0.001, "wider"))        # never below one tick: always a quote
        self.assertEqual(G("ask", 0.99, None, True), (0.999, "wider"))


class Incident91871(unittest.TestCase):
    """Replay runs 96-100 through the real quoting and guard code."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.L = pm.Ledger(os.path.join(self.d, "hip4_paper.sqlite"))
        self.spec = mc.market_spec(stock(91871, "xyz:XYZ100", 27911, "20270108-2100"))

    def tearDown(self):
        self.L.db.close()
        shutil.rmtree(self.d)

    def replay(self, cfg, prev=RUN95_BID):
        pos = dict(outcome=91871, side="NO", qty=25, avg=0.58)
        exit_last = {"91871": dict(side="bid", px=prev, pos_side="NO")} if prev is not None else {}
        out = []
        for run, t, fair, w, bb, ba in INCIDENT:
            want, _ = mc.desired_orders(self.spec, pos, fair, w, dict(bid=bb, ask=ba), 0.0, cfg)
            self.assertEqual([(d["side"], d["purpose"]) for d in want], [("bid", "reduce")])
            g = pm.exit_guard(self.L, cfg, 91871, self.spec, pos, want, t, set(), exit_last, run)
            px = want[0]["px"]
            exit_last["91871"] = dict(side="bid", px=px, pos_side="NO")
            out.append((run, want[0]["want_px"], px, g and g["reason"], g and g["windows"]))
        return out

    def test_unguarded_reproduces_the_incident(self):
        r = self.replay(dict(CFG, exit_guard_enabled=False))
        self.assertEqual([x[2] for x in r], [0.306, 0.378, 0.328, 0.439, 0.513])   # matches the orders table
        bid = dict(id=1, side="bid", px=r[-1][2], remaining=25, placed_ms=0)
        fills = mc.match_fills([bid], [dict(px=str(p), sz="10", time=1, tid=i) for i, p in enumerate(PRINTS_AFTER_100)], CFG)
        self.assertEqual(sum(f["qty"] for f in fills), 15)                   # the stale 51.3c bid fills on 42c prints

    def test_guarded_bid_cannot_reach_51c(self):
        r = self.replay(CFG)
        by = {x[0]: x for x in r}
        self.assertEqual(by[96][2:4], (0.306, None))                          # +2.6c vs run 95: inside the step
        self.assertEqual(by[97][2:4], (0.336, "step"))                        # wanted 37.8c, max +3c
        self.assertEqual(by[98][2:4], (0.328, None))                          # backing off is free
        self.assertEqual(by[99][2:4], (0.328, "held"))                        # 14:33: first 30 min of the US session
        self.assertEqual(by[99][4], ["US open first 30 min"])
        self.assertEqual(by[100][1], 0.513)                                   # what the bot wanted ...
        self.assertEqual(by[100][2:4], (0.328, "held"))                       # ... what it may post
        self.assertLess(max(x[2] for x in r), 0.513)
        bid = dict(id=1, side="bid", px=by[100][2], remaining=25, placed_ms=0)
        prints = [dict(px=str(p), sz="10", time=1, tid=i) for i, p in enumerate(PRINTS_AFTER_100)]
        self.assertEqual(mc.match_fills([bid], prints, CFG), [])             # 42c prints do not go through 32.8c

    def test_without_a_previous_quote(self):
        r = self.replay(CFG, prev=None)
        self.assertEqual([x[2] for x in r], [0.306, 0.336, 0.328, 0.328, 0.328])
        # first closing quote inside the window with nothing before it: 2c wider than normal
        g = pm.exit_guard(self.L, CFG, 91871, self.spec, dict(outcome=91871, side="NO", qty=25, avg=0.58),
                          [dict(side="bid", px=0.513, qty=25, purpose="reduce")], INCIDENT[-1][1], set(), {}, 999)
        self.assertEqual((g["reason"], g["px"]), ("wider", 0.493))

    def test_step_limit_only_would_still_stay_under(self):
        cfg = dict(CFG, us_open_extra_width_min=0)                            # no US-open window: step limit alone
        r = self.replay(cfg)
        self.assertEqual([x[2] for x in r], [0.306, 0.336, 0.328, 0.358, 0.388])

    def test_near_expiry_keeps_old_behaviour(self):
        pos = dict(outcome=91871, side="NO", qty=25, avg=0.58)
        t = self.spec["expiry"] - 20 * 60
        want = [dict(side="bid", px=0.513, qty=25, purpose="reduce")]
        g = pm.exit_guard(self.L, CFG, 91871, self.spec, pos, want, t, {91871}, {"91871": dict(side="bid", px=0.30, pos_side="NO")}, 5)
        self.assertIsNone(g); self.assertEqual(want[0]["px"], 0.513)
        want = [dict(side="bid", px=0.513, qty=25, purpose="reduce")]
        g = pm.exit_guard(self.L, CFG, 91871, self.spec, pos, want, self.spec["expiry"] - 40 * 60, set(),
                          {"91871": dict(side="bid", px=0.30, pos_side="NO")}, 5)
        self.assertEqual((g["reason"], want[0]["px"]), ("step", 0.33))        # 40 min out: still guarded

    def test_other_windows_and_position_change(self):
        pos = dict(outcome=91871, side="NO", qty=25, avg=0.58)
        last = {"91871": dict(side="bid", px=0.30, pos_side="NO")}
        t = utc(18, 0)                                                         # mid-session, calm
        self.assertEqual(pm.exit_windows(self.L, CFG, 91871, self.spec, t, set()), [])
        self.assertEqual(pm.exit_windows(self.L, CFG, 91871, self.spec, t, {91871}), ["headline pause"])
        self.L.put("shock_until", {"91871": [t + 600, "test"]})
        self.assertEqual(pm.exit_windows(self.L, CFG, 91871, self.spec, t, set()), ["shock breaker pause"])
        self.L.put("shock_until", {})
        cpi = et(2027, 1, 13, 8, 30)
        self.assertEqual(pm.exit_windows(self.L, CFG, 91871, self.spec, cpi, set()), ["macro release pause"])
        want = [dict(side="bid", px=0.45, qty=25, purpose="reduce")]
        g = pm.exit_guard(self.L, CFG, 91871, self.spec, pos, want, t, {91871}, last, 5)
        self.assertEqual((g["reason"], want[0]["px"]), ("held", 0.30))
        # a previous quote from the other side of the book (old YES position) does not count
        self.assertIsNone(pm.prev_close_px(self.L, {"91871": dict(side="ask", px=0.6, pos_side="YES")}, 91871, "bid", pos, 5))


class EndToEnd(unittest.TestCase):
    """Held NO on the index market: a calm closing bid before the open, then a spike in the first 30 min."""

    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def feed(self, t, S):
        f = StockFeed(t, FAR)
        f.outcomes = [stock(91871, "xyz:XYZ100", 27911, "20270108-2100")]
        f.mid = {"xyz:XYZ100": str(S)}
        e = mc.market_spec(f.outcomes[0])["expiry"]
        f.book = {"#918710": fair_book(S, 27911, e, t, stock=True, half=0.006)}
        return f

    def seed(self):
        L = pm.Ledger(os.path.join(self.d, "hip4_paper.sqlite"))
        L.put("cash", 30 - 25 * 0.58); L.put("peak_equity", 30.0); L.put("pause_until", 0)
        L.put("realized", 0.0); L.put("fees", 0.0)
        L.save_pos(dict(outcome=91871, side="NO", qty=25, avg=0.58))
        L.db.commit(); L.db.close()

    def latest(self):
        with open(os.path.join(self.d, "reports", "latest.md")) as fh:
            return fh.read()

    def bid(self, r):
        return next(q["px"] for q in r["quotes"] if q["purpose"] == "reduce")

    def test_spike_after_open_holds_the_closing_bid(self):
        self.seed()
        t1 = et(2027, 1, 5, 9, 15)                                             # before the open: calm closing bid
        r1 = pm.run(self.d, CFG, feed=self.feed(t1, 27880), now=t1, log=Q)
        b1 = self.bid(r1)
        t2 = et(2027, 1, 5, 9, 40)                                             # 10 min after the open, index spikes
        f2 = self.feed(t2, 28600)
        r2 = pm.run(self.d, CFG, feed=f2, now=t2, log=Q)
        self.assertEqual(self.bid(r2), b1)                                     # held, not chased
        with open(os.path.join(self.d, "events.jsonl")) as fh:
            evs = [json.loads(x) for x in fh if '"exit_guard"' in x]
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["action"], evs[0]["px"], evs[0]["windows"]), ("held", b1, ["US open first 30 min"]))
        self.assertGreater(evs[0]["wanted_px"], b1)
        with open(os.path.join(self.d, "reports", "latest.md")) as fh:
            latest = fh.read()
        self.assertIn(f"- **Exit guard:** #91871 exit guard: held bid at {b1*100:.1f}c (wanted {evs[0]['wanted_px']*100:.1f}c", latest)
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        st = json.loads(db.execute("SELECT value FROM state WHERE key='exit_last'").fetchone()[0])
        self.assertEqual(st["91871"]["px"], b1)
        # after the window the step limit still applies: at most +3c per run
        t3 = et(2027, 1, 5, 10, 10)
        r3 = pm.run(self.d, CFG, feed=self.feed(t3, 28600), now=t3, log=Q)
        self.assertAlmostEqual(self.bid(r3), round(b1 + 0.03, 3))
        self.assertIn("step-limited bid", self.latest())

    def test_guard_off_chases(self):
        self.seed()
        cfg = dict(CFG, exit_guard_enabled=False)
        t1 = et(2027, 1, 5, 9, 15)
        b1 = self.bid(pm.run(self.d, cfg, feed=self.feed(t1, 27880), now=t1, log=Q))
        t2 = et(2027, 1, 5, 9, 40)
        b2 = self.bid(pm.run(self.d, cfg, feed=self.feed(t2, 28600), now=t2, log=Q))
        self.assertGreater(b2, b1 + 0.03)
        self.assertIn("Exit guard:** OFF", self.latest())


if __name__ == "__main__":
    unittest.main()
