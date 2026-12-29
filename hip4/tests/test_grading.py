"""Offline tests for self-grading and gated auto-tuning (hip4/grading.py). Fake data only, no network.

    python3 -m unittest discover -s hip4/tests -v
"""
import json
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
sys.path.insert(0, HERE)
import grading as gr  # noqa: E402
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402
from test_hip4_mm import CFG, CFG1, OLD_SCHEMA, T0, FakeFeed, recurring, stock  # noqa: E402

Q = lambda *a, **k: None


class Pure(unittest.TestCase):
    def test_markout_sign(self):
        self.assertAlmostEqual(gr.markout(gr.side_sign("bid"), 0.60, 0.65), 0.05)    # bought YES, mid up: +
        self.assertAlmostEqual(gr.markout(gr.side_sign("bid"), 0.60, 0.52), -0.08)
        self.assertAlmostEqual(gr.markout(gr.side_sign("ask"), 0.60, 0.65), -0.05)   # sold YES, mid up: -
        self.assertAlmostEqual(gr.markout(gr.side_sign("ask"), 0.60, 0.0), 0.60)     # settled NO
        self.assertIsNone(gr.markout(1, 0.6, None))

    def test_brier_and_log_loss(self):
        self.assertAlmostEqual(gr.brier(0.8, 1), 0.04)
        self.assertAlmostEqual(gr.brier(0.8, 0), 0.64)
        self.assertAlmostEqual(gr.log_loss(0.8, 1), -math.log(0.8))
        self.assertAlmostEqual(gr.log_loss(0.0, 1, 1e-3), -math.log(1e-3))          # clipped, finite
        self.assertAlmostEqual(gr.log_loss(1.0, 0, 1e-3), -math.log(1e-3))

    def test_market_type(self):
        self.assertEqual(gr.market_type(mc.market_spec(recurring())), "crypto_daily")
        self.assertEqual(gr.market_type(mc.market_spec(stock())), "stock_index")
        btc = mc.market_spec(stock(perp="BTC", K=49000, t="20261229-2100", venue="out"))
        self.assertEqual(gr.market_type(btc), "crypto_binary")

    def test_pick_snapshot(self):
        t, tol = 1000.0, 300.0
        snaps = [(800.0, 0.5, 0.51), (1250.0, 0.6, 0.61)]
        self.assertEqual(gr.pick_snapshot([(800.0, 0.5, 0.5)], t, tol, 1100), ("pending", None))   # could still get closer
        self.assertEqual(gr.pick_snapshot(snaps, t, tol, 1250)[1][0], 800.0)                       # closest of the two
        self.assertEqual(gr.pick_snapshot([(800.0, 0.5, 0.5)], t, tol, 1300)[0], "ok")             # window closed
        self.assertEqual(gr.pick_snapshot([(600.0, 0.5, 0.5), (1000.0, None, 0.5)], t, tol, 1400), ("none", None))  # too far / no mid

    def test_pick_candle_skips_no_trade_candles(self):
        cs = [dict(t=990_000, c="0.70", n=0), dict(t=900_000, c="0.66", n=3), dict(t=1_500_000, c="0.9", n=5)]
        self.assertEqual(gr.pick_candle(cs, 1000.0, 300.0), (0.66, 900.0))
        self.assertIsNone(gr.pick_candle([dict(t=990_000, c="0.7", n=0)], 1000.0, 300.0))

    def test_width_gate_bounds_and_margins(self):
        c = CFG
        self.assertEqual(gr.width_decision(1.0, -0.05, 29, c), (1.0, None))          # gate: < 30 fills
        new, why = gr.width_decision(1.0, -0.05, 30, c)
        self.assertAlmostEqual(new, 1.1); self.assertIn("widen", why)
        self.assertEqual(gr.width_decision(1.0, -0.004, 50, c), (1.0, None))         # inside the -0.5c margin
        self.assertEqual(gr.width_decision(1.0, 0.009, 50, c), (1.0, None))          # not comfortably positive
        new, why = gr.width_decision(1.0, 0.02, 50, c)
        self.assertAlmostEqual(new, 0.9); self.assertIn("tighten", why)
        self.assertEqual(gr.width_decision(2.0, -0.05, 50, c), (2.0, None))          # at the cap
        self.assertEqual(gr.width_decision(0.8, 0.05, 50, c), (0.8, None))           # at the floor
        self.assertAlmostEqual(gr.width_decision(1.95, -0.05, 50, c)[0], 2.0)        # clamped, step <= 0.1
        big = dict(c, learn_width_step=0.5)
        self.assertAlmostEqual(gr.width_decision(1.0, -0.05, 50, big)[0], 1.5)       # step is configurable

    def test_vol_gate_direction_bounds(self):
        c = CFG
        self.assertEqual(gr.vol_decision(0.5, 0.10, 0.20, 19, c), (0.5, None))        # gate: < 20 settlements
        self.assertAlmostEqual(gr.vol_decision(0.5, 0.10, 0.20, 20, c)[0], 0.55)      # realized better -> more realized
        self.assertAlmostEqual(gr.vol_decision(0.5, 0.20, 0.10, 20, c)[0], 0.45)      # implied better -> less realized
        self.assertEqual(gr.vol_decision(0.5, 0.100, 0.101, 20, c), (0.5, None))      # inside the Brier margin
        self.assertEqual(gr.vol_decision(0.7, 0.1, 0.2, 20, c), (0.7, None))
        self.assertEqual(gr.vol_decision(0.3, 0.2, 0.1, 20, c), (0.3, None))
        self.assertAlmostEqual(gr.vol_decision(0.68, 0.1, 0.2, 20, c)[0], 0.7)

    def test_learned_defaults_and_master_flag(self):
        st = dict(width_mult={"crypto_daily": 1.4}, vol_w={"crypto_daily": 0.35})
        self.assertEqual(gr.learned(st, CFG, "crypto_daily"), dict(width_mult=1.4, vol_w=0.35, active=True))
        self.assertEqual(gr.learned(st, CFG, "stock_index"), dict(width_mult=1.0, vol_w=0.5, active=True))
        off = gr.learned(st, dict(CFG, learning_enabled=False), "crypto_daily")
        self.assertEqual((off["width_mult"], off["vol_w"], off["active"]), (1.0, 0.5, False))
        self.assertEqual(gr.learned(dict(width_mult={"crypto_daily": 9}), CFG, "crypto_daily")["width_mult"], 2.0)  # stored junk clamped


