#!/usr/bin/env python3
"""HIP-4 outcome-market PAPER market-maker: nonstop daemon (stdlib only).

Paper only, like hip4/paper_mm.py: public Hyperliquid data, no wallet, no signing, no real orders.

    HIP4_DATA_DIR=/var/lib/hip4 [HIP4_CONFIG=/etc/hip4.json] python3 hip4/daemon.py [--once]

It reuses paper_mm.run() (and through it mm_core, grading, market_rules and the headline tripwire), so the fill
rule, settlement, grading, guards and the sqlite ledger schema are exactly the batch run's. What changes is where
the data comes from and how often a run happens:

  * a websocket to wss://api.hyperliquid.xyz/ws streams l2Book + trades for the worked outcome coins (YES and NO)
    and l2Book for their underlying perps (plus perp trades for fox VWAP markets). Every public print since the
    subscription is kept, so paper fills are judged on all of them, not on the REST "last 10 prints".
  * a light tick re-runs the market loop when a worked book's top changes, its perp mid moves by
    daemon_perp_move_bps, or a print arrives on it: at most once every daemon_reprice_throttle_sec (2 s) per market.
    A light tick that changes nothing (no fill, no new/cancelled quote, no pause) is rolled back, so the ledger and
    the reports only grow when something happens.
  * a selection tick every daemon_select_every_sec (5 min) ranks every market again (competition filter, headline
    scan, self-grading) and saves a row whatever happened. Every daemon_report_every_sec (10 min) it also writes
    reports/latest.md + reports/YYYY-MM-DD.md and, when GITHUB_TOKEN is set, pushes the ledger and reports to the
    hip4-data branch (hip4/data_branch.sh). Without a token the push is skipped and logged.
  * a health line every minute; SIGTERM / SIGINT stop it cleanly (last push, then exit 0).

Daemon-mode config (DAEMON_DEFAULTS, overridable in --config): fox markets may be opened down to 1h before expiry
(min_hours_to_expiry_fox 1.0; the batch run uses 4.0, every other market keeps 6h) and the exit guard's 3c step is
measured from an anchor refreshed at most every 10 min (exit_step_interval_sec 600).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import random
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402
from wsclient import WebSocket, WSClosed  # noqa: E402

WS_URL = "wss://api.hyperliquid.xyz/ws"
LEDGER = "hip4_paper.sqlite"

DAEMON_DEFAULTS = {
    "min_hours_to_expiry_fox": 1.0,         # fox VWAP dailies: open down to 1h before expiry (batch: 4h, others: 6h)
    "exit_step_interval_sec": 600,          # exit guard: at most 3c more aggressive per 10 min (not per tick)
    "daemon_reprice_throttle_sec": 2.0,     # at most one reprice every 2 s per market
    "daemon_perp_move_bps": 2.0,            # a perp mid move this large (basis points) since the last tick reprices
    "daemon_select_every_sec": 300,         # market selection + headline scan + self-grading
    "daemon_report_every_sec": 600,         # reports + push to hip4-data
    "daemon_health_every_sec": 60,
    "daemon_book_fresh_sec": 60,            # a websocket book older than this is re-read over REST
    "daemon_trade_keep_sec": 6 * 3600,      # outcome prints kept in memory (the competition window)
    "daemon_trade_keep_max": 5000,          # per coin
    "daemon_perp_trade_keep_sec": 300,      # perp prints (fox VWAP reference) kept this long
    "daemon_meta_ttl_sec": 300,             # outcomeMeta / ctx re-read at least this often
    "daemon_mids_ttl_sec": 60,              # REST allMids (websocket perp books override it)
    "daemon_rest_trades_ttl_sec": 900,      # REST recentTrades of coins we do not stream (competition filter)
    "daemon_rest_weight_per_min": 800,      # self-imposed REST budget (Hyperliquid allows 1200 weight / min / IP)
    "daemon_ping_sec": 30,
    "daemon_ws_url": WS_URL,
    "daemon_push_timeout_sec": 180,
    "daemon_ws_flap_window_sec": 60,        # a connection closed sooner than this is a flap
    "daemon_ws_flap_limit": 3,              # from this many flaps in a row: exponential backoff + subscription probing
    "daemon_ws_backoff_cap_sec": 30,
    "daemon_ws_probe_sec": 3,               # probing: a close this soon after a batch blames the batch
    "daemon_ws_quarantine_sec": 1800,       # a subscription that closes the socket is not sent again for 30 min
}


def daemon_config(path=None):
    """mm_core defaults, then the daemon-mode defaults, then the user's JSON (which wins)."""
    cfg = dict(mc.DEFAULT_CONFIG)
    cfg.update(DAEMON_DEFAULTS)
    if path:
        with open(path) as f:
            cfg.update(json.load(f))
    return cfg


