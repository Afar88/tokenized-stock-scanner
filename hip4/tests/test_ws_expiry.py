"""Offline tests: expired outcome coins leave the websocket, and the websocket manager backs off and quarantines
a subscription that makes Hyperliquid close the socket (mocked connection, fake clock, no network).

    python3 -m unittest discover -s hip4/tests -v
"""
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
import daemon as dm  # noqa: E402
from wsclient import WSClosed  # noqa: E402
from test_daemon import FakeWS, FakePusher, Clock, dcfg, book_msg  # noqa: E402

T0 = 1_767_045_600.0          # 2025-12-29 22:00 UTC (any fixed time works)
GOLD, BTC = 91995, 92001       # GOLD expires at T0, BTC an hour later


def spec(oid, und, expiry):
    return {"outcome": oid, "underlying": und, "expiry": expiry, "strike": 1.0, "settle": "perp"}


def write_ledger(path, held):
    """Minimal ledger with the tables Daemon.ledger_view reads: held = {oid: spec}."""
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE positions (outcome INTEGER, qty REAL)")
    db.execute("CREATE TABLE orders (outcome INTEGER, status TEXT)")
    db.execute("CREATE TABLE markets (outcome INTEGER, spec TEXT)")
    for oid, s in held.items():
        db.execute("INSERT INTO positions VALUES (?, 1)", (oid,))
        db.execute("INSERT INTO markets VALUES (?, ?)", (oid, json.dumps(s)))
    db.commit(); db.close()


def coins(subs):
    return {c for _, c in subs}


