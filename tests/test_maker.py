#!/usr/bin/env python3
"""Offline tests for the maker (limit-order) strategy: maker.py, the scanner/ci maker paths, maker fees."""

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hl_info import hip3_maker_bps, select_hl_maker_bps
from maker import (
    ASK_OPEN, BID_CLOSE, CLOSED, COVERED_UNSOLD, HEDGED, SHORT_UNHEDGED,
    MakerBook, MakerConfig, MakerIO, book_delta_usd, check_fill, fair_value, needs_requote,
    price_tick, quote_price, round_trip_pnl, round_to_tick, run_maker_cycle,
)

T0 = datetime(2026, 12, 29, 15, 7, tzinfo=timezone.utc)   # Tue 10:07 ET, regular session
OPEN = datetime(2026, 12, 29, 14, 30, tzinfo=timezone.utc)
CLOSE = datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc)
SESSION = {"session": "regular", "calendarOk": True, "opensAtUtc": OPEN.isoformat(), "closesAtUtc": CLOSE.isoformat()}
CFG = MakerConfig()
COIN = "xyz:NVDA"


def ms(dt):
    return int(dt.timestamp() * 1000)


def candle(start, o, h, lo, c):
    t = ms(start)
    return {"t": t, "T": t + 59_999, "o": o, "h": h, "l": lo, "c": c}


def flat_candles(end, px, n=30):
    return [candle(end - timedelta(minutes=n - i), px, px, px, px) for i in range(n)]


def hl(oracle=141.50, mark=141.52, growth=True):
    return {COIN: {"coin": COIN, "oraclePx": oracle, "markPx": mark, "szDecimals": 3,
                   "hlMakerBps": 0.3 if growth else 3.0, "hlTakerBps": 0.9 if growth else 9.0, "maxLeverage": 20}}


def route(buy=141.60, net=0.02, **kw):
    r = {"ticker": "NVDA", "symbol": "NVDAx", "chain": "solana", "address": "Xsc9", "decimals": 8,
         "hlCoin": COIN, "executable": True, "buyPx": buy, "buyPxRaw": buy * 1.0028, "multiplier": 1.0028,
         "rawQty": 1000.0 / (buy * 1.0028), "qty": 1000.0 / buy, "sizeUsd": 1000.0, "gasUsd": 0.2,
         "netEntryPct": net, "hlShortVwap": 141.49, "hlFeeBps": 0.9, "quoteSource": "jupiter_lite", "skipReason": None}
    r.update(kw)
    return r


class FakeIO:
    def __init__(self):
        self.window = {}        # coin -> candles returned for any window (filtered by time)
        self.buy_px_raw = 141.62 * 1.0028
        self.sell_px_raw = 141.80 * 1.0028
        self.buy_ok = True
        self.sell_ok = True
        self.cover = 141.60
        self.rates = []
        self.blocks = []
        self.derisk_on = False
        self.calls = []

    def io(self):
        def candles(coin, a, b):
            self.calls.append((coin, a, b))
            return [c for c in self.window.get(coin, []) if c["t"] >= a - 60_000 and c["T"] <= b + 60_000]

        def buy(obj, size):
            if not self.buy_ok:
                return None
            return {"effectivePx": self.buy_px_raw, "qty": size / self.buy_px_raw, "gasUsd": 0.2, "quoteSource": "jup"}

        def sell(p, raw):
            if not self.sell_ok:
                return None
            return {"effectivePx": self.sell_px_raw, "sizeUsd": raw * self.sell_px_raw, "gasUsd": 0.2}

        return MakerIO(candles=candles, buy_quote=buy, sell_quote=sell, cover_px=lambda c, q: self.cover,
                       funding=lambda c, a, b: list(self.rates), entry_blocks=lambda r: list(self.blocks),
                       derisk=lambda t: self.derisk_on)


def new_book():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, position_id INTEGER, ticker TEXT, "
                 "event_type TEXT, detail TEXT)")
    return MakerBook(conn)