def utc(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_outcome(coin):
    return isinstance(coin, str) and coin.startswith("#")


def outcome_of(coin):
    """'#925790' -> 92579 (the YES coin is #<id>0, the NO coin #<id>1)."""
    return int(coin[1:-1])


def top_of(book):
    t = pm.top(book)
    return (t["bid"], t["ask"]) if t else (None, None)


# ---------------------------------------------------------------- websocket state
class LiveState:
    """What the websocket has told us. Written by the reader thread, read by the main loop (one lock)."""

    def __init__(self, cfg, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.lock = threading.Lock()
        self.books = {}          # coin -> dict(coin, time, levels, recv)
        self.trades = {}         # coin -> {tid: trade} (insertion order ~ time order)
        self.msgs = 0
        self.last_msg = 0.0

    def on_message(self, raw):
        """Parse one websocket message; returns [(kind, coin)] for 'book' / 'trade' updates."""
        try:
            m = json.loads(raw)
        except ValueError:
            return []
        ch, data = m.get("channel"), m.get("data")
        out = []
        with self.lock:
            self.msgs += 1
            self.last_msg = self.clock()
            if ch == "l2Book" and isinstance(data, dict) and data.get("coin"):
                self.books[data["coin"]] = dict(coin=data["coin"], time=int(data.get("time") or 0),
                                                levels=data.get("levels") or [], recv=self.clock())
                out.append(("book", data["coin"]))
            elif ch == "trades" and isinstance(data, list):
                coins = set()
                for t in data:
                    c = t.get("coin")
                    if not c or t.get("tid") is None:
                        continue
                    d = self.trades.setdefault(c, {})
                    key = str(t["tid"])
                    if key not in d:
                        d[key] = t
                        coins.add(c)
                for c in coins:
                    self._prune(c)
                    out.append(("trade", c))
        return out

    def _prune(self, coin):
        d = self.trades[coin]
        keep = self.cfg["daemon_trade_keep_sec"] if is_outcome(coin) else self.cfg["daemon_perp_trade_keep_sec"]
        cut = int((self.clock() - keep) * 1000)
        mx = int(self.cfg["daemon_trade_keep_max"]) * (1 if is_outcome(coin) else 4)
        if len(d) > mx or (d and int(next(iter(d.values()))["time"]) < cut):
            rows = sorted(d.values(), key=lambda t: (int(t["time"]), str(t["tid"])))
            rows = [t for t in rows if int(t["time"]) >= cut][-mx:]
            self.trades[coin] = {str(t["tid"]): t for t in rows}

    def book(self, coin):
        with self.lock:
            b = self.books.get(coin)
            return dict(b) if b else None

    def trade_list(self, coin):
        with self.lock:
            d = self.trades.get(coin)
            if d is None:
                return None
            return sorted(d.values(), key=lambda t: (int(t["time"]), str(t["tid"])))

    def drop(self, coins):
        with self.lock:
            for c in coins:
                self.books.pop(c, None)
                self.trades.pop(c, None)


# ---------------------------------------------------------------- feed for paper_mm.run()
REST_WEIGHT = {"l2Book": 2, "allMids": 2}       # every other info request weighs 20


class LiveFeed(pm.Feed):
    """paper_mm.Feed backed by the websocket where we stream a coin, by cached REST otherwise."""

    def __init__(self, state, cfg, clock=time.time, rest=None, sleep=time.sleep):
        super().__init__()
        self.state, self.cfg, self.clock, self.sleep = state, cfg, clock, sleep
        self.rest = rest or pm.post
        self.selecting = False
        self.expired = set()          # outcome coins past expiry: their l2Book answers HTTP 500, never re-read
        self._cache = {}              # key -> (ts, value)
        self._weights = []            # (ts, weight) of REST calls in the last minute
        self._wlock = threading.Lock()
        self.rest_calls = 0

    def _post(self, body):
        w = REST_WEIGHT.get(body.get("type"), 20)
        budget = self.cfg.get("daemon_rest_weight_per_min", 800)
        while True:
            with self._wlock:
                now = self.clock()
                self._weights = [(t, x) for t, x in self._weights if now - t < 60]
                used = sum(x for _, x in self._weights)
                if used + w <= budget or not self._weights:
                    self._weights.append((now, w))
                    break
                wait = 60 - (now - self._weights[0][0]) + 0.05
            self.sleep(max(0.05, min(wait, 5.0)))
        self.rest_calls += 1
        return self.rest(body)

    def _cached(self, key, ttl, fn, force=False):
        hit = self._cache.get(key)
        now = self.clock()
        if hit and not force and now - hit[0] < ttl:
            return hit[1]
        v = fn()
        if v is not None or not hit:
            self._cache[key] = (now, v)
            return v
        return hit[1]              # keep the last good value when a refresh fails

    def prune(self):
        now = self.clock()
        self._cache = {k: v for k, v in self._cache.items() if now - v[0] < 3600}
        self._candles.clear()

    # --- market lists: re-read on selection ticks and at least every daemon_meta_ttl_sec
    def meta(self):
        return self._cached("meta", self.cfg["daemon_meta_ttl_sec"], lambda: self._post({"type": "outcomeMeta"}),
                            force=self.selecting)

    def ctx(self):
        return self._cached("ctx", self.cfg["daemon_meta_ttl_sec"], lambda: self._post({"type": "spotMetaAndAssetCtxs"}),
                            force=self.selecting)

    def mids(self):
        def fetch():
            m = self._post({"type": "allMids"})
            if m is None:
                return None
            m.update(self._post({"type": "allMids", "dex": "xyz"}) or {})
            return m
        m = self._cached("mids", self.cfg["daemon_mids_ttl_sec"], fetch)
        if m is None:
            return None
        m = dict(m)
        fresh = self.cfg["daemon_book_fresh_sec"]
        with self.state.lock:
            books = {c: b for c, b in self.state.books.items() if not is_outcome(c)}
        for c, b in books.items():          # streamed perp books override the REST mid
            bid, ask = top_of(b)
            if bid is not None and ask is not None and self.clock() - b["recv"] < fresh:
                m[c] = str((bid + ask) / 2)
        return m

    def books(self, coins):
        out, need = {}, []
        fresh = self.cfg["daemon_book_fresh_sec"]
        for c in coins:
            if c in self.expired:
                hit = self._cache.get(("book", c))
                out[c] = hit[1] if hit else None
                continue
            b = self.state.book(c)
            if b and self.clock() - b["recv"] < fresh:
                out[c] = pm.top(b)
                continue
            hit = self._cache.get(("book", c))
            if self.selecting or b is not None or hit is None:
                need.append(c)        # selection tick, a streamed coin gone quiet, or never seen
            else:
                out[c] = hit[1]       # not streamed, not selecting: the snapshot from the last selection
        if need:
            with ThreadPoolExecutor(4) as ex:
                got = dict(zip(need, ex.map(lambda c: pm.top(self._post({"type": "l2Book", "coin": c})), need)))
            now = self.clock()
            for c, v in got.items():
                if v is not None:
                    self._cache[("book", c)] = (now, v)
                out[c] = v if v is not None else (self._cache.get(("book", c)) or (0, None))[1]
        return out

    def trades(self, coin):
        rows = self.state.trade_list(coin)
        if rows is not None:
            return rows              # streamed: every print since the subscription (+ the 30-print snapshot)
        ttl = self.cfg["daemon_rest_trades_ttl_sec"] * random.uniform(0.7, 1.0)
        return self._cached(("trades", coin), ttl, lambda: self._post({"type": "recentTrades", "coin": coin})) or []

    def settled(self, outcome):
        return self._cached(("settled", int(outcome)), 30, lambda: self._post({"type": "settledOutcome", "outcome": int(outcome)}))

    def candles(self, coin, interval, start_ms, end_ms):
        # 1h candles (7-day realized vol) change slowly: one read per 10 min; 1m candles (shock check): per minute
        bucket = 600000 if interval == "1h" else 60000
        key = ("candles", coin, interval, start_ms // bucket, end_ms // bucket)
        hit = self._cache.get(key)
        if hit and hit[1]:
            return hit[1]
        v = self._post({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
                                                          "startTime": start_ms, "endTime": end_ms}}) or []
        if v or not hit:
            self._cache[key] = (self.clock(), v)
            return v
        return hit[1]


# ---------------------------------------------------------------- websocket connection
class WSManager(threading.Thread):
    """Keeps one websocket open: subscribes to the wanted coins, pings, reconnects.

    Reconnect delay: 1 s while the socket is healthy. A close counts as a *flap* when the connection lived under
    `flap_window` (60 s) or never opened; from the 3rd flap in a row (no connection surviving 60 s in between) the
    delay backs off exponentially, 1, 2, 4 ... capped at 30 s, and the manager starts *probing*.

    Probing (bisection): on each reconnect the manager first waits one `probe_sec` (3 s) window with no
    subscriptions (a close then is not blamed on any), then sends the wanted subscriptions in batches, `probe_sec`
    apart: first the ones already cleared, then the suspect set split in two halves, then the rest. A batch that survives
    its probe window is cleared; a batch followed by a close inside its window becomes the new suspect set (and is
    halved on the next connection). A suspect set of one is quarantined for `quarantine_sec` (30 min) and logged:
    it is not sent again until the quarantine ends. Probing ends when every wanted subscription is cleared.
    """

    def __init__(self, url, on_text, log, ping_sec=30, connect=None, clock=time.time, wait=None,
                 flap_window=60.0, flap_limit=3, backoff_cap=30.0, probe_sec=3.0, quarantine_sec=1800.0):
        super().__init__(name="hip4-ws", daemon=True)
        self.url, self.on_text, self.log, self.ping_sec = url, on_text, log, ping_sec
        self.connect_fn = connect or (lambda: WebSocket(url).connect())
        self.clock = clock
        self.stop_ev = threading.Event()
        self.wait = wait or self.stop_ev.wait
        self.flap_window, self.flap_limit, self.backoff_cap = flap_window, flap_limit, backoff_cap
        self.probe_sec, self.quarantine_sec = probe_sec, quarantine_sec
        self.lock = threading.Lock()
        self.want, self.sent = set(), set()
        self.ws = None
        self.connected = False
        self.reconnects = 0
        self.connected_at = 0.0
        self.flaps = 0                 # closes in a row of connections that lived under flap_window
        self.quarantine = {}           # sub -> quarantined until (clock)
        self.probing = False
        self.cleared = set()           # subs that survived a probe window in this probing episode
        self.suspect = None            # set of subs one of which is (probably) closing the socket
        self.queue = []                # batches still to send on this connection (probing)
        self.inflight = None           # (sent_at, batch) of the last probed batch

    @staticmethod
    def msg(method, sub):
        t, c = sub
        return json.dumps({"method": method, "subscription": {"type": t, "coin": c}})

    def set_subs(self, subs):
        with self.lock:
            self.want = set(subs)
            self._sync()

    def active_quarantine(self):
        now = self.clock()
        for s in [s for s, until in self.quarantine.items() if until <= now]:
            del self.quarantine[s]
            self.log(f"websocket quarantine over: {s[0]} {s[1]} may be subscribed again")
        return set(self.quarantine)

    def target(self):
        return self.want - self.active_quarantine()

    def _send_batch(self, batch):
        for s in sorted(batch):
            self.ws.send(self.msg("subscribe", s)); self.sent.add(s)

    def _sync(self):
        """Bring the live subscriptions in line with `want` (minus quarantined). Caller holds the lock."""
        if not self.connected or self.ws is None:
            return
        try:
            tgt = self.target()
            for s in sorted(self.sent - tgt):
                self.ws.send(self.msg("unsubscribe", s)); self.sent.discard(s)
            self.queue = [b & tgt for b in self.queue if b & tgt]
            new = tgt - self.sent - set().union(*self.queue) - (self.inflight[1] if self.inflight else set())
            if not new:
                return
            if self.probing:
                self.queue.append(set(new))          # probed like the rest
            else:
                self._send_batch(new)
        except WSClosed:
            self.connected = False

    def _plan(self):
        """Batches for a probing connection: cleared, the two halves of the suspect set, the rest."""
        tgt = self.target()
        good = tgt & self.cleared
        rest = tgt - good
        sus = (self.suspect & rest) if self.suspect else set(rest)
        other = rest - sus
        ordered = sorted(sus)
        half = (len(ordered) + 1) // 2
        return [b for b in (good, set(ordered[:half]), set(ordered[half:]), other) if b]

    def _probe_step(self, now):
        """Probing: clear the in-flight batch once its window passed, then send the next one."""
        if self.inflight and now - self.inflight[0] >= self.probe_sec:
            self.cleared |= self.inflight[1]
            self.inflight = None
        if self.inflight is None:
            if self.queue:
                batch = self.queue.pop(0)
                self._send_batch(batch)
                self.inflight = (now, batch)
            elif self.target() <= self.cleared | self.sent:
                self.log(f"websocket probe done: {len(self.sent)} subscriptions cleared, "
                         f"{len(self.active_quarantine())} quarantined")
                self.probing, self.cleared, self.suspect = False, set(), None

    def _on_close(self, lived):
        """Book-keeping after a close; returns the delay before the next connect."""
        now = self.clock()
        if lived is not None and lived >= self.flap_window:
            self.flaps = 0
        self.flaps += 1
        if self.probing and self.inflight is not None and now - self.inflight[0] < self.probe_sec:
            batch = self.inflight[1]
            if not batch:
                self.log("websocket probe: closed with no subscriptions sent; not blaming any subscription")
            elif len(batch) == 1:
                s = next(iter(batch))
                self.quarantine[s] = now + self.quarantine_sec
                self.log(f"websocket quarantined {s[0]} {s[1]} for {self.quarantine_sec / 60:.0f} min: "
                         "the socket closed right after subscribing to it")
                self.suspect = None
            else:
                self.suspect = set(batch)
                self.log(f"websocket probe: closed right after a batch of {len(batch)}; bisecting it")
        self.inflight, self.queue = None, []
        if self.flaps >= self.flap_limit:
            if not self.probing:
                self.log(f"websocket flapping ({self.flaps} closes within {self.flap_window:.0f}s): "
                         "backing off and probing subscriptions in batches")
                self.probing, self.cleared, self.suspect = True, set(), None
            return min(self.backoff_cap, 2.0 ** (self.flaps - self.flap_limit))
        return 1.0

    def run(self):
        while not self.stop_ev.is_set():
            lived = None
            try:
                ws = self.connect_fn()
                with self.lock:
                    self.ws, self.sent, self.connected = ws, set(), True
                    self.connected_at = self.clock()
                    self.inflight, self.queue = None, []
                    if self.probing:
                        # canary: one probe window with no subscriptions, so a socket that closes on its own
                        # (network, server restart) never gets a subscription blamed and quarantined
                        self.queue = self._plan()
                        self.inflight = (self.connected_at, set())
                    else:
                        self._sync()
                self.log(f"websocket connected ({len(self.sent)} subscriptions"
                         f"{', probing' if self.probing else ''})")
                last_ping = self.clock()
                while not self.stop_ev.is_set() and self.connected:
                    try:
                        self.on_text(ws.recv(timeout=1.0))
                    except socket.timeout:
                        pass
                    now = self.clock()
                    if self.probing:
                        with self.lock:
                            self._probe_step(now)
                    if now - self.connected_at >= self.flap_window:
                        self.flaps = 0                   # a connection that lived a minute is healthy
                    if now - last_ping >= self.ping_sec:
                        ws.send(json.dumps({"method": "ping"})); last_ping = now
            except (WSClosed, OSError) as e:
                if not self.stop_ev.is_set():
                    self.log(f"websocket down: {type(e).__name__}: {str(e)[:120]}")
            except Exception:
                self.log("websocket handler error:\n" + traceback.format_exc()[-1500:])
            finally:
                with self.lock:
                    if self.ws is not None:
                        lived = self.clock() - self.connected_at
                    self.connected = False
                    if self.ws is not None:
                        self.ws.close()
                    self.ws = None
            if self.stop_ev.is_set():
                break
            with self.lock:
                delay = self._on_close(lived)
            self.reconnects += 1
            self.log(f"websocket reconnecting in {delay:.0f}s")
            self.wait(delay)

    def stop(self):
        self.stop_ev.set()
        with self.lock:
            if self.ws is not None:
                self.ws.close()
            self.connected = False

    def status(self):
        with self.lock:
            q = len(self.active_quarantine())
        return dict(connected=self.connected, subs=len(self.sent), reconnects=self.reconnects, quarantined=q,
                    probing=self.probing)


# ---------------------------------------------------------------- saving to hip4-data
class Pusher:
    """Snapshot the ledger + reports and push them to the hip4-data branch with hip4/data_branch.sh.

    The token only ever goes into the git child process's environment (as an http.extraheader through
    GIT_CONFIG_*); it is never logged, and the script's output is scrubbed of it before it is logged."""

    def __init__(self, repo_dir, data_dir, log, env=None, runner=None, timeout=180):
        self.repo_dir, self.data_dir, self.log = repo_dir, data_dir, log
        self.env = os.environ if env is None else env
        self.runner = runner or subprocess.run
        self.timeout = timeout
        self.thread = None
        self.last = None             # (ts, result)

    def token(self):
        return (self.env.get("GITHUB_TOKEN") or "").strip()

    def scrub(self, text, tok):
        if not tok:
            return text
        for s in (tok, base64.b64encode(f"x-access-token:{tok}".encode()).decode()):
            text = text.replace(s, "***")
        return text

    def snapshot(self):
        """Consistent copy of what goes on the branch (ledger via the sqlite backup API, events, reports)."""
        stage = os.path.join(self.data_dir, ".push")
        shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(stage)
        src_db = os.path.join(self.data_dir, LEDGER)
        if os.path.exists(src_db):
            src, dst = sqlite3.connect(src_db), sqlite3.connect(os.path.join(stage, LEDGER))
            with dst:
                src.backup(dst)
            src.close(); dst.close()
        ev = os.path.join(self.data_dir, "events.jsonl")
        if os.path.exists(ev):
            shutil.copy2(ev, stage)
        rep = os.path.join(self.data_dir, "reports")
        if os.path.isdir(rep):
            shutil.copytree(rep, os.path.join(stage, "reports"))
        return stage

    def maybe_push(self, wait=False):
        tok = self.token()
        if not tok:
            self.log("push skipped: GITHUB_TOKEN not set (ledger and reports stay on this server)")
            self.last = (time.time(), "skipped")
            return "skipped"
        if self.thread is not None and self.thread.is_alive():
            self.log("push skipped: the previous push is still running")
            return "busy"
        stage = self.snapshot()
        state_dir = os.path.join(self.data_dir, ".state")
        os.makedirs(state_dir, exist_ok=True)
        env = dict(self.env)
        env.pop("GITHUB_TOKEN", None)                  # the script does not need it; git gets the header only
        env.update(RUNNER_TEMP=state_dir, GIT_TERMINAL_PROMPT="0", GITHUB_RUN_ID="daemon",
                   GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{tok}".encode()).decode())
        cmd = ["bash", os.path.join(self.repo_dir, "hip4", "data_branch.sh"), "save", stage]

        def go():
            try:
                r = self.runner(cmd, cwd=self.repo_dir, env=env, capture_output=True, text=True, timeout=self.timeout)
                out = self.scrub(((r.stdout or "") + (r.stderr or "")).strip(), tok)
                res = "ok" if r.returncode == 0 and "could not save" not in out else f"failed (exit {r.returncode})"
                self.log(f"push {res}: " + " | ".join(out.splitlines()[-4:]))
            except Exception as e:
                res = f"failed ({type(e).__name__})"
                self.log(f"push {res}: " + self.scrub(str(e), tok)[:200])
            self.last = (time.time(), res)

        self.thread = threading.Thread(target=go, name="hip4-push", daemon=True)
        self.thread.start()
        if wait:
            self.thread.join(self.timeout + 5)
        return "started"

    def join(self, timeout):
        if self.thread is not None:
            self.thread.join(timeout)


# ---------------------------------------------------------------- the daemon
def headline_state(cfg, env=None):
    """'on', or why the headline tripwire is off. Same rule as headline_tripwire.Tripwire (key from GEMINI_API_KEY,
    which systemd sets from /etc/hip4.env and then /run/hip4/secrets.env). Never returns the key itself."""
    env = os.environ if env is None else env
    if not cfg.get("headline_tripwire_enabled", True):
        return "off (disabled in config)"
    return "on" if (env.get("GEMINI_API_KEY") or "").strip() else "off (no GEMINI_API_KEY)"


class Daemon:
    def __init__(self, data_dir, cfg, repo_dir=None, ws=None, rest=None, clock=time.time, run_fn=None, pusher=None,
                 log=None, fixed_clock=False):
        self.data_dir, self.cfg = data_dir, cfg
        self.repo_dir = repo_dir or os.path.dirname(HERE)
        self.clock = clock
        self.fixed_clock = fixed_clock          # tests: pass clock() as `now` to each run
        self.log = log or (lambda s: print(f"{utc()} {s}", flush=True))
        os.makedirs(os.path.join(data_dir, "reports"), exist_ok=True)
        self.state = LiveState(cfg, clock)
        self.feed = LiveFeed(self.state, cfg, clock, rest=rest)
        self.run_fn = run_fn or pm.run
        self.ws = ws if ws is not None else WSManager(
            cfg["daemon_ws_url"], self.on_text, self.log, cfg["daemon_ping_sec"],
            flap_window=cfg["daemon_ws_flap_window_sec"], flap_limit=cfg["daemon_ws_flap_limit"],
            backoff_cap=cfg["daemon_ws_backoff_cap_sec"], probe_sec=cfg["daemon_ws_probe_sec"],
            quarantine_sec=cfg["daemon_ws_quarantine_sec"])
        self.pusher = pusher or Pusher(self.repo_dir, data_dir, self.log, timeout=cfg["daemon_push_timeout_sec"])
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.dirty = set()             # outcome ids that need a reprice
        self.last_tick = {}            # oid -> time of the last tick that repriced it
        self.last_top = {}             # oid -> (bid, ask) at that tick
        self.last_mid = {}             # perp -> mid at that tick
        self.selected = set()          # not-held markets the last selection kept
        self.watch = {}                # oid -> spec of every market we track (selected, held, resting)
        self.expired = set()           # watched oids past expiry: never streamed (Hyperliquid drops the socket)
        self.next_select = self.next_report = self.next_health = 0.0
        self.stats = dict(ticks=0, light=0, saved=0, errors=0, fills=0, ticks_min=0)
        self.last = {}                 # last run() result
        self.last_tick_ts = 0.0

    # --- websocket -> dirty markets (reader thread)
    def on_text(self, raw):
        self.on_events(self.state.on_message(raw))

    def on_events(self, events):
        if not events:
            return
        with self.lock:
            watch = dict(self.watch)
            for kind, coin in events:
                if is_outcome(coin):
                    oid = outcome_of(coin)
                    if oid not in watch or oid in self.expired:
                        continue
                    if kind == "trade":
                        self.dirty.add(oid)              # a print: check it against our resting quotes
                    elif coin.endswith("0") and top_of(self.state.books.get(coin)) != self.last_top.get(oid):
                        self.dirty.add(oid)              # the YES book's top moved
                elif kind == "book":
                    bid, ask = top_of(self.state.books.get(coin))
                    if bid is None or ask is None:
                        continue
                    mid, old = (bid + ask) / 2, self.last_mid.get(coin)
                    if old and abs(mid / old - 1) * 1e4 >= self.cfg["daemon_perp_move_bps"]:
                        self.dirty.update(o for o, s in watch.items()
                                          if s.get("underlying") == coin and o not in self.expired)

    def due(self, now):
        thr = self.cfg["daemon_reprice_throttle_sec"]
        with self.lock:
            return {o for o in self.dirty if now - self.last_tick.get(o, 0.0) >= thr}

    # --- what we stream
    def ledger_view(self):
        """{oid: spec} of the held and resting markets in the ledger (read-only)."""
        path = os.path.join(self.data_dir, LEDGER)
        if not os.path.exists(path):
            return {}
        db = sqlite3.connect(path)
        try:
            oids = {r[0] for r in db.execute("SELECT outcome FROM positions WHERE qty>0")}
            oids |= {r[0] for r in db.execute("SELECT outcome FROM orders WHERE status='open'")}
            out = {}
            for oid in oids | set(self.selected):
                r = db.execute("SELECT spec FROM markets WHERE outcome=?", (oid,)).fetchone()
                out[oid] = json.loads(r[0]) if r else {}
            return out
        except sqlite3.Error:
            return {}
        finally:
            db.close()

    def is_expired(self, oid, spec, now=None):
        exp = (spec or {}).get("expiry")
        now = self.clock() if now is None else now
        return oid in self.expired or (exp is not None and float(exp) <= now)

    def subscriptions(self, watch, now=None):
        """Websocket subscriptions for the watched markets. An expired (or settled) market's coins are never
        subscribed: after expiry Hyperliquid answers its l2Book with HTTP 500 and closes a socket that streams it.
        A held expired market stays in the watch (settlement still runs on it) but is read over REST only."""
        subs = set()
        for oid, spec in watch.items():
            if self.is_expired(oid, spec, now):
                continue
            subs |= {("l2Book", f"#{oid}0"), ("trades", f"#{oid}0"), ("trades", f"#{oid}1")}
            und = spec.get("underlying")
            if und:
                subs.add(("l2Book", und))
                if spec.get("settle") == "fox_vwap":
                    subs.add(("trades", und))          # Outfox's index is a VWAP of these prints
        return subs

    def refresh_watch(self):
        watch = self.ledger_view()
        with self.lock:
            self.watch = watch
        self.check_expiry(force=True)

    def check_expiry(self, now=None, force=False):
        """Mark watched markets that passed their expiry, drop their coins from the stream at once (not at the next
        selection tick), and push the subscription set. Returns the oids newly marked expired."""
        now = self.clock() if now is None else now
        with self.lock:
            watch = dict(self.watch)
            self.expired &= set(watch)                      # settled / gone: forget
            newly = {o for o, s in watch.items() if o not in self.expired and self.is_expired(o, s, now)}
            self.expired |= newly
            for o in newly:
                self.dirty.discard(o)
        if not newly and not force:
            return newly
        for o in sorted(newly):
            self.log(f"market #{o} expired ({utc(watch[o].get('expiry'))}): unsubscribing #{o}0/#{o}1")
        subs = self.subscriptions(watch, now)
        streamed = {c for _, c in subs}
        dead = {f"#{o}{k}" for o in self.expired for k in (0, 1)}
        self.feed.expired = dead
        self.state.drop((set(self.state.books) | set(self.state.trades)) - streamed)
        self.ws.set_subs(subs)
        return newly

    # --- one tick
    def tick(self, select=False, reports=False):
        now = self.clock()
        with self.lock:
            self.dirty.clear()
        self.feed.selecting = select
        try:
            r = self.run_fn(self.data_dir, self.cfg, feed=self.feed, now=now if self.fixed_clock else None,
                            log=self.log if select else (lambda *a: None), light=not select,
                            only=None if select else set(self.selected), grade=select, reports=reports, headlines=select)
        finally:
            self.feed.selecting = False
        self.stats["ticks"] += 1; self.stats["ticks_min"] += 1
        self.stats["light"] += 0 if select else 1
        self.stats["saved"] += 1 if r.get("persisted", True) else 0
        self.stats["fills"] += r.get("fills", 0) or 0
        self.last, self.last_tick_ts = r, now
        if select:
            self.selected = set(r.get("markets") or [])      # held ones are always worked anyway
        if select or r.get("persisted", True):
            self.refresh_watch()
        # the snapshot every later move is measured against
        with self.lock:
            for oid in self.watch:
                self.last_tick[oid] = now
                self.last_top[oid] = top_of(self.state.books.get(f"#{oid}0"))
            for oid, spec in self.watch.items():
                und = spec.get("underlying")
                bid, ask = top_of(self.state.books.get(und)) if und else (None, None)
                if bid is not None and ask is not None:
                    self.last_mid[und] = (bid + ask) / 2
        if r.get("fills"):
            self.log(f"fills: {r['fills']} (equity {r.get('equity', 0):.4f})")
        return r

    def safe_tick(self, **kw):
        try:
            return self.tick(**kw)
        except Exception:
            self.stats["errors"] += 1
            tb = traceback.format_exc()
            self.log("tick error:\n" + tb[-2000:])
            try:
                with open(os.path.join(self.data_dir, "events.jsonl"), "a") as f:
                    f.write(json.dumps(dict(ts=time.time(), kind="error", source="daemon", error=tb[-1500:])) + "\n")
            except OSError:
                pass
            self.stop.wait(5)
            return None

    def health(self):
        ws = self.ws.status() if hasattr(self.ws, "status") else {}
        r = self.last or {}
        age = self.clock() - self.state.last_msg if self.state.last_msg else None
        push = self.pusher.last[1] if getattr(self.pusher, "last", None) else "none yet"
        self.log(f"health: ws={'up' if ws.get('connected') else 'DOWN'} subs={ws.get('subs', 0)} reconnects={ws.get('reconnects', 0)} "
                 f"quarantined={ws.get('quarantined', 0)} expired={len(self.expired)} "
                 f"msgs={self.state.msgs} last_msg={'n/a' if age is None else f'{age:.0f}s'} ago "
                 f"ticks/min={self.stats['ticks_min']} saved={self.stats['saved']} errors={self.stats['errors']} "
                 f"status={r.get('status', 'n/a')} markets={r.get('markets', [])} quotes={len(r.get('quotes') or [])} "
                 f"positions={r.get('positions', 'n/a')} fills_total={self.stats['fills']} "
                 f"equity={'n/a' if r.get('equity') is None else format(r['equity'], '.4f')} "
                 f"rest_calls={self.feed.rest_calls} push={push}")
        self.stats["ticks_min"] = 0

    # --- main loop
    def step(self):
        """One pass of the loop; returns what it did ('select', 'light', or None)."""
        now = self.clock()
        did = None
        self.check_expiry(now)
        if now >= self.next_select:
            reports = now >= self.next_report
            self.safe_tick(select=True, reports=reports)
            self.next_select = now + self.cfg["daemon_select_every_sec"]
            if reports:
                self.next_report = now + self.cfg["daemon_report_every_sec"]
                self.pusher.maybe_push()
                self.feed.prune()
            did = "select"
        elif self.due(now):
            self.safe_tick(select=False)
            did = "light"
        if now >= self.next_health:
            self.health()
            self.next_health = now + self.cfg["daemon_health_every_sec"]
        return did

    def install_signals(self):
        def handler(signum, _frame):
            self.log(f"received {signal.Signals(signum).name}; stopping after the current tick")
            self.stop.set()
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)

    def run_forever(self, idle=0.2):
        self.install_signals()
        self.log(f"hip4 daemon starting (paper only): data {self.data_dir}, ledger {os.path.join(self.data_dir, LEDGER)}, "
                 f"repo {self.repo_dir}, push {'on' if self.pusher.token() else 'off (no GITHUB_TOKEN)'}, "
                 f"headline {headline_state(self.cfg)}")
        if hasattr(self.ws, "start"):
            self.ws.start()
        try:
            while not self.stop.is_set():
                self.step()
                self.stop.wait(idle)
        finally:
            self.shutdown()
        return 0

    def shutdown(self):
        self.log("shutting down: closing the websocket")
        try:
            self.ws.stop()
        except Exception:
            pass
        try:
            if self.stats["ticks"]:
                self.pusher.maybe_push(wait=True)    # the last ledger state (skipped without a token)
        except Exception:
            self.log("final push error: " + traceback.format_exc()[-300:])
        self.log("stopped cleanly")


SAFE_ROOTS = ("/var/lib/", "/opt/", "/srv/", "/home/", "/etc/")


def checked_path(p, what, suffix=None):
    """Resolve a path given on the command line / in the environment and keep it under the usual roots
    (or the repo / current directory), so a bad argument cannot point the daemon at a system directory."""
    real = os.path.realpath(os.path.expanduser(str(p)))
    roots = SAFE_ROOTS + tuple(os.path.realpath(x) + os.sep for x in (os.path.dirname(HERE), os.getcwd()))
    if "\0" in real or not (real + os.sep).startswith(roots):
        raise SystemExit(f"{what} {real!r} is outside the allowed directories ({', '.join(SAFE_ROOTS)}, repo, cwd)")
    if suffix and not real.endswith(suffix):
        raise SystemExit(f"{what} must be a {suffix} file")
    return real


def main(argv=None):
    # Paths come from the environment (systemd's EnvironmentFile), not the command line:
    #   HIP4_DATA_DIR  ledger, events and reports (default /var/lib/hip4)
    #   HIP4_CONFIG    optional JSON overriding mm_core.DEFAULT_CONFIG / DAEMON_DEFAULTS keys
    #   HIP4_REPO_DIR  git checkout used to push hip4-data (default: this repo)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="one selection tick with reports, no websocket, then exit")
    a = ap.parse_args(argv)
    env = os.environ
    data_dir = checked_path(env.get("HIP4_DATA_DIR") or "/var/lib/hip4", "HIP4_DATA_DIR")
    repo_dir = checked_path(env.get("HIP4_REPO_DIR") or os.path.dirname(HERE), "HIP4_REPO_DIR")
    conf = env.get("HIP4_CONFIG")
    cfg = daemon_config(checked_path(conf, "HIP4_CONFIG", ".json") if conf else None)
    d = Daemon(data_dir, cfg, repo_dir=repo_dir)
    if a.once:
        r = d.tick(select=True, reports=True)
        d.log(f"once: {r.get('status')} markets={r.get('markets')} equity={r.get('equity')}")
        return 0
    return d.run_forever()


if __name__ == "__main__":
    sys.exit(main())