class ExpiredCoins(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.logs, self.rest_calls = [], []
        self.clock = Clock(T0 - 120)
        write_ledger(os.path.join(self.d, dm.LEDGER), {GOLD: spec(GOLD, "xyz:GOLD", T0), BTC: spec(BTC, "BTC", T0 + 3600)})

        def rest(body):
            self.rest_calls.append(body)
            return None                                   # like the HTTP 500 Hyperliquid gave for #919950

        def run_fn(data_dir, cfg, **kw):
            return dict(markets=[], persisted=True, fills=0, quotes=[], equity=30.0, status="OK")

        self.daemon = dm.Daemon(self.d, dcfg(), repo_dir=self.d, ws=FakeWS(), rest=rest, clock=self.clock,
                                run_fn=run_fn, pusher=FakePusher(), log=self.logs.append, fixed_clock=True)

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_expired_coin_removed_at_expiry_without_waiting_for_selection(self):
        d = self.daemon
        d.step()                                          # selection tick: both markets held -> both streamed
        self.assertIn("#919950", coins(d.ws.subs))
        self.assertIn(("l2Book", "xyz:GOLD"), d.ws.subs)
        d.on_text(book_msg("#919950", 0.4, 0.42, int(T0 * 1000)))
        self.clock.t = T0 + 1                             # expiry passes; next selection is 5 min away
        self.assertGreater(d.next_select, self.clock.t)
        d.step()
        self.assertEqual(coins(d.ws.subs) & {"#919950", "#919951", "xyz:GOLD"}, set())
        self.assertIn("#920010", coins(d.ws.subs))        # the live market keeps streaming
        self.assertIsNone(d.state.book("#919950"))        # its live state is dropped too
        self.assertEqual(d.expired, {GOLD})
        self.assertTrue(any("market #91995 expired" in s for s in self.logs))

    def test_no_resubscribe_after_expiry_while_still_held(self):
        d = self.daemon
        self.clock.t = T0 + 1
        d.step()                                          # selection tick after expiry, position not settled yet
        self.assertIn(GOLD, d.watch)                      # still tracked for settlement
        for _ in range(3):
            self.clock.t += 301
            d.step()                                      # selection ticks re-read the ledger every time
            self.assertNotIn("#919950", coins(d.ws.subs))
        # a GOLD print or book after expiry never marks it for a reprice
        d.on_events([("trade", "#919950"), ("book", "#919950")])
        self.assertNotIn(GOLD, d.dirty)
        # and its book is never re-read over REST (HTTP 500 after expiry)
        self.rest_calls.clear()
        d.feed.books(["#919950"])
        self.assertEqual([b for b in self.rest_calls if b.get("type") == "l2Book"], [])

    def test_settled_market_forgotten(self):
        d = self.daemon
        self.clock.t = T0 + 1
        d.step()
        write_ledger_path = os.path.join(self.d, dm.LEDGER)
        os.remove(write_ledger_path)
        write_ledger(write_ledger_path, {BTC: spec(BTC, "BTC", T0 + 3600)})   # GOLD settled
        self.clock.t += 301
        d.step()
        self.assertNotIn(GOLD, d.watch)
        self.assertEqual(d.expired, set())
        self.assertNotIn("#919950", coins(d.ws.subs))

    def test_health_line_reports_quarantine(self):
        d = self.daemon
        d.ws.status = lambda: dict(connected=True, subs=8, reconnects=3, quarantined=2)
        d.health()
        self.assertIn("quarantined=2", self.logs[-1])


# ---------------------------------------------------------------- WSManager with a mocked connection
class FakeTime:
    def __init__(self, t=T0):
        self.t = t
        self.waits = []

    def __call__(self):
        return self.t


class FakeConn:
    """A server that closes the socket right after it is subscribed to a poisoned coin."""

    def __init__(self, server):
        self.server, self.sent, self.closing, self.open = server, [], False, True
        server.conns.append(self)

    def send(self, text):
        if not self.open:
            raise WSClosed("not connected")
        m = json.loads(text)
        self.sent.append(m)
        sub = m.get("subscription") or {}
        if m.get("method") == "subscribe" and sub.get("coin") in self.server.poison:
            self.closing = True

    def recv(self, timeout=None):
        srv = self.server
        srv.time.t += timeout or 1.0
        if srv.time.t >= srv.until:
            srv.mgr.stop_ev.set()
        if self.closing or srv.close_all:
            self.open = False
            raise WSClosed("connection closed by peer")
        raise socket.timeout()

    def close(self):
        self.open = False

    def subs(self):
        return {(m["subscription"]["type"], m["subscription"]["coin"]) for m in self.sent
                if m.get("method") == "subscribe"}


class FakeServer:
    def __init__(self, poison=(), close_all=False, until=T0 + 3600):
        self.poison, self.close_all, self.until = set(poison), close_all, until
        self.conns = []
        self.time = FakeTime()
        self.mgr = None


def manager(server, logs, **kw):
    def wait(d):
        server.time.waits.append(d)
        server.time.t += d
        if server.time.t >= server.until:
            m.stop_ev.set()
        return m.stop_ev.is_set()

    m = dm.WSManager("wss://test", lambda raw: None, logs.append, ping_sec=30,
                     connect=lambda: FakeConn(server), clock=server.time, wait=wait, **kw)
    server.mgr = m
    return m


def twelve():
    subs = set()
    for oid in (91995, 92001, 92002, 92003):
        subs |= {("l2Book", f"#{oid}0"), ("trades", f"#{oid}0"), ("trades", f"#{oid}1")}
    return subs


class WSManagerResilience(unittest.TestCase):
    def test_backoff_after_three_quick_closes(self):
        srv = FakeServer(close_all=True, until=T0 + 200)
        logs = []
        m = manager(srv, logs)
        m.set_subs(twelve())
        m.run()
        self.assertEqual(srv.time.waits[:9], [1, 1, 1, 2, 4, 8, 16, 30, 30])
        self.assertTrue(any("flapping" in s for s in logs))
        # the server drops every connection whatever is subscribed: no subscription is blamed for that
        self.assertEqual(m.status()["quarantined"], 0)
        self.assertTrue(any("closed with no subscriptions sent" in s for s in logs))

    def test_healthy_connection_resets_backoff(self):
        srv = FakeServer(until=T0 + 400)
        logs = []
        m = manager(srv, logs)
        m.flaps = 6                                   # as if it had just been flapping
        m.set_subs(twelve())
        # the connection now lives 100 s and is then closed once by the server
        orig = FakeConn.recv

        def recv(conn, timeout=None):
            if srv.time.t - T0 >= 100 and len(srv.conns) == 1:
                srv.time.t += 1
                conn.open = False
                raise WSClosed("connection closed by peer")
            return orig(conn, timeout)
        FakeConn.recv = recv
        try:
            m.run()
        finally:
            FakeConn.recv = orig
        self.assertEqual(srv.time.waits[0], 1)

    def test_no_resubscribe_of_expired_coin_on_reconnect(self):
        srv = FakeServer(until=T0 + 30)
        logs = []
        m = manager(srv, logs)
        m.set_subs(twelve())
        orig = FakeConn.recv
        state = {"n": 0}

        def recv(conn, timeout=None):
            state["n"] += 1
            if state["n"] == 3 and len(srv.conns) == 1:
                # the daemon drops the expired GOLD market, then the server closes the socket once
                m.set_subs({s for s in twelve() if not s[1].startswith("#91995")})
                conn.open = False
                raise WSClosed("connection closed by peer")
            return orig(conn, timeout)
        FakeConn.recv = recv
        try:
            m.run()
        finally:
            FakeConn.recv = orig
        first, second = srv.conns[0], srv.conns[1]
        self.assertIn(("l2Book", "#919950"), first.subs())
        self.assertIn({"method": "unsubscribe", "subscription": {"type": "l2Book", "coin": "#919950"}}, first.sent)
        self.assertEqual({c for _, c in second.subs()} & {"#919950", "#919951"}, set())
        self.assertEqual(len(second.subs()), 9)

    def test_poisoned_subscription_is_quarantined_and_the_rest_stream(self):
        # the fake server closes on any subscription to #919950 (l2Book and trades), as Hyperliquid did after expiry
        srv = FakeServer(poison={"#919950"}, until=T0 + 600)
        logs = []
        m = manager(srv, logs)
        m.set_subs(twelve())
        m.run()
        bad = {("l2Book", "#919950"), ("trades", "#919950")}
        self.assertEqual(m.status()["quarantined"], 2)
        self.assertEqual(set(m.quarantine), bad)
        self.assertTrue(any("quarantined l2Book #919950 for 30 min" in s for s in logs))
        self.assertTrue(any("quarantined trades #919950 for 30 min" in s for s in logs))
        self.assertTrue(any("probe done: 10 subscriptions cleared, 2 quarantined" in s for s in logs))
        self.assertFalse(m.probing)
        last = srv.conns[-1]
        self.assertFalse(last.closing)                # the final connection was never dropped by the server ...
        self.assertEqual(last.subs(), twelve() - bad)  # ... and streams the other 10
        self.assertLess(len(srv.conns), 2 * len(twelve()))   # bisection, not one reconnect per subscription
        self.assertTrue(all(w <= 30 for w in srv.time.waits))

    def test_single_poisoned_subscription(self):
        srv = FakeServer(until=T0 + 600)
        srv.poison_sub = ("l2Book", "#919950")
        orig = FakeConn.send

        def send(conn, text):
            orig(conn, text)
            mm = json.loads(text)
            sub = mm.get("subscription") or {}
            conn.closing = conn.closing or (mm.get("method") == "subscribe"
                                            and (sub.get("type"), sub.get("coin")) == srv.poison_sub)
        FakeConn.send = send
        try:
            logs = []
            m = manager(srv, logs)
            m.set_subs(twelve())
            m.run()
        finally:
            FakeConn.send = orig
        self.assertEqual(set(m.quarantine), {("l2Book", "#919950")})
        self.assertEqual(srv.conns[-1].subs(), twelve() - {("l2Book", "#919950")})
        self.assertFalse(m.probing)

    def test_quarantine_expires_after_30_min(self):
        srv = FakeServer(poison={"#919950"}, until=T0 + 600)
        logs = []
        m = manager(srv, logs)
        m.set_subs(twelve())
        m.run()
        self.assertEqual(m.status()["quarantined"], 2)
        srv.time.t += 1801
        self.assertEqual(m.status()["quarantined"], 0)
        self.assertTrue(any("quarantine over" in s for s in logs))
        self.assertIn(("l2Book", "#919950"), m.target())

    def test_expired_coin_never_sent_during_probing(self):
        srv = FakeServer(poison={"#919950"}, until=T0 + 600)
        logs = []
        m = manager(srv, logs)
        m.set_subs(twelve())
        orig_close = m._on_close

        def on_close(lived):
            # the daemon notices the expiry after the first close and drops the coin
            m.want = {s for s in twelve() if not s[1].startswith("#91995")}
            return orig_close(lived)
        m._on_close = on_close
        m.run()
        for conn in srv.conns[1:]:
            self.assertEqual({c for _, c in conn.subs()} & {"#919950", "#919951"}, set())


if __name__ == "__main__":
    unittest.main()
