"""Offline tests: Outfox ("fox") VWAP binaries and the per-run competition filter (fake data only).

    python3 -m unittest discover -s hip4/tests -v
"""
import math
import os
import random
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
import grading as gr  # noqa: E402
from test_hip4_mm import FakeFeed, recurring  # noqa: E402

CFG = dict(mc.DEFAULT_CONFIG, headline_tripwire_enabled=False, rules_enabled=False)
T0 = datetime(2026, 12, 28, 22, 0, tzinfo=timezone.utc).timestamp()     # 23h before the 21:00 UTC fox expiry
YEAR = 365 * 86400
BOT = mc.DEFAULT_CONFIG["comp_bots"][0]


def fox(oid=91880, perp="BTC", K=48600, t="20261229-2100", pdesc="1s VWAP (size weighted; carry; 1d)", seconds=60):
    return {"outcome": oid, "name": "template:binaryPrice", "venue": "fox", "quoteToken": "USDC",
            "description": f"perp:{perp}|priceDescription:{pdesc} https://outfox.trade/explorer/?perp={perp}"
                           f"|seconds:{seconds}|threshold:{K}|time:{t}",
            "sideSpecs": [{"name": "template:Yes"}, {"name": "template:No"}]}


def pr(t_ms, side, buyer, seller, px="0.50", sz="10", tid=None):
    return dict(px=px, sz=sz, side=side, time=t_ms, tid=tid if tid is not None else t_ms, hash=f"h{t_ms}{buyer[-3:]}",
                users=[buyer, seller])


class FoxSpec(unittest.TestCase):
    def test_fox_binary_parses_as_vwap_market(self):
        s, why = mc._spec(fox())
        self.assertIsNone(why)
        self.assertEqual((s["underlying"], s["strike"], s["venue"]), ("BTC", 48600.0, "fox"))
        self.assertEqual(s["settle"], "fox_vwap"); self.assertEqual(s["avg_window_sec"], 60.0)
        self.assertTrue(s["daily"]); self.assertFalse(s["stock"])
        self.assertEqual(s["expiry"], datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc).timestamp())

    def test_second_description_variant_and_window(self):
        s = mc.market_spec(fox(91898, K=48000, pdesc="trade-second-vwap-v2 price grid", seconds=30))
        self.assertEqual(s["settle"], "fox_vwap"); self.assertEqual(s["avg_window_sec"], 30.0)

    def test_still_skipped(self):
        self.assertEqual(mc._spec(fox(), dict(CFG, fox_enabled=False))[1], "fox markets disabled")
        ext = dict(fox(), name="template:binaryPriceExternal")
        self.assertEqual(mc.market_skip_reason(ext), "type external-feed")
        other = dict(fox(), venue="skew")       # an averaged price on another venue: unchanged, skipped
        self.assertEqual(mc.market_skip_reason(other), "averaged-price settlement")
        self.assertEqual(mc._spec(fox(seconds="x"))[1], "fox: bad averaging window")

    def test_same_day_stock_and_config_exclusions(self):
        cl = mc.market_spec(fox(93036, perp="xyz:CL", K=80, t="20261229-1800"))
        self.assertTrue(cl["stock"])
        book = dict(bid=0.40, ask=0.45)
        self.assertEqual(mc.eligibility(cl, None, book, 1000, T0, CFG), "same-day stock/index/commodity strike")
        self.assertIsNone(mc.eligibility(cl, None, book, 1000, T0, CFG, held=True))      # held: always worked
        btc = mc.market_spec(fox())
        self.assertIsNone(mc.eligibility(btc, None, book, 1000, T0, CFG))
        self.assertEqual(mc.eligibility(btc, None, book, 1000, T0, dict(CFG, exclude_underlyings=["BTC"])),
                         "excluded underlying (config)")
        hype = mc.market_spec(fox(91886, perp="HYPE", K=68))
        self.assertIsNone(mc.eligibility(hype, None, book, 1000, T0, CFG))               # HYPE now on the crypto list