class TestFeesAndTicks(unittest.TestCase):
    def test_hip3_maker_fee(self):
        self.assertAlmostEqual(hip3_maker_bps(True, 1.0), 0.3)
        self.assertAlmostEqual(hip3_maker_bps(False, 1.0), 3.0)
        self.assertEqual(select_hl_maker_bps({"growthMode": "enabled", "deployerFeeScale": "1.0"}), (0.3, "growth"))
        self.assertEqual(select_hl_maker_bps({"deployerFeeScale": "1.0"}), (3.0, "standard"))
        self.assertEqual(select_hl_maker_bps(None), (3.0, "default"))

    def test_price_tick(self):
        self.assertAlmostEqual(price_tick(141.54, 3), 0.01)
        self.assertAlmostEqual(price_tick(27925.0, 4), 1.0)
        self.assertAlmostEqual(price_tick(1.067, 1), 0.0001)
        self.assertAlmostEqual(price_tick(12.7, 2), 0.001)
        self.assertAlmostEqual(price_tick(1346.4, 4), 0.1)

    def test_rounding_and_quote_price(self):
        self.assertAlmostEqual(round_to_tick(100.123, 0.01, up=True), 100.13)
        self.assertAlmostEqual(round_to_tick(100.127, 0.01, up=False), 100.12)
        ask = quote_price(100.0, ASK_OPEN, CFG, 0.01, 60)
        bid = quote_price(100.0, BID_CLOSE, CFG, 0.01, 60)
        self.assertAlmostEqual(ask, 100.20)
        self.assertAlmostEqual(bid, 99.80)
        self.assertAlmostEqual(quote_price(100.0, ASK_OPEN, CFG, 0.01, 10), 100.25)   # opening extra spread
        self.assertTrue(needs_requote(100.0, 100.03, CFG))
        self.assertFalse(needs_requote(100.0, 100.01, CFG))


class TestFairValue(unittest.TestCase):
    def test_ok_uses_oracle(self):
        f, why, st = fair_value(hl()[COIN], flat_candles(T0, 141.5), ms(T0), None, CFG)
        self.assertEqual((f, why), (141.50, None))
        self.assertEqual(st["oracle"], 141.50)

    def test_stale_trades(self):
        f, why, _ = fair_value(hl()[COIN], flat_candles(T0 - timedelta(minutes=10), 141.5), ms(T0), None, CFG)
        self.assertIsNone(f)
        self.assertEqual(why, "STALE_PERP_TRADES")

    def test_mark_and_trade_gaps(self):
        self.assertEqual(fair_value(hl(mark=142.5)[COIN], flat_candles(T0, 141.5), ms(T0), None, CFG)[1], "MARK_ORACLE_GAP")
        self.assertEqual(fair_value(hl()[COIN], flat_candles(T0, 143.0), ms(T0), None, CFG)[1], "TRADE_ORACLE_GAP")
        self.assertEqual(fair_value({"oraclePx": 0}, flat_candles(T0, 1), ms(T0), None, CFG)[1], "NO_ORACLE")

    def test_frozen_oracle_is_stale(self):
        prev = {"oracle": 141.50, "lastTrade": 141.30}
        self.assertEqual(fair_value(hl()[COIN], flat_candles(T0, 141.5), ms(T0), prev, CFG)[1], "STALE_ORACLE")
        prev_small = {"oracle": 141.50, "lastTrade": 141.49}
        self.assertIsNone(fair_value(hl()[COIN], flat_candles(T0, 141.5), ms(T0), prev_small, CFG)[1])