class _L:
    """Minimal ledger for tuning tests."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(pm.SCHEMA)
        gr.ensure_schema(self.db)
        self.s = {}

    def get(self, k, d=None):
        return self.s.get(k, d)

    def put(self, k, v):
        self.s[k] = json.loads(json.dumps(v))


def seed_fills(L, n, mo30, mtype="crypto_daily", start=0):
    for i in range(start, start + n):
        L.db.execute("INSERT INTO fill_grades(fill_id, outcome, market_type, side, sign, fill_ms, fill_px, qty) VALUES (?,?,?,?,?,?,?,?)",
                     (i, 1, mtype, "bid", 1, i * 1000, 0.5, 2))
        L.db.execute("INSERT INTO markouts(fill_id, horizon, status, markout) VALUES (?, '30m', 'ok', ?)", (i, mo30))


def seed_cal(L, n, fr, fi, y=1.0, mtype="crypto_daily"):
    for i in range(n):
        L.db.execute("INSERT INTO calibration(outcome, market_type, expiry, fair, book_mid, fair_realized, fair_implied, yes_settle) "
                     "VALUES (?,?,?,?,?,?,?,?)", (1000 + i, mtype, i, 0.6, 0.6, fr, fi, y))


class Tuning(unittest.TestCase):
    DAY = datetime(2026, 12, 29, 12, tzinfo=timezone.utc).timestamp()

    def test_off_below_gate(self):
        L = _L(); seed_fills(L, 29, -0.05); seed_cal(L, 19, 0.9, 0.5)
        evs = []
        self.assertEqual(gr.tune(L, CFG, self.DAY, 1, lambda k, **kw: evs.append(k)), [])
        self.assertEqual(L.db.execute("SELECT COUNT(*) FROM tuning_changes").fetchone()[0], 0)
        self.assertEqual(gr.learned(L.get("learning"), CFG, "crypto_daily")["width_mult"], 1.0)

    def test_one_step_per_day_logged_and_bounded(self):
        L = _L(); seed_fills(L, 30, -0.05)
        evs = []
        log = lambda k, **kw: evs.append((k, kw))
        ch = gr.tune(L, CFG, self.DAY, 1, log)
        self.assertEqual([(c["param"], c["old"], c["new"]) for c in ch], [("width_mult", 1.0, 1.1)])
        self.assertEqual(gr.tune(L, CFG, self.DAY + 600, 2, log), [])                 # same UTC day: no second step
        self.assertEqual(evs[0][0], "tuning_change"); self.assertIn("widen", evs[0][1]["reason"])
        row = L.db.execute("SELECT market_type, param, old, new, n, reason FROM tuning_changes").fetchone()
        self.assertEqual(row[:5], ("crypto_daily", "width_mult", 1.0, 1.1, 30)); self.assertIn("-5.00c", row[5])
        for d in range(1, 15):                                                         # 14 more days of bad markouts
            gr.tune(L, CFG, self.DAY + d * 86400, 10 + d, log)
        self.assertAlmostEqual(gr.learned(L.get("learning"), CFG, "crypto_daily")["width_mult"], 2.0)   # capped
        steps = [n - o for o, n in L.db.execute("SELECT old, new FROM tuning_changes")]
        self.assertEqual(len(steps), 10)
        self.assertTrue(all(0 < s <= 0.1 + 1e-9 for s in steps))
        self.assertEqual(L.db.execute("SELECT COUNT(DISTINCT day) FROM tuning_changes").fetchone()[0], 10)

    def test_tighten_and_floor(self):
        L = _L(); seed_fills(L, 40, 0.03)
        for d in range(5):
            gr.tune(L, CFG, self.DAY + d * 86400, d, Q)
        self.assertAlmostEqual(gr.learned(L.get("learning"), CFG, "crypto_daily")["width_mult"], 0.8)

    def test_per_type_independent(self):
        L = _L(); seed_fills(L, 30, -0.05, "stock_index"); seed_fills(L, 10, -0.05, "crypto_daily", start=100)
        gr.tune(L, CFG, self.DAY, 1, Q)
        st = L.get("learning")
        self.assertAlmostEqual(gr.learned(st, CFG, "stock_index")["width_mult"], 1.1)
        self.assertAlmostEqual(gr.learned(st, CFG, "crypto_daily")["width_mult"], 1.0)

    def test_vol_blend_moves_toward_better_brier(self):
        L = _L(); seed_cal(L, 20, fr=0.9, fi=0.6)                       # realized-only fair closer to the outcome
        ch = gr.tune(L, CFG, self.DAY, 1, Q)
        self.assertEqual([(c["param"], c["new"]) for c in ch], [("vol_w", 0.55)])
        for d in range(1, 10):
            gr.tune(L, CFG, self.DAY + d * 86400, d, Q)
        self.assertAlmostEqual(gr.learned(L.get("learning"), CFG, "crypto_daily")["vol_w"], 0.7)
        L2 = _L(); seed_cal(L2, 25, fr=0.5, fi=0.95)
        for d in range(10):
            gr.tune(L2, CFG, self.DAY + d * 86400, d, Q)
        self.assertAlmostEqual(gr.learned(L2.get("learning"), CFG, "crypto_daily")["vol_w"], 0.3)

    def test_thresholds_configurable(self):
        L = _L(); seed_fills(L, 5, -0.05)
        ch = gr.tune(L, dict(CFG, learn_min_fills=5), self.DAY, 1, Q)
        self.assertEqual(len(ch), 1)


# ---------------------------------------------------------------- end to end
class EndToEndGrading(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.db = None

    def tearDown(self):
        shutil.rmtree(self.d)

    def run_at(self, f, t, cfg=CFG1):
        f.now = t
        return pm.run(self.d, cfg, feed=f, now=t, log=Q)

    def q(self, sql, *a):
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        try:
            return db.execute(sql, a).fetchall()
        finally:
            db.close()

    def test_markouts_snapshot_missing_candle_settle_and_calibration(self):
        f = FakeFeed()
        r = self.run_at(f, T0)
        bid = next(q for q in r["quotes"] if q["side"] == "bid")
        f.trade_rows["#909050"] = [dict(px=str(bid["px"] - 0.01), sz="60", time=int((T0 + 300) * 1000), tid=7)]
        r = self.run_at(f, T0 + 600)
        self.assertEqual(r["fills"], 1)
        fill_t = T0 + 300                                   # markouts are timed from the print that filled us
        self.assertEqual(self.q("SELECT horizon, status FROM markouts ORDER BY horizon"),
                         [("10m", "pending"), ("30m", "pending"), ("60m", "pending"), ("settle", "pending")])
        # +10 min (T0+900): a run snapshot exactly at the target
        f.book["#909050"] = dict(bid=0.62, ask=0.70)
        self.run_at(f, fill_t + 600)
        st, ref, mo, src = self.q("SELECT status, ref_px, markout, source FROM markouts WHERE horizon='10m'")[0]
        self.assertEqual((st, src), ("ok", "run snapshot"))
        self.assertAlmostEqual(ref, 0.66); self.assertAlmostEqual(mo, 0.66 - bid["px"])
        fair_mo = self.q("SELECT markout_fair, fair FROM markouts WHERE horizon='10m'")[0]
        self.assertAlmostEqual(fair_mo[0], fair_mo[1] - bid["px"])
        # +30 min (T0+2100): the run there is stale (no snapshot), the next run is ~12 min after it and no candle -> missing
        f.book_age_ms = 10 * 60 * 1000
        self.run_at(f, fill_t + 1800)
        f.book_age_ms = 0
        f.book["#909050"] = dict(bid=0.56, ask=0.62)
        self.run_at(f, fill_t + 2500)
        self.assertEqual(self.q("SELECT status FROM markouts WHERE horizon='30m'")[0][0], "missing")
        # +60 min (T0+3900): no snapshot within 15 min, but the outcome coin traded at T0+3840 -> candle close
        f.book_age_ms = 10 * 60 * 1000
        tgt = fill_t + 3600
        f.candle_rows["#909050", "1m"] = [dict(t=int((tgt - 60) * 1000), c="0.71", n=2),
                                          dict(t=int((tgt - 10) * 1000), c="0.99", n=0)]       # no-trade candle ignored
        self.run_at(f, tgt)
        self.run_at(f, tgt + 1000)
        st, ref, mo, src = self.q("SELECT status, ref_px, markout, source FROM markouts WHERE horizon='60m'")[0]
        self.assertEqual(st, "ok"); self.assertIn("candle", src)
        self.assertAlmostEqual(ref, 0.71); self.assertAlmostEqual(mo, 0.71 - bid["px"])
        # settlement: YES wins -> settle markout = 1 - bid; calibration from the last snapshot before expiry
        f.book_age_ms = 0
        exp = mc.market_spec(recurring())["expiry"]
        f.outcomes = [o for o in f.outcomes if o["outcome"] != 90905]
        f.candle_rows["SOL", "1m"] = [dict(t=int(exp * 1000), o="60.0", c="60.1")]
        self.run_at(f, exp + 600)
        st, ref, mo = self.q("SELECT status, ref_px, markout FROM markouts WHERE horizon='settle'")[0]
        self.assertEqual(st, "ok"); self.assertEqual(ref, 1.0); self.assertAlmostEqual(mo, 1 - bid["px"])
        last = self.q("SELECT ts, fair, mid FROM marks WHERE outcome=90905 AND mid IS NOT NULL ORDER BY ts DESC LIMIT 1")[0]
        cal = self.q("SELECT mark_ts, fair, book_mid, yes_settle, brier_model, brier_book, ll_model, ll_book FROM calibration WHERE outcome=90905")[0]
        self.assertEqual(cal[:4], (last[0], last[1], last[2], 1.0))
        self.assertAlmostEqual(cal[4], (1 - last[1]) ** 2); self.assertAlmostEqual(cal[5], (1 - last[2]) ** 2)
        self.assertAlmostEqual(cal[6], -math.log(last[1])); self.assertAlmostEqual(cal[7], -math.log(last[2]))
        # reports carry the section
        with open(os.path.join(self.d, "reports", "latest.md")) as fh:
            latest = fh.read()
        self.assertIn("## Self-grading", latest)
        self.assertIn("Model Brier", latest); self.assertIn("crypto daily", latest)
        self.assertIn("0/30", latest); self.assertIn("1/20", latest)        # gate progress (the 30m markout was missing)
        day = datetime.fromtimestamp(T0, timezone.utc).strftime("%Y-%m-%d")
        with open(os.path.join(self.d, "reports", f"{day}.md")) as fh:
            self.assertIn("## Self-grading", fh.read())
        with open(os.path.join(self.d, "events.jsonl")) as fh:
            kinds = [json.loads(x)["kind"] for x in fh]
        self.assertIn("self_grading", kinds); self.assertNotIn("grading_error", kinds)

    def test_learned_width_and_vol_are_applied_to_quotes(self):
        f = FakeFeed()
        os.makedirs(self.d, exist_ok=True)
        L = pm.Ledger(os.path.join(self.d, "hip4_paper.sqlite"))
        L.put("learning", dict(width_mult={"crypto_daily": 1.5}, vol_w={"crypto_daily": 0.3}))
        L.db.commit(); L.db.close()
        self.run_at(f, T0)
        wm, vw, w, sig, sr, si = self.q("SELECT width_mult, vol_w, width, sigma, sigma_realized, sigma_implied FROM marks WHERE outcome=90905")[0]
        self.assertEqual((wm, vw), (1.5, 0.3))
        self.assertAlmostEqual(sig, 0.3 * sr + 0.7 * si)
        # same market with learning off: default width and blend
        d2 = tempfile.mkdtemp()
        try:
            L = pm.Ledger(os.path.join(d2, "hip4_paper.sqlite"))
            L.put("learning", dict(width_mult={"crypto_daily": 1.5}, vol_w={"crypto_daily": 0.3})); L.db.commit(); L.db.close()
            f2 = FakeFeed()
            pm.run(d2, dict(CFG1, learning_enabled=False), feed=f2, now=T0, log=Q)
            db = sqlite3.connect(os.path.join(d2, "hip4_paper.sqlite"))
            wm2, vw2, w2, sig2 = db.execute("SELECT width_mult, vol_w, width, sigma FROM marks WHERE outcome=90905").fetchone()
            db.close()
            self.assertEqual((wm2, vw2), (1.0, 0.5))
            self.assertAlmostEqual(sig2, 0.5 * sr + 0.5 * si)
            self.assertGreater(w, w2)
        finally:
            shutil.rmtree(d2)

    def test_grading_error_never_breaks_the_run(self):
        f = FakeFeed()
        orig = gr.grade
        gr.grade = lambda *a, **k: 1 / 0
        try:
            r = self.run_at(f, T0)
        finally:
            gr.grade = orig
        self.assertEqual(r["status"], "OK")
        with open(os.path.join(self.d, "events.jsonl")) as fh:
            self.assertIn("grading_error", fh.read())


V2_EXTRA = """
ALTER TABLE runs ADD COLUMN markets TEXT;
ALTER TABLE runs ADD COLUMN quotes_kept INT;
ALTER TABLE orders ADD COLUMN kept_runs INT DEFAULT 0;
ALTER TABLE orders ADD COLUMN last_run_id INT;
CREATE TABLE run_markets(run_id INT, ts REAL, outcome INT, name TEXT, state TEXT, fair REAL,
  book_bid REAL, book_ask REAL, quotes TEXT, position TEXT, exposure REAL, reserved REAL, note TEXT);