class FeeScale(unittest.TestCase):
    def test_fee_multipliers(self):
        self.assertEqual(mc.fee_mult(fox(), CFG), 2.0)                                     # third-party, no scale
        self.assertEqual(mc.fee_mult(dict(fox(), deployerFeeScale="1.0"), CFG), 2.0)
        self.assertEqual(mc.fee_mult(dict(fox(), deployerFeeScale="0.25"), CFG), 1.0)      # max(1, 2 x 0.25)
        self.assertEqual(mc.fee_mult(recurring(), CFG), 1.0)                               # protocol market
        self.assertEqual(mc.fee_mult(fox(), dict(CFG, third_party_fee_mult_default=1.0)), 1.0)
        self.assertEqual(mc.fee_mult(fox(), dict(CFG, fee_mult_override=3.0)), 3.0)

    def test_settlement_and_closing_fees_use_it(self):
        p = dict(outcome=1, side="YES", qty=10, avg=0.40)
        res = mc.settle_position(dict(p), 1.0, mc.fee_mult(fox(), CFG), CFG)
        self.assertAlmostEqual(res["fee"], 10 * 1.0 * CFG["taker_fee"] * 2)
        q = dict(p)
        r = mc.apply_fill(q, "ask", 0.50, 10, mc.fee_mult(fox(), CFG), CFG)
        self.assertAlmostEqual(r["fee"], 10 * 0.50 * CFG["maker_fee"] * 2)


class VwapVariance(unittest.TestCase):
    A = 60 / YEAR

    def test_formula(self):
        T = 5 * 3600 / YEAR
        self.assertAlmostEqual(mc.averaged_T(T, 60), T - 2 * self.A / 3, places=15)
        self.assertAlmostEqual(mc.averaged_T(self.A, 60), self.A / 3, places=15)          # continuous at tau = A
        t = 30 / YEAR
        self.assertAlmostEqual(mc.averaged_T(t, 60), t ** 3 / (3 * self.A ** 2), places=18)
        self.assertEqual(mc.averaged_T(T, None), T)
        self.assertEqual(mc.averaged_T(0.0, 60), 0.0)

    def test_matches_simulated_average(self):
        # Brownian paths, unit variance per second: variance of the 60 s average ending at tau = 300 s
        rnd = random.Random(7)
        tau, A, n, steps = 300, 60, 4000, 60
        xs = []
        for _ in range(n):
            w = rnd.gauss(0, math.sqrt(tau - A))
            acc = 0.0
            for _ in range(steps):
                w += rnd.gauss(0, math.sqrt(A / steps))
                acc += w
            xs.append(acc / steps)
        m = sum(xs) / n
        var = sum((x - m) ** 2 for x in xs) / (n - 1)
        want = mc.averaged_T(tau / YEAR, A) * YEAR          # tau - 2A/3 = 260 s
        self.assertAlmostEqual(want, 260.0, places=6)
        self.assertAlmostEqual(var, want, delta=want * 0.06)

    def test_effective_T_only_for_fox(self):
        now = T0
        s_fox, s_rec = mc.market_spec(fox()), mc.market_spec(recurring())
        self.assertAlmostEqual(mc.effective_T(s_fox, now), (s_fox["expiry"] - now) / YEAR - 2 * self.A / 3, places=15)
        self.assertEqual(mc.effective_T(s_rec, now), (s_rec["expiry"] - now) / YEAR)
        # less variance -> an OTM binary is (slightly) cheaper
        T = (s_fox["expiry"] - now) / YEAR
        self.assertLess(mc.p_above(48000, 48600, 0.5, mc.effective_T(s_fox, now)), mc.p_above(48000, 48600, 0.5, T))


