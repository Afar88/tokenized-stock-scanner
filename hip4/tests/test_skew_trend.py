"""Offline tests for the inventory skew and the trend-tilt A/B test (added 2026-12-29). No network.

    python3 -m unittest discover -s hip4/tests -v
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import grading as gr  # noqa: E402
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402
from test_hip4_mm import CFG, CFG1, OLD_SCHEMA, T0, FakeFeed, MultiMarketFeed, recurring, stock  # noqa: E402

QUIET = lambda *a: None


def pos(side, qty, avg, oid=1):
    return dict(outcome=oid, side=side, qty=qty, avg=avg)


class InventorySkew(unittest.TestCase):
    def test_direction_and_size_yes_no(self):
        # cost $2.50 of a $5 cap, k 0.5, half-width 2c -> 0.5 x 0.5 x 2c = 0.5c
        self.assertAlmostEqual(mc.inventory_skew(pos("YES", 5, 0.50), 0.02, CFG), -0.005)
        self.assertAlmostEqual(mc.inventory_skew(pos("NO", 5, 0.50), 0.02, CFG), +0.005)
        self.assertAlmostEqual(mc.inventory_skew(pos("YES", 10, 0.40), 0.03, CFG), -0.5 * 0.8 * 0.03)
        self.assertAlmostEqual(mc.inventory_skew(pos("YES", 5, 0.50), 0.02, dict(CFG, inventory_skew_k=1.0)), -0.01)

    def test_flat_or_off_is_zero(self):
        self.assertEqual(mc.inventory_skew(mc.empty_position(1), 0.02, CFG), 0.0)
        self.assertEqual(mc.inventory_skew(pos("YES", 5, 0.5), 0.02, dict(CFG, inventory_skew_enabled=False)), 0.0)

    def test_capped_at_one_half_width(self):
        self.assertAlmostEqual(mc.inventory_skew(pos("YES", 50, 0.50), 0.02, CFG), -0.02)     # $25 cost: 2.5 w -> w
        self.assertAlmostEqual(mc.inventory_skew(pos("NO", 5, 0.50), 0.02, dict(CFG, inventory_skew_k=4.0)), 0.02)

    def test_both_quotes_move_toward_offloading(self):
        s = mc.market_spec(recurring())
        book = dict(bid=0.40, ask=0.60)                       # wide book: the quotes are not pinned to it
        sk = mc.inventory_skew(pos("YES", 5, 0.50), 0.02, CFG)
        b0, a0 = mc.quote_prices(0.50, 0.02, 0.40, 0.60, dict(CFG, max_improve=1.0))
        b1, a1 = mc.quote_prices(0.50 + sk, 0.02, 0.40, 0.60, dict(CFG, max_improve=1.0))
        self.assertLess(b1, b0); self.assertLess(a1, a0)      # holding YES: bid AND ask lower
        self.assertAlmostEqual(a0 - a1, 0.005, places=6)
        # through desired_orders: the closing ask of a YES holding is 0.5c cheaper, the NO holding's closing bid 0.5c higher
        want0, _ = mc.desired_orders(s, pos("YES", 5, 0.50), 0.62, 0.02, book, 10, CFG)
        want1, _ = mc.desired_orders(s, pos("YES", 5, 0.50), 0.62 + sk, 0.02, book, 10, CFG)
        self.assertEqual([(d["side"], d["purpose"]) for d in want1], [("ask", "reduce")])
        self.assertAlmostEqual(want0[0]["px"] - want1[0]["px"], 0.005, places=6)
        skn = mc.inventory_skew(pos("NO", 5, 0.50), 0.02, CFG)
        w0, _ = mc.desired_orders(s, pos("NO", 5, 0.50), 0.38, 0.02, book, 10, CFG)
        w1, _ = mc.desired_orders(s, pos("NO", 5, 0.50), 0.38 + skn, 0.02, book, 10, CFG)
        self.assertEqual(w1[0]["side"], "bid")
        self.assertAlmostEqual(w1[0]["px"] - w0[0]["px"], 0.005, places=6)


class SkewVsExitGuard(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.L = pm.Ledger(os.path.join(self.d, "hip4_paper.sqlite"))
        self.spec = mc.market_spec(stock(91871, "xyz:XYZ100", 27911, "20270108-2100"))
        self.now = self.spec["expiry"] - 5 * 86400

    def tearDown(self):
        self.L.db.close()
        shutil.rmtree(self.d)

    def closing(self, p, fair, w, book):
        sk = mc.inventory_skew(p, w, CFG)
        want, _ = mc.desired_orders(self.spec, p, fair + sk, w, book, 0.0, CFG)
        return want, sk

    def test_step_limit_beats_skew(self):
        p = pos("NO", 25, 0.58, 91871)                  # $14.50 cost: skew capped at one half-width (5c)
        book = dict(bid=0.399, ask=0.60)                # a bid may sit 0.1c above the best bid at most
        want, sk = self.closing(p, 0.40, 0.05, book)
        self.assertAlmostEqual(sk, 0.05)
        self.assertAlmostEqual(want[0]["px"], 0.40, places=6)          # 40c - 5c + 5c skew
        last = {"91871": dict(side="bid", px=0.35, pos_side="NO")}      # the unskewed bid
        g = pm.exit_guard(self.L, CFG, 91871, self.spec, p, want, self.now, set(), last, 7)
        self.assertEqual((g["reason"], want[0]["px"]), ("step", 0.38))   # at most 3c more aggressive

    def test_volatile_window_holds_despite_skew(self):
        p = pos("YES", 10, 0.50, 91871)
        book = dict(bid=0.40, ask=0.631)
        want, sk = self.closing(p, 0.60, 0.04, book)
        self.assertAlmostEqual(sk, -0.02)
        self.assertAlmostEqual(want[0]["px"], 0.63, places=6)          # skewed 62c, the book keeps it at 63c
        self.L.put("shock_until", {"91871": [self.now + 600, "test shock"]})
        last = {"91871": dict(side="ask", px=0.64, pos_side="YES")}
        g = pm.exit_guard(self.L, CFG, 91871, self.spec, p, want, self.now, set(), last, 7)
        self.assertEqual(g["reason"], "held"); self.assertEqual(want[0]["px"], 0.64)   # skew wanted 63c
        self.assertIn("shock breaker pause", g["windows"])
        hb = [dict(side="ask", px=0.62, qty=10, purpose="reduce")]
        g = pm.exit_guard(self.L, CFG, 91871, self.spec, p, hb, self.now, {91871}, {}, 7)   # headline, no previous
        self.assertEqual((g["reason"], hb[0]["px"]), ("wider", 0.64))


class ABGroups(unittest.TestCase):
    def test_deterministic_and_balanced(self):
        g = [mc.ab_group(o, CFG) for o in range(2000)]
        self.assertEqual(g, [mc.ab_group(o, CFG) for o in range(2000)])
        self.assertEqual(set(g), {"A", "B"})
        self.assertTrue(800 < g.count("B") < 1200)
        self.assertEqual(mc.ab_group(90905, CFG), "B"); self.assertEqual(mc.ab_group(90902, CFG), "A")
        other = [mc.ab_group(o, dict(CFG, trend_ab_salt="other")) for o in range(2000)]
        self.assertNotEqual(g, other)                            # the salt reshuffles

    def test_trend_return(self):
        now = T0
        cs = [dict(t=int((now - 31 * 60) * 1000), o="98"), dict(t=int((now - 30 * 60) * 1000), o="100"),
              dict(t=int((now - 29 * 60) * 1000), o="101")]
        self.assertAlmostEqual(mc.trend_return(cs, 102.0, now, 30), 0.02)
        self.assertIsNone(mc.trend_return([], 102.0, now, 30))
        self.assertIsNone(mc.trend_return([dict(t=int((now - 40 * 60) * 1000), o="100")], 102.0, now, 30))  # too old

    def test_tilt_sign_size_and_cap(self):
        T = 8 / 24 / 365
        f = mc.p_above(100, 100, 0.5, T)
        small = mc.trend_tilt(100, 100, 0.5, T, 0.001, f, CFG)
        self.assertGreater(small, 0)
        self.assertAlmostEqual(small, mc.p_above(100.05, 100, 0.5, T) - f)    # beta 0.5: half the move
        self.assertLess(mc.trend_tilt(100, 100, 0.5, T, -0.001, f, CFG), 0)
        self.assertEqual(mc.trend_tilt(100, 100, 0.5, T, 0.05, f, CFG), 0.03)  # capped at 3c
        self.assertEqual(mc.trend_tilt(100, 100, 0.5, T, -0.05, f, CFG), -0.03)
        self.assertEqual(mc.trend_tilt(100, 100, 0.5, T, None, f, CFG), 0.0)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def db(self):
        return sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))

    def test_tilt_only_on_group_b_and_capped(self):
        f = MultiMarketFeed()
        for und in ("SOL", "ETH", "BTC"):
            S = float(f.mid[und])
            f.candle_rows[und, "1m"] = [dict(t=int((T0 - 30 * 60) * 1000), o=str(S / 1.004), c=str(S))]   # +0.4% in 30 min
        pm.run(self.d, CFG, feed=f, now=T0, log=QUIET)
        rows = {r[0]: r[1:] for r in self.db().execute("SELECT outcome, ab_group, trend_ret, tilt, fair, fair_raw FROM marks")}
        self.assertIn(90905, rows); self.assertIn(90902, rows)
        g, ret, tilt, fair, raw = rows[90905]
        self.assertEqual(g, "B"); self.assertAlmostEqual(ret, 0.004, places=6)
        self.assertGreater(tilt, 0); self.assertLessEqual(tilt, 0.03 + 1e-12)
        self.assertAlmostEqual(fair - raw, tilt)
        g, ret, tilt, fair, raw = rows[90902]
        self.assertEqual(g, "A"); self.assertAlmostEqual(ret, 0.004, places=6)
        self.assertEqual(tilt, 0.0); self.assertEqual(fair, raw)
        for oid, (g, *_rest) in rows.items():
            self.assertEqual(g, mc.ab_group(oid, CFG))
        # a big move: the tilt stops at 3c
        shutil.rmtree(self.d); os.makedirs(self.d)
        for und in ("SOL", "ETH", "BTC"):
            S = float(f.mid[und])
            f.candle_rows[und, "1m"] = [dict(t=int((T0 - 30 * 60) * 1000), o=str(S / 1.2), c=str(S))]
        pm.run(self.d, dict(CFG, max_model_gap=1.0), feed=f, now=T0, log=QUIET)
        tilt = self.db().execute("SELECT tilt FROM marks WHERE outcome=90905").fetchone()[0]
        self.assertAlmostEqual(tilt, 0.03)
        # off: no tilt, group still recorded
        shutil.rmtree(self.d); os.makedirs(self.d)
        pm.run(self.d, dict(CFG, trend_tilt_enabled=False), feed=f, now=T0, log=QUIET)
        self.assertEqual(self.db().execute("SELECT ab_group, tilt, trend_ret FROM marks WHERE outcome=90905").fetchone(),
                         ("B", 0.0, None))

    def test_group_on_fills_and_skew_in_report(self):
        f = FakeFeed()
        r = pm.run(self.d, CFG1, feed=f, now=T0, log=QUIET)
        bid = next(q for q in r["quotes"] if q["side"] == "bid")
        f.now = T0 + 600
        f.trade_rows["#909050"] = [dict(px=str(bid["px"] - 0.01), sz="60", time=int((T0 + 300) * 1000), tid=7)]
        r = pm.run(self.d, CFG1, feed=f, now=T0 + 600, log=QUIET)
        self.assertEqual(r["fills"], 1)
        db = self.db()
        self.assertEqual(db.execute("SELECT outcome, ab_group FROM fills").fetchall(), [(90905, "B")])
        p = dict(zip(("side", "qty", "avg"), db.execute("SELECT side, qty, avg FROM positions").fetchone()))
        skew, grp = db.execute("SELECT skew, ab_group FROM run_markets WHERE outcome=90905 ORDER BY run_id DESC LIMIT 1").fetchone()
        w = db.execute("SELECT width FROM marks WHERE outcome=90905 ORDER BY run_id DESC LIMIT 1").fetchone()[0]
        self.assertAlmostEqual(skew, -0.5 * p["qty"] * p["avg"] / 5.0 * w)
        self.assertLess(skew, 0); self.assertEqual(grp, "B")
        with open(os.path.join(self.d, "reports", "latest.md")) as fh:
            rep = fh.read()
        self.assertIn("| Inventory skew | Trend A/B |", rep)
        self.assertIn(f"{skew*100:+.2f}c (holding YES)", rep)
        self.assertIn("B tilt", rep)
        self.assertIn("Trend-tilt A/B test:** on", rep)
        self.assertIn("| B trend tilt | 1 (", rep)


class ABReport(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.L = pm.Ledger(os.path.join(self.d, "hip4_paper.sqlite"))

    def tearDown(self):
        self.L.db.close()
        shutil.rmtree(self.d)

    def test_ab_section(self):
        db = self.L.db
        rows = [(1, 10, "A", 0.01), (2, 5, "A", 0.03), (3, 4, "B", -0.02), (4, 7, None, 0.5)]   # 4: before the test
        for fid, qty, g, mo in rows:
            db.execute("INSERT INTO fills(id, run_id, ts, outcome, side, px, qty, ab_group) VALUES (?,1,0,?,?,0.5,?,?)",
                       (fid, 100 + fid, "bid", qty, g))
            db.execute("INSERT INTO fill_grades(fill_id, outcome, market_type, side, sign, fill_ms, fill_px, qty) "
                       "VALUES (?,?,'crypto_daily','bid',1,0,0.5,?)", (fid, 100 + fid, qty))
            db.execute("INSERT INTO markouts(fill_id, horizon, status, markout) VALUES (?,'30m','ok',?)", (fid, mo))
        for oid, g, bm, bb in ((201, "A", 0.04, 0.05), (202, "A", 0.08, 0.07), (203, "B", 0.10, 0.09), (204, None, 0.9, 0.9)):
            db.execute("INSERT INTO calibration(outcome, market_type, expiry, hours_before, fair, book_mid, yes_settle, brier_model, "
                       "brier_book, ab_group) VALUES (?,'crypto_daily',0,1.0,0.5,0.5,1,?,?,?)", (oid, bm, bb, g))
        lines = gr.section(db, CFG)
        text = "\n".join(lines)
        self.assertIn("Trend-tilt A/B test:** on", text)
        a = next(x for x in lines if x.startswith("| A control"))
        b = next(x for x in lines if x.startswith("| B trend tilt"))
        avg_a = (10 * 0.01 + 5 * 0.03) / 15
        self.assertEqual(a, f"| A control | 2 (15) | {avg_a*100:+.2f}c (n=2) | 2 | 0.0600 | 0.0600 |")
        self.assertEqual(b, "| B trend tilt | 1 (4) | -2.00c (n=1) | 1 | 0.1000 | 0.0900 |")
        self.assertIn("OFF", "\n".join(gr.ab_section(db, dict(CFG, trend_tilt_enabled=False))))

    def test_calibration_row_takes_the_snapshot_group(self):
        db = self.L.db
        s = mc.market_spec(recurring(90905))
        db.execute("INSERT INTO markets VALUES (?,?,?,?,?)", (90905, __import__("json").dumps(s), 1.0, "", 0))
        db.execute("INSERT INTO marks(run_id, ts, outcome, S, sigma_realized, sigma_implied, sigma, fair, mid, ab_group) "
                   "VALUES (1, ?, 90905, 59.5, 0.5, 0.5, 0.5, 0.6, 0.6, 'B')", (s["expiry"] - 3600,))
        db.execute("INSERT INTO settlements(run_id, ts, outcome, yes_settle, settle_px, source) VALUES (1, ?, 90905, 1.0, 60, 'x')",
                   (s["expiry"] + 300,))
        gr.grade(self.L, None, CFG, s["expiry"] + 600, 2, QUIET)
        self.assertEqual(db.execute("SELECT ab_group, brier_model FROM calibration WHERE outcome=90905").fetchone(), ("B", (0.6 - 1) ** 2))


class Migration(unittest.TestCase):
    def test_v4_ledger_gets_the_new_columns_in_place(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "hip4_paper.sqlite")
            db = sqlite3.connect(path)
            db.executescript(OLD_SCHEMA)
            db.executescript(gr.SCHEMA.replace(", recorded_ts REAL, ab_group TEXT);", ", recorded_ts REAL);"))
            db.execute("INSERT INTO fills(run_id, ts, outcome, side, px, qty) VALUES (1, 0, 90905, 'bid', 0.5, 3)")
            db.execute("INSERT INTO calibration(outcome, market_type, expiry, fair, yes_settle) VALUES (5, 'crypto_daily', 0, 0.5, 1)")
            db.execute("INSERT INTO state VALUES ('schema_version', '4')")
            db.commit(); db.close()
            L = pm.Ledger(path)
            cols = lambda t: {r[1] for r in L.db.execute(f"PRAGMA table_info({t})")}
            self.assertIn("ab_group", cols("fills")); self.assertIn("ab_group", cols("calibration"))
            self.assertTrue({"fair_raw", "trend_ret", "tilt", "ab_group", "skew"} <= cols("marks"))
            self.assertTrue({"skew", "ab_group", "tilt"} <= cols("run_markets"))
            self.assertEqual(L.db.execute("SELECT qty, ab_group FROM fills").fetchone(), (3, None))   # history kept, no backfill
            self.assertEqual(L.db.execute("SELECT COUNT(*) FROM calibration").fetchone()[0], 1)
            self.assertEqual(L.get("schema_version"), 5)
            L.db.close()
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
