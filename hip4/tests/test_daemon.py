"""Offline tests for the nonstop daemon (hip4/daemon.py): mocked websocket messages, fake REST, no network.

    python3 -m unittest discover -s hip4/tests -v
"""
import json
import os
import shutil
import signal
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import daemon as dm  # noqa: E402
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402
from wsclient import WebSocket  # noqa: E402
from test_hip4_mm import FakeFeed, T0, recurring  # noqa: E402
from test_fox_competition import FoxFeed, fox  # noqa: E402

QUIET = lambda *a: None  # noqa: E731


def dcfg(**kw):
    c = dm.daemon_config()
    c.update(headline_tripwire_enabled=False, max_markets=1)
    c.update(kw)
    return c


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeWS:
    """Stands in for WSManager: records subscriptions; tests push messages through Daemon.on_text."""

    def __init__(self):
        self.subs, self.started, self.stopped = set(), False, False

    def set_subs(self, subs):
        self.subs = set(subs)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def status(self):
        return dict(connected=True, subs=len(self.subs), reconnects=0)


class FakePusher:
    def __init__(self):
        self.calls, self.last = [], None

    def maybe_push(self, wait=False):
        self.calls.append(wait)
        return "skipped"

    def token(self):
        return ""


def rest_from(f):
    """A fake info API (paper_mm.post replacement) backed by a test FakeFeed."""
    def rest(body):
        t = body["type"]
        if t == "outcomeMeta":
            return f.meta()
        if t == "spotMetaAndAssetCtxs":
            return f.ctx()
        if t == "allMids":
            return {} if body.get("dex") else f.mids()
        if t == "l2Book":
            b = f.books([body["coin"]])[body["coin"]]
            if not b:
                return None
            return {"coin": body["coin"], "time": int(f.now * 1000),
                    "levels": [[{"px": str(b["bid"]), "sz": "100", "n": 1}], [{"px": str(b["ask"]), "sz": "100", "n": 1}]]}
        if t == "recentTrades":
            return f.trades(body["coin"])
        if t == "candleSnapshot":
            r = body["req"]
            return f.candles(r["coin"], r["interval"], r["startTime"], r["endTime"])
        if t == "settledOutcome":
            return getattr(f, "settled", lambda o: None)(body["outcome"])
        return None
    return rest


def book_msg(coin, bid, ask, t_ms):
    return json.dumps({"channel": "l2Book", "data": {"coin": coin, "time": t_ms, "levels": [
        [{"px": str(bid), "sz": "50", "n": 1}], [{"px": str(ask), "sz": "50", "n": 1}]]}})


def trades_msg(rows):
    return json.dumps({"channel": "trades", "data": rows})


def trade(coin, px, sz, t_ms, tid, side="A"):
    return {"coin": coin, "side": side, "px": str(px), "sz": str(sz), "time": t_ms, "hash": f"0x{tid}", "tid": tid,
            "users": ["0xbuyer", "0xseller"]}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.logs = []

    def tearDown(self):
        shutil.rmtree(self.d)

    def daemon(self, f, cfg=None, clock=None, run_fn=None, pusher=None):
        clock = clock or Clock(T0)
        return dm.Daemon(self.d, cfg or dcfg(), repo_dir=os.path.dirname(os.path.dirname(HERE)), ws=FakeWS(),
                         rest=rest_from(f), clock=clock, run_fn=run_fn, pusher=pusher or FakePusher(),
                         log=self.logs.append, fixed_clock=True)