class Competition(unittest.TestCase):
    now_ms = int(T0 * 1000)
    book = dict(bid=0.40, ask=0.45)

    def test_maker_taker_roles(self):
        t = pr(1, "B", "0xbuyer", "0xseller")
        self.assertEqual(mc.maker_of(t), ("0xseller", "A")); self.assertEqual(mc.taker_of(t), "0xbuyer")
        t = pr(1, "A", "0xbuyer", "0xseller")
        self.assertEqual(mc.maker_of(t), ("0xbuyer", "B"))
        self.assertEqual(mc.maker_of(t, yes_coin=False), ("0xbuyer", "A"))     # bought NO = sold YES

    def test_quiet_market_passes_and_scores(self):
        tr = [pr(self.now_ms - i * 60000, "B", f"0xt{i}", "0xmm") for i in range(3)]
        c = mc.competition(tr, [], self.book, 800, self.now_ms, CFG)
        self.assertIsNone(c["skip"]); self.assertEqual(c["competitors"], 0); self.assertEqual(c["takers"], 3)
        self.assertAlmostEqual(c["score"], 5.0, places=3)                     # 5c spread, full volume and takers, no rivals

    def test_tight_spread_skips(self):
        c = mc.competition([], [], dict(bid=0.40, ask=0.415), 800, self.now_ms, CFG)
        self.assertEqual(c["skip"], "competition: spread under 2c")
        self.assertIn("no two-sided", mc.competition([], [], dict(bid=None, ask=0.4), 800, self.now_ms, CFG)["skip"])

    def test_two_competitors_skip_one_passes(self):
        # 0xmm makes on both sides: on the YES coin it sells (aggressive buy), on the NO coin it sells NO = buys YES
        yes = [pr(self.now_ms - 60000, "B", "0xt1", "0xmm")]
        no = [pr(self.now_ms - 120000, "B", "0xt2", "0xmm")]
        c = mc.competition(yes, no, self.book, 800, self.now_ms, CFG)
        self.assertEqual((c["two_sided"], c["known_bots"], c["competitors"]), (1, 0, 1)); self.assertIsNone(c["skip"])
        yes.append(pr(self.now_ms - 180000, "A", BOT, "0xt3"))               # a known bot made a bid
        c = mc.competition(yes, no, self.book, 800, self.now_ms, CFG)
        self.assertEqual((c["known_bots"], c["competitors"]), (1, 2))
        self.assertEqual(c["skip"], "competition: 2+ known-bot/two-sided makers")
        self.assertLess(c["score"], 5.0)

    def test_old_prints_ignored_and_duplicates_counted_once(self):
        old = self.now_ms - int(7 * 3600 * 1000)
        tr = [pr(old, "A", BOT, "0xt"), pr(old + 1, "A", mc.DEFAULT_CONFIG["comp_bots"][1], "0xt")]
        c = mc.competition(tr, [], self.book, 800, self.now_ms, CFG)
        self.assertEqual(c["prints"], 0); self.assertIsNone(c["skip"])
        t = pr(self.now_ms, "A", BOT, "0xt")
        self.assertEqual(mc.competition([t, dict(t)], [], self.book, 800, self.now_ms, CFG)["prints"], 1)


class FoxFeed(FakeFeed):
    def __init__(self):
        super().__init__()
        self.outcomes = [fox(), fox(91898, K=48000), recurring()]
        self.vol = {"#918800": 900.0, "#918980": 900.0, "#909050": 600.0}
        self.mid = {"BTC": "48300", "SOL": "59.5"}
        self.settle_rows = {}
        self.book = {"#918800": None, "#918980": None, "#909050": dict(bid=0.60, ask=0.68)}

    def settled(self, oid):
        return self.settle_rows.get(oid)

    def set_fair_books(self):
        # put each fox book around our own fair so the 5c model-gap check passes
        for o in self.outcomes[:2]:
            s = mc.market_spec(o)
            closes = [float(c["c"]) for c in self.candles("BTC", "1h", int(T0 * 1000) - 7 * 86400000, int(T0 * 1000))]
            sig = mc.realized_vol_from_closes(closes)
            f = mc.p_above(float(self.mid["BTC"]), s["strike"], sig, mc.effective_T(s, T0))
            self.book[f"#{o['outcome']}0"] = dict(bid=round(f - 0.03, 3), ask=round(f + 0.03, 3))