class TestFillModel(unittest.TestCase):
    def test_touch_is_not_a_fill_through_by_a_tick_is(self):
        post = T0
        cs = [candle(T0 + timedelta(minutes=1), 100, 100.20, 100, 100.1)]
        self.assertIsNone(check_fill(ASK_OPEN, 100.20, 0.01, cs, ms(post), ms(post + timedelta(minutes=15))))
        cs = [candle(T0 + timedelta(minutes=1), 100, 100.21, 100, 100.1)]
        self.assertEqual(check_fill(ASK_OPEN, 100.20, 0.01, cs, ms(post), ms(post + timedelta(minutes=15))),
                         ms(T0 + timedelta(minutes=1)) + 59_999)
        cs = [candle(T0 + timedelta(minutes=2), 100, 100, 99.79, 99.9)]
        self.assertIsNotNone(check_fill(BID_CLOSE, 99.80, 0.01, cs, ms(post), ms(post + timedelta(minutes=15))))
        cs = [candle(T0 + timedelta(minutes=2), 100, 100, 99.80, 99.9)]
        self.assertIsNone(check_fill(BID_CLOSE, 99.80, 0.01, cs, ms(post), ms(post + timedelta(minutes=15))))

    def test_candles_before_post_or_after_window_ignored(self):
        cs = [candle(T0 - timedelta(minutes=1), 100, 101, 100, 100),          # started before the quote
              candle(T0 + timedelta(minutes=16), 100, 101, 100, 100)]         # ends after the window
        self.assertIsNone(check_fill(ASK_OPEN, 100.20, 0.01, cs, ms(T0), ms(T0 + timedelta(minutes=15))))


class TestDeltaAndPnl(unittest.TestCase):
    def test_book_delta(self):
        ps = [{"hl_coin": "A", "status": SHORT_UNHEDGED, "short_qty": 10, "short_px": 100, "hedge_shares": None},
              {"hl_coin": "B", "status": HEDGED, "short_qty": 5, "short_px": 50, "hedge_shares": 5.1},
              {"hl_coin": "C", "status": COVERED_UNSOLD, "short_qty": 2, "short_px": 10, "hedge_shares": 2}]
        self.assertAlmostEqual(book_delta_usd(ps, {"A": 100, "B": 50, "C": 10}), -1000 + 5 + 20)

    def test_round_trip_parts(self):
        p = {"short_qty": 10, "short_px": 100.2, "cover_px": 99.9, "sell_usd": 1001.0, "hedge_cost_usd": 1000.5,
             "short_fee_usd": 0.03, "cover_fee_usd": 0.03, "hedge_gas_usd": 0.2, "sell_gas_usd": 0.2, "funding_usd": 0.01}
        r = round_trip_pnl(p)
        self.assertAlmostEqual(r["perp"], 3.0)
        self.assertAlmostEqual(r["token"], 0.5)
        self.assertAlmostEqual(r["net"], 3.0 + 0.5 - 0.06 - 0.4 + 0.01)