class RepriceThrottle(Base):
    def test_book_moves_reprice_at_most_every_2s(self):
        calls = []

        def run_fn(data_dir, cfg, **kw):
            calls.append((clk.t, kw["light"], kw["only"]))
            return dict(markets=[90905], persisted=False, fills=0, quotes=[], equity=30.0, status="OK")

        clk = Clock(T0)
        d = self.daemon(FakeFeed(), clock=clk, run_fn=run_fn)
        d.watch = {90905: {"underlying": "SOL"}}
        d.selected = {90905}
        d.next_select = d.next_report = d.next_health = T0 + 10 ** 6       # no selection / health in this test
        ms = int(T0 * 1000)
        # the top changes every 100 ms for 10 s
        for i in range(100):
            clk.t = T0 + i * 0.1
            d.on_text(book_msg("#909050", round(0.50 + 0.001 * (i % 7), 3), 0.60, ms + i * 100))
            d.step()
        light = [c for c in calls if c[1]]
        self.assertGreaterEqual(len(light), 4)
        self.assertLessEqual(len(light), 6)                       # 10 s / 2 s (+ the first one)
        gaps = [b[0] - a[0] for a, b in zip(light, light[1:])]
        self.assertTrue(all(g >= 2.0 - 1e-9 for g in gaps), gaps)
        self.assertTrue(all(c[2] == {90905} for c in light))      # light ticks work only the selected market

    def test_what_counts_as_a_move(self):
        calls = []
        d = self.daemon(FakeFeed(), run_fn=lambda *a, **k: calls.append(1) or dict(markets=[], persisted=False))
        d.watch = {90905: {"underlying": "SOL"}}
        d.last_top[90905] = (0.5, 0.6)
        d.last_mid["SOL"] = 59.5
        d.on_text(book_msg("#909050", 0.5, 0.6, 1))               # same top: nothing to do
        d.on_text(book_msg("SOL", 59.50, 59.502, 1))              # perp mid +0.17 bp < 2 bp
        d.on_text(book_msg("#123450", 0.1, 0.9, 1))               # a market we do not work
        self.assertEqual(d.dirty, set())
        d.on_text(book_msg("SOL", 59.52, 59.53, 1))               # +4 bp: reprice
        self.assertEqual(d.dirty, {90905})
        d.dirty.clear()
        d.on_text(trades_msg([trade("#909051", 0.4, 5, 1, 99)]))  # a print on the NO coin: check fills
        self.assertEqual(d.dirty, {90905})


class LiveFills(Base):
    def test_fill_from_a_live_print_the_rest_api_would_have_missed(self):
        f = FakeFeed()
        clk = Clock(T0)
        d = self.daemon(f, clock=clk)
        d.next_health = T0 + 10 ** 6
        self.assertEqual(d.step(), "select")                         # first pass: selection tick with reports
        self.assertEqual(d.selected, {90905})
        self.assertIn(("trades", "#909050"), d.ws.subs)
        self.assertIn(("l2Book", "SOL"), d.ws.subs)
        self.assertTrue(os.path.exists(os.path.join(self.d, "reports", "latest.md")))
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        bid = db.execute("SELECT px, qty, placed_ms FROM orders WHERE status='open' AND side='bid'").fetchone()
        self.assertIsNotNone(bid)
        runs0 = db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        # 1) a light tick that changes nothing is rolled back: no new run row
        clk.t = T0 + 1
        f.now = clk.t
        d.tick(select=False)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], runs0)
        # 2) 15 prints stream in: the first goes through our bid, 14 later ones only touch it. REST recentTrades
        #    would show the last 10 only; the stream keeps all of them.
        t1 = bid[2] + 500
        rows = [trade("#909050", round(bid[0] - 0.01, 3), 40, t1, 1001)]
        rows += [trade("#909050", bid[0], 1, t1 + 100 * i, 1001 + i) for i in range(1, 15)]
        d.on_text(trades_msg(rows))
        self.assertEqual(d.due(clk.t + 0.5), set())                  # throttled: < 2 s since the last tick
        clk.t = T0 + 3
        f.now = clk.t
        self.assertEqual(d.step(), "light")
        fill = db.execute("SELECT side, px, qty, trade_tid FROM fills").fetchone()
        self.assertEqual(fill, ("bid", bid[0], min(20, bid[1]), "1001"))
        self.assertEqual(db.execute("SELECT side FROM positions").fetchone(), ("YES",))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], runs0 + 1)   # saved: it filled
        # 3) the same prints again (e.g. after a reconnect snapshot) never fill twice
        d.on_text(trades_msg(rows))
        clk.t = T0 + 6
        f.now = clk.t
        d.tick(select=False)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 1)
        db.close()