class FoxEndToEnd(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_competition_picks_the_quiet_fox_market_and_flags_proxy(self):
        f = FoxFeed(); f.set_fair_books()
        now_ms = int(T0 * 1000)
        # 91898 has two rivals (a known bot + a two-sided maker); 91880 is quiet; SOL daily book is fine
        f.trade_rows["#918980"] = [pr(now_ms - 60000, "A", BOT, "0xt1"), pr(now_ms - 90000, "B", "0xt2", "0xmm")]
        f.trade_rows["#918981"] = [pr(now_ms - 95000, "B", "0xt3", "0xmm")]
        f.trade_rows["#918800"] = [pr(now_ms - 60000 * i, "B", f"0xt{i}", "0xsolo") for i in range(1, 4)]
        f.trade_rows["BTC"] = [dict(px="48310", sz="0.5", time=now_ms - 5000, side="B", tid=1),
                               dict(px="48290", sz="0.5", time=now_ms - 3000, side="A", tid=2)]
        cfg = dict(CFG, max_markets=1)
        r = pm.run(self.d, cfg, feed=f, now=T0, log=lambda *a: None)
        self.assertEqual(r["markets"], [91880])                        # higher score than SOL (6c vs 8c spread x fewer takers)
        self.assertIn("competition: 2+ known-bot/two-sided makers", r["skips"])
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        src, gap, mt, teff, fm = db.execute("SELECT ref_source, ref_gap, market_type, T_eff, fee_mult FROM marks WHERE outcome=91880").fetchone()
        self.assertTrue(src.startswith("proxy")); self.assertEqual(mt, "crypto_fox_vwap"); self.assertEqual(fm, 2.0)
        self.assertAlmostEqual(gap, 48300 / 48300 - 1, places=9)       # equal-size prints at +-10 around the mid
        self.assertAlmostEqual(teff, (mc.market_spec(fox())["expiry"] - T0) / YEAR - 40 / YEAR, places=12)
        with open(os.path.join(self.d, "reports", "latest.md")) as fh:
            rep = fh.read()
        db.close()
        self.assertIn("reference **proxy", rep); self.assertIn("Competition filter", rep)
        self.assertIn("fox 60s VWAP", rep); self.assertIn("crypto daily (fox VWAP)", rep)

    def test_settlement_onchain_then_proxy(self):
        s = mc.market_spec(fox())
        f = FoxFeed()
        f.settle_rows[91880] = {"settleFraction": "1.0", "details": "template"}
        y, px, src = pm.settle_yes(f, s, s["expiry"] + 600)
        self.assertEqual(y, 1.0); self.assertIn("settledOutcome", src); self.assertNotIn("proxy", src)
        f.settle_rows = {}
        exp_ms = int(s["expiry"] * 1000)
        f.candle_rows["BTC", "1m"] = [dict(t=exp_ms - 60000, o="48590", h="48620", l="48580", c="48610"),
                                      dict(t=exp_ms, o="48700", h="48700", l="48700", c="48700")]
        self.assertEqual(pm.settle_yes(f, s, s["expiry"] + 60)[0], None)        # wait 5 min for the proxy
        y, px, src = pm.settle_yes(f, s, s["expiry"] + 600)
        self.assertAlmostEqual(px, (48590 + 48620 + 48580 + 48610) / 4)          # 48600 -> at the strike: YES
        self.assertEqual(y, 1.0); self.assertTrue(src.startswith("proxy"))
        f.candle_rows["BTC", "1m"][0].update(h="48600", c="48590")
        self.assertEqual(pm.settle_yes(f, s, s["expiry"] + 600)[0], 0.0)

    def test_market_type_label(self):
        self.assertEqual(gr.market_type(mc.market_spec(fox())), "crypto_fox_vwap")
        self.assertEqual(gr.TYPE_LABELS["crypto_fox_vwap"], "crypto daily (fox VWAP)")
        self.assertIn("crypto_fox_vwap", gr.TYPES)
        self.assertEqual(gr.market_type(mc.market_spec(recurring())), "crypto_daily")
        lp = gr.learned({"width_mult": {"crypto_daily": 1.5}}, CFG, "crypto_fox_vwap")
        self.assertEqual(gr.learned({"width_mult": {"crypto_daily": 1.5}}, CFG, "crypto_daily")["width_mult"], 1.5)
        self.assertEqual(lp["width_mult"], 1.0)                                  # its own tuning gate


if __name__ == "__main__":
    unittest.main()