class TestCycle(unittest.TestCase):
    def setUp(self):
        self.book = new_book()
        self.f = FakeIO()
        self.f.window[COIN] = flat_candles(T0, 141.5)

    def run_at(self, now, routes=None, session=SESSION, hl_data=None, cfg=CFG):
        return run_maker_cycle(self.book, now=now, cfg=cfg, hl_by_coin=hl_data or hl(), routes=routes or [route()],
                               session=session, io=self.f.io())

    def test_full_round_trip(self):
        p1 = self.run_at(T0)
        self.assertEqual(p1["quoting"], "on")
        orders = self.book.resting_orders()
        self.assertEqual(len(orders), 1)
        ask = orders[0]
        self.assertEqual(ask["side"], ASK_OPEN)
        self.assertAlmostEqual(ask["price"], 141.79)          # 141.50 * 1.002 = 141.783 -> up to the tick
        # price trades THROUGH the ask before the next run
        t1 = T0 + timedelta(minutes=15)
        self.f.window[COIN] = flat_candles(T0, 141.5) + [candle(T0 + timedelta(minutes=5), 141.7, 141.81, 141.6, 141.75)] \
            + flat_candles(t1, 141.70, 9)
        p2 = self.run_at(t1, hl_data=hl(oracle=141.70, mark=141.71))
        self.assertEqual(p2["filled"], [f"{COIN} ask"])
        self.assertEqual(p2["hedged"], [COIN])
        pos = self.book.open_positions()[0]
        self.assertEqual(pos["status"], HEDGED)
        self.assertAlmostEqual(pos["short_px"], 141.79)
        self.assertAlmostEqual(pos["hedge_px"], 141.62, places=6)    # next run's executable price, per share
        self.assertAlmostEqual(pos["short_fee_usd"], pos["short_qty"] * 141.79 * 0.3 / 10_000)
        self.assertAlmostEqual(pos["fair_at_hedge"], 141.70)
        bids = [o for o in self.book.resting_orders() if o["side"] == BID_CLOSE]
        self.assertEqual(len(bids), 1)
        self.assertAlmostEqual(bids[0]["price"], 141.41)       # 141.70 * 0.998 = 141.4166 -> down to the tick
        # the bid is traded through, the token is sold at the following run
        t2 = t1 + timedelta(minutes=15)
        self.f.window[COIN] = flat_candles(t1, 141.70) + [candle(t1 + timedelta(minutes=3), 141.5, 141.5, 141.40, 141.45)] \
            + flat_candles(t2, 141.45, 10)
        p3 = self.run_at(t2, hl_data=hl(oracle=141.45, mark=141.45))
        self.assertEqual(p3["filled"], [f"{COIN} bid"])
        self.assertEqual(len(p3["closed"]), 1)
        rows = self.book._rows("SELECT * FROM maker_positions")
        self.assertEqual(rows[0]["status"], CLOSED)
        self.assertEqual(rows[0]["exit_reason"], "ROUND_TRIP")
        q = rows[0]["short_qty"]
        exp = q * (141.79 - 141.41) + (rows[0]["sell_usd"] - rows[0]["hedge_cost_usd"]) \
            - rows[0]["short_fee_usd"] - rows[0]["cover_fee_usd"] - 0.4
        self.assertAlmostEqual(rows[0]["realized_pnl_usd"], exp, places=6)
        rep = self.book.report(t2, 7500.0)
        self.assertEqual(rep["roundTrips"], 1)
        self.assertEqual(rep["asksFilled"], 1)
        self.assertEqual(rep["bidsFilled"], 1)
        self.assertAlmostEqual(rep["totals"]["net"], exp, places=4)
        self.assertAlmostEqual(rep["adverseSelectionPct"], (141.70 / 141.79 - 1) * 100, places=4)

    def test_unfilled_ask_expires_and_requotes(self):
        self.run_at(T0)
        t1 = T0 + timedelta(minutes=15)
        self.f.window[COIN] = flat_candles(t1, 141.5, 40)
        p = self.run_at(t1)
        self.assertEqual(p["filled"], [])
        st = self.book._rows("SELECT status FROM maker_orders ORDER BY id")
        self.assertEqual([r["status"] for r in st], ["EXPIRED", "RESTING"])

    def test_no_quotes_outside_regular_session_but_hedge_still_happens(self):
        self.run_at(T0)
        t1 = T0 + timedelta(minutes=15)
        self.f.window[COIN] = flat_candles(T0, 141.5) + [candle(T0 + timedelta(minutes=5), 141.7, 141.9, 141.6, 141.75)] \
            + flat_candles(t1, 141.70, 9)
        p = self.run_at(t1, session={"session": "extended_overnight", "calendarOk": True}, hl_data=hl(oracle=141.70, mark=141.7))
        self.assertEqual(p["hedged"], [COIN])
        self.assertTrue(p["quoting"].startswith("off"))
        self.assertEqual([o for o in self.book.resting_orders()], [])

    def test_quote_window_capped_at_close(self):
        near = CLOSE - timedelta(minutes=8)
        self.f.window[COIN] = flat_candles(near, 141.5)
        self.run_at(near)
        o = self.book.resting_orders()[0]
        self.assertEqual(o["window_end"], CLOSE.isoformat())

    def test_hedge_unavailable_twice_covers_as_taker_and_kills(self):
        self.run_at(T0)
        t1 = T0 + timedelta(minutes=15)
        self.f.window[COIN] = flat_candles(T0, 141.5) + [candle(T0 + timedelta(minutes=5), 141.7, 141.9, 141.6, 141.75)] \
            + flat_candles(t1, 141.70, 9)
        self.f.buy_ok = False
        p = self.run_at(t1, hl_data=hl(oracle=141.70, mark=141.7))
        self.assertEqual(self.book.open_positions()[0]["status"], SHORT_UNHEDGED)
        self.assertIsNone(p["kill"])
        t2 = t1 + timedelta(minutes=15)
        self.f.window[COIN] = flat_candles(t2, 141.70, 40)
        p = self.run_at(t2, hl_data=hl(oracle=141.70, mark=141.7))
        self.assertEqual(p["kill"], "HEDGE_UNAVAILABLE")
        rows = self.book._rows("SELECT * FROM maker_positions")
        self.assertEqual(rows[0]["exit_reason"], "HEDGE_UNAVAILABLE_TAKER_COVER")
        self.assertFalse(any(o["side"] == ASK_OPEN and o["status"] == "RESTING"
                             for o in self.book._rows("SELECT * FROM maker_orders WHERE id > 1")))

    def test_max_delta_blocks_new_asks(self):
        cfg = MakerConfig(max_delta_usd=500.0)
        p = self.run_at(T0, cfg=cfg)
        self.assertEqual(p["blocks"], {"MAX_DELTA_PENDING": 1})
        self.assertEqual(self.book.resting_orders(), [])

    def test_limits_markets_and_total(self):
        routes = [route(hlCoin=f"xyz:C{i}", address=f"a{i}") for i in range(4)]
        data = {}
        for i in range(4):
            d = dict(hl()[COIN]); d["coin"] = f"xyz:C{i}"; data[f"xyz:C{i}"] = d
            self.f.window[f"xyz:C{i}"] = flat_candles(T0, 141.5)
        p = self.run_at(T0, routes=routes, hl_data=data, cfg=MakerConfig(max_markets=2, max_delta_usd=10_000))
        self.assertEqual(len(p["posted"]), 2)
        self.assertEqual(p["blocks"], {"MAX_MARKETS": 2})
        self.book.conn.execute("DELETE FROM maker_orders")
        p = self.run_at(T0, routes=routes, hl_data=data, cfg=MakerConfig(max_total_usd=3000, max_delta_usd=10_000))
        self.assertEqual(len(p["posted"]), 3)
        self.assertEqual(p["blocks"], {"MAX_TOTAL": 1})

    def test_guards_block_quotes(self):
        p = self.run_at(T0, routes=[route(buy=143.5)])                      # token 1.4% over fair
        self.assertEqual(p["blocks"], {"TOKEN_FAIR_GAP": 1})
        self.f.blocks = ["EARNINGS_BLACKOUT"]
        p = self.run_at(T0)
        self.assertEqual(p["blocks"], {"EARNINGS_BLACKOUT": 1})
        self.f.blocks = ["AWAIT_CONFIRMATION"]                             # 2-run confirmation does not apply to quotes
        p = self.run_at(T0)
        self.assertEqual(len(p["posted"]), 1)
        self.book.conn.execute("DELETE FROM maker_orders")
        self.f.blocks = []
        self.f.window[COIN] = flat_candles(T0 - timedelta(minutes=20), 141.5)   # stale HL trades
        p = self.run_at(T0)
        self.assertEqual(p["blocks"], {"STALE_PERP_TRADES": 1})

    def test_take_on_big_gap(self):
        p = self.run_at(T0, routes=[route(net=0.40)])
        self.assertEqual(p["taken"], [COIN])
        pos = self.book.open_positions()[0]
        self.assertEqual((pos["status"], pos["entry_kind"]), (HEDGED, "taker"))
        self.assertAlmostEqual(pos["short_px"], 141.49)
        self.assertAlmostEqual(pos["hedge_px"], 141.60)
        # the same run already rests nothing new for this coin; next run posts its closing bid
        self.f.window[COIN] = flat_candles(T0 + timedelta(minutes=15), 141.5)
        p = self.run_at(T0 + timedelta(minutes=15))
        self.assertTrue(any("bid" in x for x in p["posted"]))

    def test_unresolved_fill_freezes_coin(self):
        self.run_at(T0)
        t1 = T0 + timedelta(minutes=15)
        real = self.f.io

        def io_without_window():
            io = real()
            base = io.candles
            io.candles = lambda c, a, b: [] if b - a < 29 * 60_000 else base(c, a, b)
            return io
        self.f.io = io_without_window
        self.f.window[COIN] = flat_candles(t1, 141.5, 40)
        p = self.run_at(t1)
        st = self.book._rows("SELECT status FROM maker_orders ORDER BY id")
        self.assertEqual(st[0]["status"], "UNRESOLVED")
        self.assertEqual(p["blocks"], {"FILL_UNRESOLVED": 1})

    def test_funding_accrues_on_open_short(self):
        self.run_at(T0, routes=[route(net=0.40)])
        self.f.rates = [0.0001, 0.0001]
        self.f.window[COIN] = flat_candles(T0 + timedelta(hours=2), 141.5)
        self.run_at(T0 + timedelta(hours=2))
        pos = self.book.open_positions()[0]
        self.assertAlmostEqual(pos["funding_usd"], 0.0002 * pos["short_qty"] * 141.50, places=6)

    def test_earnings_derisk_closes_as_taker(self):
        self.run_at(T0, routes=[route(net=0.40)])
        self.f.derisk_on = True
        self.f.window[COIN] = flat_candles(T0 + timedelta(minutes=15), 141.5)
        p = self.run_at(T0 + timedelta(minutes=15))
        rows = self.book._rows("SELECT * FROM maker_positions")
        self.assertEqual(rows[0]["exit_reason"], "EARNINGS_DERISK")
        self.assertEqual(rows[0]["status"], CLOSED)
        self.assertTrue(p["closed"])