class FoxExpiryRule(Base):
    def test_min_hours(self):
        s_fox, s_rec = mc.market_spec(fox()), mc.market_spec(recurring())
        batch, daemon = dict(mc.DEFAULT_CONFIG), dm.daemon_config()
        self.assertEqual(mc.min_hours_to_expiry(s_fox, batch), 4.0)
        self.assertEqual(mc.min_hours_to_expiry(s_fox, daemon), 1.0)
        self.assertEqual(mc.min_hours_to_expiry(s_rec, batch), 6.0)
        self.assertEqual(mc.min_hours_to_expiry(s_rec, daemon), 6.0)            # others keep 6h
        book = dict(bid=0.40, ask=0.45)
        at = lambda s, h: s["expiry"] - h * 3600  # noqa: E731
        self.assertEqual(mc.eligibility(s_fox, None, book, 1000, at(s_fox, 2), batch), "under 4h to expiry")
        self.assertIsNone(mc.eligibility(s_fox, None, book, 1000, at(s_fox, 2), daemon))
        self.assertEqual(mc.eligibility(s_fox, None, book, 1000, at(s_fox, 0.9), daemon), "under 1h to expiry")
        self.assertEqual(mc.eligibility(s_rec, None, book, 1000, at(s_rec, 5), daemon), "under 6h to expiry")
        self.assertIsNone(mc.eligibility(s_fox, None, book, 1000, at(s_fox, 0.9), daemon, held=True))
        self.assertEqual(daemon["exit_guard_expiry_min"], 30)                    # exit guard still off < 30 min

    def fox_run(self, cfg, hours):
        f = FoxFeed()
        f.outcomes = [fox()]
        s = mc.market_spec(fox())
        now = s["expiry"] - hours * 3600
        f.now = now
        closes = [float(c["c"]) for c in f.candles("BTC", "1h", int(now * 1000) - 7 * 86400000, int(now * 1000))]
        fair = mc.p_above(48300, s["strike"], mc.realized_vol_from_closes(closes), mc.effective_T(s, now))
        f.book["#918800"] = dict(bid=round(fair - 0.03, 3), ask=round(fair + 0.03, 3))
        d = tempfile.mkdtemp()
        try:
            return pm.run(d, dict(cfg, headline_tripwire_enabled=False, rules_enabled=False, comp_enabled=False),
                          feed=f, now=now, log=QUIET)
        finally:
            shutil.rmtree(d)

    def test_fox_quoted_at_2h_in_daemon_mode_only(self):
        r = self.fox_run(dm.daemon_config(), 2.0)
        self.assertEqual(r["markets"], [91880]); self.assertTrue(r["new_quotes"])
        r = self.fox_run(dict(mc.DEFAULT_CONFIG), 2.0)
        self.assertEqual(r["markets"], []); self.assertIn("under 4h to expiry", r["skips"])

    def test_no_opening_quotes_under_1h(self):
        # even with a looser entry rule and a later cutoff, the last hour gets no opening quotes
        cfg = dict(dm.daemon_config(), min_hours_to_expiry_fox=0.25, cancel_before_daily_min=10)
        r = self.fox_run(cfg, 0.75)
        self.assertEqual(r["markets"], []); self.assertIn("fox: last hour, no opening quotes", r["skips"])
        r = self.fox_run(cfg, 1.5)
        self.assertEqual(r["markets"], [91880])


class Push(Base):
    def test_skipped_quietly_without_token(self):
        ran, logs = [], []
        p = dm.Pusher(self.d, self.d, logs.append, env={"PATH": "/usr/bin"}, runner=lambda *a, **k: ran.append(a))
        self.assertEqual(p.maybe_push(), "skipped")
        self.assertEqual(ran, [])
        self.assertEqual(len(logs), 1); self.assertIn("GITHUB_TOKEN not set", logs[0])
        self.assertFalse(os.path.exists(os.path.join(self.d, ".push")))

    def test_with_token_never_logs_it(self):
        tok = "ghp_SECRETsecret123"
        seen, logs = {}, []
        db = sqlite3.connect(os.path.join(self.d, "hip4_paper.sqlite"))
        db.execute("CREATE TABLE t(x)"); db.commit(); db.close()
        os.makedirs(os.path.join(self.d, "reports"), exist_ok=True)
        with open(os.path.join(self.d, "reports", "latest.md"), "w") as fh:
            fh.write("x")

        class R:
            returncode = 0
            stdout = f"saved hip4-data @ abc (attempt 1) token={tok}"
            stderr = ""

        def runner(cmd, **kw):
            seen.update(cmd=cmd, env=kw["env"], cwd=kw["cwd"])
            return R()
        p = dm.Pusher("/repo", self.d, logs.append, env={"GITHUB_TOKEN": tok, "PATH": "/usr/bin"}, runner=runner)
        self.assertEqual(p.maybe_push(wait=True), "started")
        self.assertEqual(seen["cmd"][-2:], ["save", os.path.join(self.d, ".push")])
        self.assertNotIn("GITHUB_TOKEN", seen["env"])
        self.assertEqual(seen["env"]["RUNNER_TEMP"], os.path.join(self.d, ".state"))
        self.assertTrue(seen["env"]["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic "))
        self.assertTrue(os.path.exists(os.path.join(self.d, ".push", "hip4_paper.sqlite")))
        self.assertTrue(os.path.exists(os.path.join(self.d, ".push", "reports", "latest.md")))
        self.assertTrue(logs and all(tok not in line for line in logs))
        self.assertIn("push ok", logs[-1])