"""


class MigrationV2(unittest.TestCase):
    """The hip4-data ledger as of 2026-12-29 10:13 UTC (schema v2, 72 runs, 7 fills on #91871, no settlements):
    it must gain the grading tables and columns, keep its history, and grade the fills it already holds."""

    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_v2_ledger_migrates_and_backfills_grades(self):
        o = stock(91871, "xyz:XYZ100", 27911, "20261229-2100", venue="out")
        spec = mc.market_spec(o)
        now = datetime(2026, 12, 29, 10, 23, tzinfo=timezone.utc).timestamp()
        fill_ms = int((now - 3 * 3600) * 1000)
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        db.executescript(OLD_SCHEMA + V2_EXTRA)
        for k, v in dict(cash="15.6866832", peak_equity="31.2606832", pause_until="0", realized="0.1746432",
                         fees="0.0053568", capital_usd="30.0", schema_version="2").items():
            db.execute("INSERT INTO state VALUES (?,?)", (k, v))
        db.execute("INSERT INTO markets VALUES (?,?,?,?,?)", (91871, json.dumps(spec), 2.0, o["description"], now - 36000))
        db.execute("INSERT INTO positions VALUES (91871, 'NO', 25, 0.5797)")
        db.execute("INSERT INTO fills(run_id, ts, outcome, order_id, side, px, qty, trade_tid, trade_px, trade_time, fee, realized, reduced, opened)"
                   " VALUES (23, ?, 91871, 44, 'ask', 0.457, 7, '1', 0.47, ?, 0, 0, 0, 7)", (fill_ms / 1000 + 400, fill_ms))
        db.execute("INSERT INTO fills(run_id, ts, outcome, order_id, side, px, qty, trade_tid, trade_px, trade_time, fee, realized, reduced, opened)"
                   " VALUES (23, ?, 91871, 44, 'bid', 0.442, 4, '2', 0.4399, ?, 0.0018, 0.058, 4, 0)", (fill_ms / 1000 + 400, fill_ms))
        for i, mid in enumerate([0.46, 0.466, 0.50, 0.527, 0.53, 0.5328, 0.52]):     # run snapshots every 10 min
            ts = fill_ms / 1000 + 600 * i
            db.execute("INSERT INTO marks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (i, ts, 91871, 27900, 0.15, 0.25, 0.2, mid + 0.01, mid - 0.04, mid + 0.05, mid - 0.01, mid + 0.01, mid, 0.04, 2.0))
        for i in range(72):
            db.execute("INSERT INTO runs(run_id, ts, status, equity) VALUES (?, ?, 'OK', 30.5)", (i + 1, now - 72 * 600 + i * 600))
        db.commit(); db.close()

        L = pm.Ledger(os.path.join(self.d, "hip4_paper.sqlite"))                 # migration on open
        self.assertEqual(L.get("schema_version"), 3)
        cols = {x[1] for x in L.db.execute("PRAGMA table_info(marks)")}
        self.assertTrue({"width_mult", "vol_w", "market_type"} <= cols)
        tables = {x[0] for x in L.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"fill_grades", "markouts", "market_outcomes", "calibration", "tuning_changes"} <= tables)
        self.assertEqual(L.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 72)
        res = gr.grade(L, None, CFG, now, 73, Q)
        L.db.commit()
        self.assertEqual(res["new_fills"], 2)
        rows = dict(((r[0], r[1]), r[2:]) for r in L.db.execute("SELECT g.side, m.horizon, m.status, m.ref_px, m.markout "
                                                                  "FROM markouts m JOIN fill_grades g USING(fill_id)"))
        self.assertEqual(rows["ask", "10m"][0], "ok"); self.assertAlmostEqual(rows["ask", "10m"][1], 0.466)
        self.assertAlmostEqual(rows["ask", "30m"][2], 0.457 - 0.527)
        self.assertAlmostEqual(rows["bid", "60m"][2], 0.52 - 0.442)
        self.assertEqual(rows["ask", "settle"][0], "pending")                     # expires 21:00 UTC
        self.assertEqual(L.db.execute("SELECT market_type FROM fill_grades LIMIT 1").fetchone()[0], "stock_index")
        self.assertEqual(L.positions()[91871]["qty"], 25)                          # state untouched
        self.assertAlmostEqual(L.get("cash"), 15.6866832)
        # a second pass does not double-grade
        self.assertEqual(gr.grade(L, None, CFG, now + 600, 74, Q)["new_fills"], 0)
        self.assertEqual(L.db.execute("SELECT COUNT(*) FROM markouts").fetchone()[0], 8)
        L.db.close()


if __name__ == "__main__":
    unittest.main()