class TestScannerAndReports(unittest.TestCase):
    def test_default_strategy_is_maker_and_flags_parse(self):
        import scanner
        src = Path(scanner.__file__).read_text(encoding="utf-8")
        self.assertIn('choices=["maker", "carry", "gap"], default="maker"', src)
        from types import SimpleNamespace
        cfg = scanner.maker_config_from_args(SimpleNamespace(
            maker_offset=0.12, maker_take_net=0.4, maker_size_usd=500, maker_max_markets=3, maker_max_total_usd=1500,
            maker_max_delta_usd=1000, maker_quote_ttl_min=15, maker_max_hold_hours=48, leverage=3))
        self.assertEqual((cfg.offset_pct, cfg.size_usd, cfg.max_markets, cfg.leverage), (0.12, 500, 3, 3.0))

    def test_workflow_runs_maker_and_keeps_cron(self):
        wf = (Path(__file__).resolve().parent.parent / ".github/workflows/paper-trade.yml").read_text(encoding="utf-8")
        self.assertIn("--strategy maker", wf)
        self.assertIn('cron: "7,22,37,51 * * * *"', wf)

    def test_paper_run_reports_maker_book(self):
        from ci.paper_run import ledger_summary, write_reports
        from paper_trader import PaperTrader

        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "paper_trades.db"
            pt = PaperTrader(db_path=db)
            book = MakerBook(pt.conn)
            f = FakeIO()
            f.window[COIN] = flat_candles(T0, 141.5)
            run_maker_cycle(book, now=T0, cfg=CFG, hl_by_coin=hl(), routes=[route(net=0.40)], session=SESSION, io=f.io())
            book.set_meta("maker_capital_usd", "7500")
            pt.conn.commit()
            pt.close()
            led = ledger_summary(db, T0 - timedelta(minutes=1))
            self.assertEqual(led["maker"]["openCount"], 1)
            scan = {"quoted": 1, "eligible": 1, "executable": 1, "nonExecutable": 0, "hlBookFailures": 0, "fallbacks": 0,
                    "best": None, "top": [], "regime": "regular", "session": {}, "riskStats": {}, "entryStats": {},
                    "multipliers": {}, "multiplierChanges": {}, "carryTop": [], "hlMarkets": 1, "pools": 1,
                    "excludedReasons": {}, "makerPlan": {"quoting": "on", "offsetPct": 0.2, "deltaUsd": 0.0,
                                                          "taken": [COIN], "posted": [], "blocks": {"MAX_TOTAL": 1}},
                    "strategy": "maker"}
            row = write_reports(Path(d), T0, True, "", 5.0, scan, led, 0.15, "test")
            latest = (Path(d) / "reports" / "latest.md").read_text(encoding="utf-8")
            self.assertIn("## Maker book", latest)
            self.assertIn("strategy **maker**", latest)
            self.assertIn("MAX_TOTAL 1", latest)
            self.assertIn("| maker |", row)


if __name__ == "__main__":
    unittest.main()