class Shutdown(Base):
    def test_sigterm_stops_cleanly(self):
        old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
        try:
            ticks = []
            pusher = FakePusher()
            d = self.daemon(FakeFeed(), clock=time.time, pusher=pusher,
                            run_fn=lambda *a, **k: ticks.append(k["light"]) or dict(markets=[], persisted=True, fills=0))
            d.fixed_clock = False
            threading.Timer(0.4, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
            t0 = time.time()
            rc = d.run_forever(idle=0.05)
            self.assertEqual(rc, 0)
            self.assertLess(time.time() - t0, 5)
            self.assertTrue(d.ws.started and d.ws.stopped)
            self.assertEqual(ticks[:1], [False])                       # the selection tick ran
            self.assertIn(True, pusher.calls)                          # last push attempted (waits for it)
            self.assertTrue(any("SIGTERM" in s for s in self.logs))
            self.assertEqual(self.logs[-1], "stopped cleanly")
        finally:
            signal.signal(signal.SIGTERM, old[0]); signal.signal(signal.SIGINT, old[1])


class Handover(unittest.TestCase):
    def test_batch_disabled_flag(self):
        self.assertFalse(pm.batch_disabled({}, env={}))
        self.assertTrue(pm.batch_disabled({}, env={"HIP4_BATCH_DISABLED": "true"}))
        self.assertTrue(pm.batch_disabled({}, env={"HIP4_BATCH_DISABLED": "1"}))
        self.assertFalse(pm.batch_disabled({}, env={"HIP4_BATCH_DISABLED": ""}))
        self.assertTrue(pm.batch_disabled({"batch_disabled": True}, env={}))

    def test_cli_paths_are_checked(self):
        self.assertEqual(dm.checked_path("/var/lib/hip4", "data dir"), "/var/lib/hip4")
        with self.assertRaises(SystemExit):
            dm.checked_path("/usr/bin", "data dir")
        with self.assertRaises(SystemExit):
            dm.checked_path("/var/lib/../../usr", "data dir")
        with self.assertRaises(SystemExit):
            dm.checked_path("/etc/hip4.txt", "config", ".json")
        self.assertEqual(dm.checked_path("/etc/hip4.json", "config", ".json"), "/etc/hip4.json")


class WebSocketFrames(unittest.TestCase):
    def test_fragmented_text_ping_and_masking(self):
        a, b = socket.socketpair()
        try:
            ws = WebSocket("ws://x")
            ws.sock, ws.closed = a, False
            # server -> client: ping, then "hello " (no FIN) + continuation "world" (FIN); servers do not mask
            b.sendall(struct.pack("!BB", 0x89, 2) + b"hi" + struct.pack("!BB", 0x01, 6) + b"hello "
                      + struct.pack("!BB", 0x80, 5) + b"world")
            self.assertEqual(ws.recv(timeout=2), "hello world")
            pong = b.recv(64)
            self.assertEqual(pong[0], 0x8A); self.assertTrue(pong[1] & 0x80)       # masked pong
            mask = pong[2:6]
            self.assertEqual(bytes(x ^ mask[i % 4] for i, x in enumerate(pong[6:8])), b"hi")
            ws.send('{"method":"ping"}')
            fr = b.recv(256)
            n = fr[1] & 0x7F
            m = fr[2:6]
            self.assertEqual(bytes(x ^ m[i % 4] for i, x in enumerate(fr[6:6 + n])), b'{"method":"ping"}')
            long = WebSocket.frame(0x1, b"x" * 70000, mask=b"\0\0\0\0")
            self.assertEqual(long[1], 0x80 | 127); self.assertEqual(struct.unpack("!Q", long[2:10])[0], 70000)
        finally:
            a.close(); b.close()


if __name__ == "__main__":
    unittest.main()
