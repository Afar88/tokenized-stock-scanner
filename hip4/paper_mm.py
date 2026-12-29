#!/usr/bin/env python3
"""HIP-4 outcome-market PAPER market-maker: one run (stdlib only).

Read-only on Hyperliquid: public info only, no wallet, signing or real orders.
The optional headline guard sends public RSS titles to Gemini.

    python3 hip4/paper_mm.py --data-dir hip4-data [--config my.json]

Each run (meant for every ~10 minutes):
  1. checks the paper quotes still resting against public trades printed after each quote was first
     placed and not counted by an earlier run (fill only when a print goes THROUGH our price, at most
     half its size)
  2. settles positions whose market has expired
  3. marks inventory, updates equity and the 20% drawdown pause
  4. unless paused / stale / past the expiry cutoff, works up to max_markets markets (held ones first,
     then crypto daily SOL > ETH > BTC, then stock/index binaries): a resting quote whose price is still
     within requote_tolerance is kept (with its remaining size), the rest are cancelled and re-placed
  5. writes hip4_paper.sqlite, events.jsonl, reports/latest.md and reports/YYYY-MM-DD.md
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mm_core as mc  # noqa: E402
import grading as gr  # noqa: E402
import market_rules as mr  # noqa: E402
from headline_tripwire import Tripwire  # noqa: E402

API = "https://api.hyperliquid.xyz/info"
YEAR = 365 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS runs(run_id INTEGER PRIMARY KEY, ts REAL, status TEXT, market INTEGER, market_name TEXT,
  fair REAL, bid REAL, ask REAL, book_bid REAL, book_ask REAL, quotes_posted INT, fills INT, position TEXT,
  cash REAL, inv_value REAL, equity REAL, realized REAL, unrealized REAL, fees REAL, note TEXT);
CREATE TABLE IF NOT EXISTS markets(outcome INTEGER PRIMARY KEY, spec TEXT, fee_mult REAL, description TEXT, first_seen REAL);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INT, outcome INT, side TEXT, px REAL,
  qty INT, remaining INT, purpose TEXT, placed_ms INTEGER, status TEXT, closed_ts REAL, fair REAL, width REAL,
  book_bid REAL, book_ask REAL);
CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INT, ts REAL, outcome INT, order_id INT,
  side TEXT, px REAL, qty INT, trade_tid TEXT, trade_px REAL, trade_time INTEGER, fee REAL, realized REAL,
  reduced INT, opened INT);
CREATE TABLE IF NOT EXISTS positions(outcome INTEGER PRIMARY KEY, side TEXT, qty INT, avg REAL);
CREATE TABLE IF NOT EXISTS settlements(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INT, ts REAL, outcome INT,
  yes_settle REAL, settle_px REAL, source TEXT, side TEXT, qty INT, avg REAL, payout REAL, fee REAL, realized REAL);
CREATE TABLE IF NOT EXISTS skips(run_id INT, ts REAL, outcome INT, reason TEXT);
CREATE TABLE IF NOT EXISTS headline_seen(link TEXT PRIMARY KEY, ts REAL, headline TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS run_markets(run_id INT, ts REAL, outcome INT, name TEXT, state TEXT, fair REAL,
  book_bid REAL, book_ask REAL, quotes TEXT, position TEXT, exposure REAL, reserved REAL, note TEXT);
CREATE TABLE IF NOT EXISTS marks(run_id INT, ts REAL, outcome INT, S REAL, sigma_realized REAL, sigma_implied REAL,
  sigma REAL, fair REAL, lo REAL, hi REAL, book_bid REAL, book_ask REAL, mid REAL, width REAL, fee_mult REAL);
"""


# ---------------------------------------------------------------- API
def post(body, retries=3, timeout=20):
    data = json.dumps(body).encode()
    for i in range(retries):
        try:
            req = urllib.request.Request(API, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except Exception as e:
            if i == retries - 1:
                sys.stderr.write(f"info error {body.get('type')} {body.get('coin', '')}: {e}\n")
                return None
            time.sleep(2 * (i + 1))


def top(book):
    if not book or not book.get("levels") or len(book["levels"]) < 2:
        return None
    bids, asks = book["levels"]
    return dict(bid=float(bids[0]["px"]) if bids else None, ask=float(asks[0]["px"]) if asks else None,
                time=int(book.get("time") or 0))


class Feed:
    """Live data for one run. Tests swap in a fake with the same methods."""

    def __init__(self):
        self._candles = {}

    def meta(self):
        return post({"type": "outcomeMeta"})

    def ctx(self):
        return post({"type": "spotMetaAndAssetCtxs"})

    def mids(self):
        m = post({"type": "allMids"})
        if m is None:
            return None
        m.update(post({"type": "allMids", "dex": "xyz"}) or {})
        return m

    def books(self, coins):
        with ThreadPoolExecutor(4) as ex:
            return dict(zip(coins, ex.map(lambda c: top(post({"type": "l2Book", "coin": c})), coins)))

    def trades(self, coin):
        return post({"type": "recentTrades", "coin": coin}) or []

    def settled(self, outcome):
        """settledOutcome: {"spec", "settleFraction", "details"} once a market has settled (pruned later)."""
        return post({"type": "settledOutcome", "outcome": int(outcome)})

    def earnings(self, symbol):
        return mr.fetch_earnings(symbol)

    def candles(self, coin, interval, start_ms, end_ms):
        key = (coin, interval, start_ms // 60000, end_ms // 60000)
        if key not in self._candles:
            self._candles[key] = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
                                                                         "startTime": start_ms, "endTime": end_ms}}) or []
        return self._candles[key]


# ---------------------------------------------------------------- ledger helpers
class Ledger:
    def __init__(self, path):
        self.dirty = set()      # state keys written since open (the daemon's light ticks look at this)
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        gr.ensure_schema(self.db)
        self.migrate()

    # columns added after the first ledgers were written (2026-12-29); old ledgers get them on open.
    # v3 (self-grading): marks record the learned width multiplier / vol weight; new grading tables (grading.SCHEMA).
    MIGRATIONS = {"runs": [("markets", "TEXT"), ("quotes_kept", "INT")],
                  "orders": [("kept_runs", "INT DEFAULT 0"), ("last_run_id", "INT")],
                  "marks": [("width_mult", "REAL"), ("vol_w", "REAL"), ("market_type", "TEXT"),
                            ("ref_source", "TEXT"), ("ref_gap", "REAL"), ("T_eff", "REAL"),
                            # v5 (inventory skew + trend-tilt A/B): fair_raw = model fair before the tilt; fair = after
                            ("fair_raw", "REAL"), ("trend_ret", "REAL"), ("tilt", "REAL"), ("ab_group", "TEXT"),
                            ("skew", "REAL")],
                  "fills": [("ab_group", "TEXT")],
                  "run_markets": [("skew", "REAL"), ("ab_group", "TEXT"), ("tilt", "REAL")]}
    SCHEMA_VERSION = 5

    def migrate(self):
        for table, cols in self.MIGRATIONS.items():
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, typ in cols:
                if name not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
        if self.get("schema_version", 1) < self.SCHEMA_VERSION:
            self.put("schema_version", self.SCHEMA_VERSION)
        self.db.commit()
        self.dirty.clear()

    def get(self, k, default=None):
        r = self.db.execute("SELECT value FROM state WHERE key=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k, v):
        self.dirty.add(k)
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (k, json.dumps(v)))

    def positions(self):
        return {r[0]: dict(outcome=r[0], side=r[1], qty=r[2], avg=r[3])
                for r in self.db.execute("SELECT outcome, side, qty, avg FROM positions WHERE qty>0")}

    def save_pos(self, p):
        if p["qty"]:
            self.db.execute("INSERT OR REPLACE INTO positions VALUES (?,?,?,?)", (p["outcome"], p["side"], p["qty"], p["avg"]))
        else:
            self.db.execute("DELETE FROM positions WHERE outcome=?", (p["outcome"],))

    def spec(self, oid):
        r = self.db.execute("SELECT spec, fee_mult FROM markets WHERE outcome=?", (oid,)).fetchone()
        return (json.loads(r[0]), r[1]) if r else (None, None)

    def remember_market(self, spec, fm, desc, now):
        self.db.execute("INSERT OR IGNORE INTO markets VALUES (?,?,?,?,?)", (spec["outcome"], json.dumps(spec), fm, desc, now))


def fmt_c(x):
    return "n/a" if x is None else f"{x*100:.1f}c"


def usd(x):
    return "n/a" if x is None else f"${x:+,.2f}"


def pos_str(p):
    return "flat" if not p or not p["qty"] else f"{p['qty']} {p['side']} @ {p['avg']*100:.1f}c"


# ---------------------------------------------------------------- settlement price
PROXY = "proxy"


def settle_fox(feed, spec, now):
    """Outfox VWAP market. 1) the on-chain result (settledOutcome.settleFraction, signed by the deployer) when
    the info API still has it; 2) otherwise a PROXY for Outfox's 60 s VWAP: the typical price (o+h+l+c)/4 of the
    HL perp's 1m candle that ends at expiry, compared with the strike. Outfox's own VWAP series is not
    reachable (outfox.trade answers HTTP 451 to the US-hosted sandbox / GitHub runners)."""
    fn = getattr(feed, "settled", None)
    r = fn(spec["outcome"]) if fn else None
    if r and r.get("settleFraction") is not None:
        try:
            return float(r["settleFraction"]), None, "settledOutcome settleFraction (Outfox, on-chain)"
        except (TypeError, ValueError):
            pass
    exp_ms = int(spec["expiry"] * 1000)
    win_ms = int((spec.get("avg_window_sec") or 60) * 1000)
    cs = feed.candles(spec["underlying"], "1m", exp_ms - win_ms - 5 * 60000, exp_ms + 5 * 60000)
    last = [c for c in cs if exp_ms - 60000 <= int(c["t"]) < exp_ms]
    if not last or now < spec["expiry"] + 5 * 60:
        return None, None, None
    c = max(last, key=lambda c: int(c["t"]))
    px = (float(c["o"]) + float(c["h"]) + float(c["l"]) + float(c["c"])) / 4
    return ((1.0 if px >= spec["strike"] else 0.0), px,
            f"{PROXY}: {spec['underlying']} 1m candle typical price ending {datetime.fromtimestamp(exp_ms/1000, timezone.utc):%Y-%m-%d %H:%M} UTC "
            f"(stands in for Outfox's {spec.get('avg_window_sec') or 60:g}s VWAP)")


def fox_reference(feed, spec, mid, now_ms, cfg):
    """Reference price for a fox market: the HL perp mid (PROXY for Outfox's 1 s VWAP of the same perp's trades)
    plus the measured gap between that mid and the size-weighted VWAP of the perp's recent public prints in the
    last averaging window (recentTrades returns only the last ~10 prints, so the gap is a spot check)."""
    win_ms = int((spec.get("avg_window_sec") or 60) * 1000)
    tr = [t for t in (feed.trades(spec["underlying"]) or []) if int(t.get("time", 0)) >= now_ms - win_ms]
    vol = sum(float(t["sz"]) for t in tr)
    gap = None
    if vol > 0 and mid:
        vwap = sum(float(t["px"]) * float(t["sz"]) for t in tr) / vol
        gap = vwap / mid - 1.0
    return dict(S=mid, source=f"{PROXY}: HL {spec['underlying']} perp mid (Outfox index = 1s VWAP of these perp trades)",
                gap=gap, n=len(tr))


def settle_yes(feed, spec, now):
    """YES settle value from the HL perp price at expiry: the open of the 1m candle starting at the
    expiry minute (proxy for the interpolated mark / 90s trade price). None if not available yet.
    Fox VWAP markets go through settle_fox."""
    if spec.get("settle") == "fox_vwap":
        return settle_fox(feed, spec, now)
    exp_ms = int(spec["expiry"] * 1000)
    cs = feed.candles(spec["underlying"], "1m", exp_ms - 5 * 60000, exp_ms + 10 * 60000)
    after = [c for c in cs if int(c["t"]) >= exp_ms]
    if after:
        c = min(after, key=lambda c: int(c["t"]))
        px, src = float(c["o"]), f"{spec['underlying']} 1m candle open {datetime.fromtimestamp(int(c['t'])/1000, timezone.utc):%Y-%m-%d %H:%M} UTC"
    else:
        before = [c for c in cs if int(c["t"]) < exp_ms]
        if not before or now < spec["expiry"] + 15 * 60:
            return None, None, None
        c = max(before, key=lambda c: int(c["t"]))
        px, src = float(c["c"]), f"{spec['underlying']} last 1m close before expiry"
    return (1.0 if px >= spec["strike"] else 0.0), px, src


# ---------------------------------------------------------------- one run
# state keys whose change must be saved even on a daemon "light" tick that changed nothing else
LIGHT_KEEP_KEYS = ("earnings_cache", "shock_until", "learning", "headline_pause:")
# events that make a light tick worth saving
LIGHT_KEEP_EVENTS = {"fill", "settle", "quote", "cancel", "drawdown_pause", "drawdown_resume", "shock_breaker",
                     "headline_pause", "self_grading"}


def run(data_dir, cfg, feed=None, now=None, log=print, light=False, only=None, grade=True, reports=True,
        headlines=True):
    """One run. The batch job calls it with the defaults. The daemon (hip4/daemon.py) calls it every few seconds:
      light=True    roll the ledger back (and write no events / reports) when the tick changed nothing worth keeping:
                    no fill, settlement, new or cancelled quote, pause, new peak or cached lookup
      only={oids}   work only these not-held markets (the last market selection) and skip the competition filter
      grade/reports/headlines=False  skip self-grading, the report files and the RSS/Gemini scan (pauses already
                    saved in the ledger still apply)"""
    feed = feed or Feed()
    os.makedirs(os.path.join(data_dir, "reports"), exist_ok=True)
    L = Ledger(os.path.join(data_dir, "hip4_paper.sqlite"))
    ev_path = os.path.join(data_dir, "events.jsonl")
    clock = time.time if now is None else lambda: now
    now = clock()
    now_ms = int(now * 1000)
    events = []

    def ev(kind, **kw):
        events.append(dict(ts=round(clock(), 3), kind=kind, **kw))

    if L.get("cash") is None:
        L.put("cash", cfg["capital_usd"]); L.put("peak_equity", cfg["capital_usd"]); L.put("pause_until", 0)
        L.put("started_at", datetime.fromtimestamp(now, timezone.utc).isoformat()); L.put("realized", 0.0); L.put("fees", 0.0)
        L.put("capital_usd", cfg["capital_usd"])
    run_id = L.db.execute("INSERT INTO runs(ts, status) VALUES (?, 'RUNNING')", (now,)).lastrowid
    cash, realized_tot, fees_tot = L.get("cash"), L.get("realized"), L.get("fees")
    positions = L.positions()
    status, note, chosen, quotes_posted, nfills = "OK", [], None, 0, 0
    fair_info, posted = {}, []
    comp_info = {}
    run_fills, run_settles, skip_reasons = [], [], {}

    meta, ctx, mids = feed.meta(), feed.ctx(), feed.mids()
    data_ok = bool(meta and ctx and mids is not None)
    outs = {o["outcome"]: o for o in (meta or {}).get("outcomes", [])}
    vol = {}
    for x in (ctx[1] if ctx and len(ctx) > 1 else []):
        c = str(x.get("coin", ""))
        if c.startswith("#"):
            vol[c] = float(x.get("dayNtlVlm") or 0)
    v24 = lambda oid: vol.get(f"#{oid}0", 0.0) + vol.get(f"#{oid}1", 0.0)

    # ---- 1. fills on the quotes still resting (placed by this or any earlier run)
    seen = L.get("trades_seen", {}) or {}
    open_orders = [dict(id=r[0], outcome=r[1], side=r[2], px=r[3], remaining=r[4], placed_ms=r[5], purpose=r[6])
                   for r in L.db.execute("SELECT id, outcome, side, px, remaining, placed_ms, purpose FROM orders WHERE status='open'")]
    for oid in sorted({o["outcome"] for o in open_orders}):
        oo = [o for o in open_orders if o["outcome"] == oid]
        coin = f"#{oid}0"
        trades = feed.trades(coin)
        fresh = mc.fresh_trades(trades, seen.get(coin))      # never count the same print twice
        since = max(min(o["placed_ms"] for o in oo), int((seen.get(coin) or [0])[0]))
        if trades and all(int(t["time"]) > since for t in trades):
            ev("trade_window_truncated", outcome=oid, note="every returned print is newer than our last check; older prints may be missed (conservative)")
        seen[coin] = mc.update_seen(trades, seen.get(coin))
        spec, fm = L.spec(oid)
        fm = fm or 1.0
        for f in mc.match_fills(oo, fresh, cfg):            # each order only fills on prints after its first placement
            p = positions.setdefault(oid, mc.empty_position(oid))
            res = mc.apply_fill(p, f["side"], f["px"], f["qty"], fm, cfg)
            cash += res["cash"]; realized_tot += res["realized"]; fees_tot += res["fee"]
            grp = mc.ab_group(oid, cfg)                       # trend-tilt A/B group, fixed per outcome
            L.db.execute("INSERT INTO fills(run_id, ts, outcome, order_id, side, px, qty, trade_tid, trade_px, trade_time, fee, realized, reduced, opened, ab_group)"
                         " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, now, oid, f["order_id"], f["side"], f["px"], f["qty"], str(f["trade_tid"]), f["trade_px"],
                          f["trade_time"], res["fee"], res["realized"], res["reduced"], res["opened"], grp))
            L.save_pos(p)
            nfills += 1
            run_fills.append(dict(outcome=oid, **f, fee=res["fee"], realized=res["realized"], ab_group=grp))
            ev("fill", outcome=oid, side=f["side"], px=f["px"], qty=f["qty"], trade_px=f["trade_px"], fee=round(res["fee"], 6),
               realized=round(res["realized"], 6), position=pos_str(p))
        for o in oo:
            if o["remaining"] <= 0:
                L.db.execute("UPDATE orders SET remaining=0, status='filled', closed_ts=? WHERE id=?", (now, o["id"]))
            else:
                L.db.execute("UPDATE orders SET remaining=? WHERE id=?", (o["remaining"], o["id"]))
    L.put("trades_seen", seen)

    # ---- 2. settlement
    for oid, p in list(positions.items()):
        spec, fm = L.spec(oid)
        if not p["qty"] or not spec or now < spec["expiry"] + cfg["settle_delay_sec"]:
            continue
        y, px, src = settle_yes(feed, spec, now)
        if y is None:
            note.append(f"#{oid} expired, settlement price not available yet")
            continue
        side, qty, avg = p["side"], p["qty"], p["avg"]
        res = mc.settle_position(p, y, fm or 1.0, cfg)
        cash += res["payout"] - res["fee"]; realized_tot += res["realized"]; fees_tot += res["fee"]
        L.db.execute("INSERT INTO settlements(run_id, ts, outcome, yes_settle, settle_px, source, side, qty, avg, payout, fee, realized)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (run_id, now, oid, y, px, src, side, qty, avg, res["payout"], res["fee"], res["realized"]))
        L.save_pos(p)
        run_settles.append(dict(outcome=oid, yes=y, px=px, side=side, qty=qty, **res))
        ev("settle", outcome=oid, yes_settle=y, settle_px=px, source=src, side=side, qty=qty, payout=round(res["payout"], 4),
           fee=round(res["fee"], 6), realized=round(res["realized"], 4))
    positions = {k: v for k, v in positions.items() if v["qty"]}

    # ---- 3. candidate books (held markets first) and marks
    cands = {}
    for oid, o in outs.items():
        spec, why = mc._spec(o, cfg)
        if spec is None:
            skip_reasons[why] = skip_reasons.get(why, 0) + 1
            continue
        held = oid in positions
        pre = None
        if not held:
            if spec["expiry"] <= now:
                pre = "expired"
            elif (spec["expiry"] - now) / 3600 < mc.min_hours_to_expiry(spec, cfg):
                pre = f"under {mc.min_hours_to_expiry(spec, cfg):g}h to expiry"
            elif v24(oid) < cfg["min_vol24_usd"]:
                pre = f"24h volume < ${cfg['min_vol24_usd']:,.0f}"
            elif spec["stock"] and not cfg["include_stocks"]:
                pre = "stocks disabled"
            elif not spec["stock"] and spec["underlying"] not in cfg["crypto_priority"]:
                pre = "crypto underlying not in list"
        if pre:
            skip_reasons[pre] = skip_reasons.get(pre, 0) + 1
            continue
        cands[oid] = (spec, o)
    for oid in positions:   # held but delisted: keep the stored spec
        if oid not in cands:
            spec, _ = L.spec(oid)
            if spec:
                cands[oid] = (spec, outs.get(oid, {"outcome": oid, "description": ""}))
    books = feed.books([f"#{oid}0" for oid in cands]) if data_ok and cands else {}
    book = {oid: books.get(f"#{oid}0") for oid in cands}

    inv_value, unreal = 0.0, 0.0
    for oid, p in positions.items():
        b = book.get(oid)
        bad = mc.book_problem(b, cfg)
        mid = (b["bid"] + b["ask"]) / 2 if not bad else None
        mv = mc.mark_value(p, mid)
        if mv is None:
            mv = mc.exposure(p); note.append(f"#{oid} {bad}; marked at cost")
        inv_value += mv; unreal += mv - mc.exposure(p)
    equity = cash + inv_value

    # ---- 4. drawdown
    st = dict(peak_equity=L.get("peak_equity"), pause_until=L.get("pause_until"))
    peak0 = st["peak_equity"] or 0.0
    dd = mc.drawdown_check(st, equity, now, cfg)
    L.put("peak_equity", st["peak_equity"]); L.put("pause_until", st["pause_until"])
    if dd == "triggered":
        ev("drawdown_pause", equity=round(equity, 4), peak=round(st["peak_equity"], 4),
           until=datetime.fromtimestamp(st["pause_until"], timezone.utc).isoformat())
    if dd == "resumed":
        ev("drawdown_resume", equity=round(equity, 4))

    # ---- 5. work up to max_markets markets; keep / cancel / place against the resting paper orders
    resting = {}
    for r in L.db.execute("SELECT id, outcome, side, px, remaining, purpose, placed_ms FROM orders WHERE status='open'"):
        resting.setdefault(r[1], []).append(dict(id=r[0], outcome=r[1], side=r[2], px=r[3], remaining=r[4], purpose=r[5], placed_ms=r[6]))
    worked = {}      # oid -> per-market record (in working order); markets not here get every resting order cancelled
    stale = []
    resting_specs = {oid: L.spec(oid)[0] for oid in resting}
    underlyings = {spec["underlying"] for spec, _ in cands.values()}
    underlyings.update(spec["underlying"] for spec in resting_specs.values() if spec)
    tripwire = Tripwire(L, cfg, clock, ev, underlyings, scan=headlines)
    headline_blocks = set()
    # exit guard memory: last closing-quote price per held market, dropped once the position is flat or flips side
    exit_last = {k: v for k, v in (L.get("exit_last", {}) or {}).items()
                 if int(k) in positions and v.get("pos_side") == positions[int(k)]["side"]}

    def skip(oid, why, key=None):
        skip_reasons[key or why] = skip_reasons.get(key or why, 0) + 1
        L.db.execute("INSERT INTO skips VALUES (?,?,?,?)", (run_id, now, oid, why))

    def check_headlines(oid, spec):
        pause = tripwire.check(spec["underlying"])
        if not pause or oid in headline_blocks:
            return
        headline_blocks.add(oid)
        until = datetime.fromtimestamp(pause["until"], timezone.utc)
        # headline_pause is logged once by the tripwire when the pause starts; while it lasts the skip/note is enough.
        text = f"{pause['headline']} — {pause['reason']}".replace("`", "'").replace("|", "/")
        why = f"headline tripwire: opening quotes paused until {until:%Y-%m-%d %H:%M} UTC; `{text}`"
        skip(oid, why, "headline tripwire")
        note.append(f"#{oid} {why}")

    # Resting markets may drop out of the ranking or fail another filter before we price them again.
    for oid, spec in resting_specs.items():
        if spec:
            check_headlines(oid, spec)

    if not data_ok:
        status = "NO_DATA"; note.append("info API returned no outcomeMeta / ctx / mids; no quotes this run")
    elif dd in ("paused", "triggered"):
        status = "PAUSED"; note.append(f"drawdown pause until {datetime.fromtimestamp(st['pause_until'], timezone.utc):%Y-%m-%d %H:%M} UTC")
    else:
        held = [oid for oid in positions if oid in cands]
        rest = sorted([oid for oid in cands if oid not in positions], key=lambda oid: mc.candidate_rank(cands[oid][0], v24(oid), cfg))
        if only is not None:
            rest = [oid for oid in rest if oid in only]
        elif cfg.get("comp_enabled", True):
            rest, comp_info = competition_filter(feed, cfg, rest, cands, book, v24, now, now_ms, skip, ev)
        total_exp = sum(mc.exposure(p) for p in positions.values())
        reserved = 0.0     # buying notional of the orders already kept / placed this run, all markets
        slots, evaluated = 0, 0
        rule_cache = {}

        for oid in held + rest:
            is_held = oid in positions
            if not is_held and slots >= cfg["max_markets"]:
                break
            spec, o = cands[oid]
            b = book.get(oid)
            p = positions.get(oid, mc.empty_position(oid))
            why = mc.eligibility(spec, None, b, v24(oid), now, cfg, held=is_held)
            if why:
                skip(oid, why); continue
            # stale guard: book time and mark must be fresh (per market)
            S = mids.get(spec["underlying"])
            if S is None or not b or not b.get("time") or now_ms - b["time"] > cfg["stale_sec"] * 1000:
                skip(oid, "stale or missing book/mark: quotes cancelled", "stale or missing book/mark")
                stale.append(oid); note.append(f"#{oid} stale or missing book/mark: quotes cancelled")
                if is_held:
                    slots += 1
                    worked[oid] = dict(oid=oid, spec=spec, state="stale", pos=p, want=[], keep=[], place=[], fair=None, notes=[])
                continue
            S = float(S)
            if now >= mc.quote_cutoff(spec, cfg):
                if is_held:
                    slots += 1
                    note.append(f"#{oid} past the quote cutoff; holding to settlement")
                    worked[oid] = dict(oid=oid, spec=spec, state="hold to settlement", pos=p, want=[], keep=[], place=[], fair=None, notes=[])
                else:
                    skip(oid, "past quote cutoff")
                continue
            # fox VWAP dailies: no new opening quotes (or top-ups) in the last fox_no_open_min minutes
            fox_late = mc.is_fox(spec) and spec["expiry"] - now < cfg.get("fox_no_open_min", 60) * 60
            if fox_late and not is_held:
                skip(oid, f"fox: under {cfg.get('fox_no_open_min', 60):g} min to expiry, no opening quotes",
                     "fox: last hour, no opening quotes")
                continue
            # market-type rules: US hours / earnings / macro releases / shock breaker block opening quotes only
            rule_block, extra_w = (rule_check(L, feed, cfg, oid, spec, b, now, ev, rule_cache) if cfg.get("rules_enabled", True)
                                   else (None, 0.0))
            if rule_block and not is_held:
                skip(oid, rule_block[1], rule_block[0]); continue
            if rule_block:
                note.append(f"#{oid} {rule_block[1]}: closing quotes only")
            if not is_held:
                evaluated += 1
                if evaluated > cfg.get("max_new_market_evals", 12):
                    break
            T = mc.effective_T(spec, now)          # averaging-adjusted for fox VWAP markets
            ref = fox_reference(feed, spec, S, now_ms, cfg) if spec.get("settle") == "fox_vwap" else None
            hrs = feed.candles(spec["underlying"], "1h", now_ms - 7 * 86400 * 1000, now_ms)
            s_real = mc.realized_vol_from_closes([float(c["c"]) for c in hrs]) if hrs else None
            # book-implied sigma from the busiest two-sided same-underlying market (mid 5-95c)
            s_imp = None
            peers = sorted([q for q in cands if cands[q][0]["underlying"] == spec["underlying"]
                            and mc.book_problem(book.get(q), cfg) is None
                            and 0.05 <= (book[q]["bid"] + book[q]["ask"]) / 2 <= 0.95 and cands[q][0]["expiry"] > now],
                           key=lambda q: -v24(q))
            if peers:
                q = peers[0]; ps = cands[q][0]
                s_imp = mc.implied_vol((book[q]["bid"] + book[q]["ask"]) / 2, S, ps["strike"], mc.effective_T(ps, now))
            mtype = gr.market_type(spec)
            lp = gr.learned(L.get("learning"), cfg, mtype)        # width x1.0 / configured vol weight until a gate is met
            sig = mc.blend_sigma(s_real, s_imp, spec["stock"], dict(cfg, vol_realized_weight=lp["vol_w"]))
            if not sig:
                skip(oid, "no volatility estimate"); continue
            fv = mc.fair_value(S, spec["strike"], sig, T, cfg)
            # trend-tilt A/B test: group B leans fair toward the perp's recent move (capped); group A is the control
            grp = mc.ab_group(oid, cfg)
            fair_raw, t_ret, tilt = fv["fair"], None, 0.0
            if cfg.get("trend_tilt_enabled", True):
                win = float(cfg.get("trend_window_min", 30))
                tk = ("trend", spec["underlying"])
                if tk not in rule_cache:
                    rule_cache[tk] = mc.trend_return(feed.candles(spec["underlying"], "1m", now_ms - int((win + 4) * 60000), now_ms),
                                                     S, now, win)
                t_ret = rule_cache[tk]
                if grp == "B":
                    tilt = mc.trend_tilt(S, spec["strike"], sig, T, t_ret, fair_raw, cfg)
            if tilt:
                fv = dict(fv, fair=fair_raw + tilt, lo=min(max(fv["lo"] + tilt, 0.0), 1.0), hi=min(max(fv["hi"] + tilt, 0.0), 1.0))
            bad = mc.book_problem(b, cfg)   # only a held market gets here with a bad book (eligibility skips the rest)
            two_sided = b.get("bid") is not None and b.get("ask") is not None
            mid = (b["bid"] + b["ask"]) / 2 if two_sided else None
            spread = b["ask"] - b["bid"] if not bad else None   # a placeholder spread would blow up the width
            w = max(cfg["min_half_width"], mc.half_width(spread, fv["band"], cfg) * lp["width_mult"]) + extra_w
            skew = mc.inventory_skew(p, w, cfg)     # lean both quotes toward offloading a held position (0 when flat)
            if bad:
                skip_reasons[f"held market: {bad} (reduce only)"] = skip_reasons.get(f"held market: {bad} (reduce only)", 0) + 1
                note.append(f"#{oid} {bad}: no opening quotes or top-ups, reduce only; we leave it once flat")
                ev("bad_book", outcome=oid, reason=bad, book=[b.get("bid"), b.get("ask")])
            fm = mc.fee_mult(o, cfg) if o.get("name") else (L.spec(oid)[1] or 1.0)
            L.db.execute("INSERT INTO marks(run_id, ts, outcome, S, sigma_realized, sigma_implied, sigma, fair, lo, hi, book_bid, book_ask,"
                         " mid, width, fee_mult, width_mult, vol_w, market_type, ref_source, ref_gap, T_eff, fair_raw, trend_ret, tilt,"
                         " ab_group, skew) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, now, oid, S, s_real, s_imp, sig, fv["fair"], fv["lo"], fv["hi"], b.get("bid"), b.get("ask"), mid, w, fm,
                          lp["width_mult"], lp["vol_w"], mtype, (ref or {}).get("source", "HL perp mid"), (ref or {}).get("gap"), T,
                          fair_raw, t_ret, tilt, grp, skew))
            L.remember_market(spec, fm, o.get("description", ""), now)   # so a priced-but-skipped market can be calibrated
            if not is_held and abs(fv["fair"] - mid) > cfg["max_model_gap"]:
                skip(oid, f"model {fv['fair']*100:.1f}c vs mid {mid*100:.1f}c (gap > {cfg['max_model_gap']*100:.0f}c)",
                     f"model vs mid gap > {cfg['max_model_gap']*100:.0f}c")
                continue
            budget = max(0.0, min(cash - reserved, cfg.get("max_total_exposure_usd", cfg["capital_usd"]) - total_exp - reserved))
            want, notes = mc.desired_orders(spec, p, fv["fair"] + skew, w, b, budget, cfg, book_ok=bad is None)
            if want and oid not in headline_blocks:
                check_headlines(oid, spec)
            if oid in headline_blocks and not is_held:
                continue
            if rule_block or oid in headline_blocks:
                want = [d for d in want if d["purpose"] == "reduce"]      # no top-up while a rule blocks opening
            if fox_late:
                want = [d for d in want if d["purpose"] == "reduce"]      # fox: closing quotes only in the last hour
            guard = exit_guard(L, cfg, oid, spec, p, want, now, headline_blocks, exit_last, run_id) if is_held else None
            if not is_held and not want:
                skip(oid, "no quotes fit: " + ("; ".join(notes) or "none"), "no quotes fit the budget/caps")
                continue
            note += [f"#{oid} {n}" for n in notes]
            keep, cancel, place = mc.reconcile(resting.get(oid, []), want, cfg)
            reserved += sum(mc.buy_notional(e, p) for e, _ in keep) + sum(mc.buy_notional(d, p) for d in place)
            slots += 1
            L.remember_market(spec, fm, o.get("description", ""), now)
            worked[oid] = dict(oid=oid, spec=spec, state="reduce only (bad book)" if bad else ("reduce" if p["qty"] else "quote"),
                               pos=p, want=want, keep=keep, place=place, notes=notes, guard=guard,
                               fair=dict(fair=fv["fair"], lo=fv["lo"], hi=fv["hi"], S=S, sigma=sig, s_real=s_real, s_imp=s_imp,
                                         w=w, bid=b.get("bid"), ask=b.get("ask"), fm=fm, wm=lp["width_mult"], vw=lp["vol_w"],
                                         ref=ref, comp=comp_info.get(oid), mtype=mtype, skew=skew, group=grp, tilt=tilt,
                                         trend_ret=t_ret, fair_raw=fair_raw))
        # A later feed can flag an earlier market in a multi-asset story.
        for oid, m in list(worked.items()):
            if not m["want"] or oid in headline_blocks:
                continue
            check_headlines(oid, m["spec"])
            if oid in headline_blocks:
                if oid not in positions:
                    del worked[oid]
                else:
                    m["want"] = [d for d in m["want"] if d["purpose"] == "reduce"]
                    m["guard"] = exit_guard(L, cfg, oid, m["spec"], m["pos"], m["want"], now, headline_blocks, exit_last, run_id)
                    m["keep"], _, m["place"] = mc.reconcile(resting.get(oid, []), m["want"], cfg)
        if not worked:
            if stale:
                status = "STALE"
            elif status == "OK":
                status = "NO_MARKET"; note.append("no market passed the filters")

    # A trade during the news checks cannot fill a quote we have not placed yet.
    placed_ms = int(clock() * 1000)
    # cancel every resting order not kept; place the new ones
    kept_ids = {e["id"] for m in worked.values() for e, _ in m["keep"]}
    n_cancel = 0
    for oid, oo in resting.items():
        for e in oo:
            if e["id"] in kept_ids:
                continue
            L.db.execute("UPDATE orders SET status='cancelled', closed_ts=? WHERE id=?", (now, e["id"]))
            n_cancel += 1
    if n_cancel:
        ev("cancel", n=n_cancel, reason="price moved past the re-quote tolerance, purpose/size changed, market left, or no quotes this run")
    posted, kept = [], []
    for oid, m in worked.items():
        f_ = m["fair"] or {}
        for e, d in m["keep"]:
            L.db.execute("UPDATE orders SET kept_runs=COALESCE(kept_runs,0)+1, last_run_id=? WHERE id=?", (run_id, e["id"]))
            q = dict(outcome=oid, side=e["side"], px=e["px"], qty=e["remaining"], purpose=e["purpose"], kept=True, order_id=e["id"])
            kept.append(q)
            ev("quote_kept", outcome=oid, order_id=e["id"], side=e["side"], px=e["px"], remaining=e["remaining"],
               purpose=e["purpose"], desired_px=d["px"])
        for d in m["place"]:
            cur = L.db.execute("INSERT INTO orders(run_id, outcome, side, px, qty, remaining, purpose, placed_ms, status, fair, width, book_bid, book_ask, kept_runs, last_run_id)"
                               " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                               (run_id, oid, d["side"], d["px"], d["qty"], d["qty"], d["purpose"], placed_ms, "open", f_.get("fair"), f_.get("w"),
                                f_.get("bid"), f_.get("ask"), run_id))
            q = dict(outcome=oid, side=d["side"], px=d["px"], qty=d["qty"], purpose=d["purpose"], kept=False, order_id=cur.lastrowid)
            posted.append(q)
            ev("quote", outcome=oid, side=d["side"], px=d["px"], qty=d["qty"], purpose=d["purpose"],
               fair=round(f_.get("fair") or 0, 4), width=round(f_.get("w") or 0, 4), book=[f_.get("bid"), f_.get("ask")])
        m["quotes"] = [q for q in kept + posted if q["outcome"] == oid]
        g = m.get("guard")
        if g:
            g["text"] = exit_guard_text(g)
            m["notes"].append(g["text"]); note.append(f"#{oid} {g['text']}")
            ev("exit_guard", outcome=oid, side=g["side"], action=g["reason"], wanted_px=g["wanted"], px=g["px"],
               prev_px=g["prev"], windows=g["windows"], text=g["text"])
        red = next((q for q in m["quotes"] if q["purpose"] == "reduce"), None)
        if red and oid in positions:
            old = exit_last.get(str(oid))
            iv = cfg.get("exit_step_interval_sec", 0) or 0
            # the anchor the next step is measured from: every run in batch mode; in the daemon at most every iv s,
            # unless the side changed or the quote backed off (a less aggressive anchor is always safe)
            if (iv <= 0 or not old or old.get("side") != red["side"] or old.get("pos_side") != positions[oid]["side"]
                    or now - (old.get("ts") or 0) >= iv or mc.more_aggressive(red["side"], old["px"], red["px"])):
                exit_last[str(oid)] = dict(side=red["side"], px=red["px"], pos_side=positions[oid]["side"], run_id=run_id, ts=now)
    if data_ok:
        L.put("exit_last", exit_last)
    resting_now = kept + posted
    quotes_posted = len(posted)
    chosen = next(iter(worked), None) or (stale[0] if stale else None)
    for oid, m in worked.items():
        p = positions.get(oid, mc.empty_position(oid))
        f_ = m["fair"] or {}
        L.db.execute("INSERT INTO run_markets(run_id, ts, outcome, name, state, fair, book_bid, book_ask, quotes, position, exposure,"
                     " reserved, note, skew, ab_group, tilt) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (run_id, now, oid, market_name(m["spec"]), m["state"], f_.get("fair"), f_.get("bid"), f_.get("ask"),
                      quotes_str(m["quotes"]), pos_str(p), mc.exposure(p), sum(mc.buy_notional(q, p, q["qty"]) for q in m["quotes"]),
                      "; ".join(m["notes"])[:300], f_.get("skew"), mc.ab_group(oid, cfg), f_.get("tilt")))

    # ---- 6. save run + reports
    L.put("cash", cash); L.put("realized", realized_tot); L.put("fees", fees_tot)
    spec_c = cands.get(chosen, (None, {}))[0] if chosen in cands else None
    names = [f"#{oid} {market_name(m['spec'])}" for oid, m in worked.items()]
    mname = (market_name(spec_c) + "".join(f"; {n}" for n in names[1:])) if spec_c else ""
    first = worked.get(chosen, {}) if chosen else {}
    fair_info = first.get("fair") or {}
    p_all = "; ".join(f"#{k} {pos_str(v)}" for k, v in positions.items()) or "flat"
    fq = first.get("quotes", [])
    qb = next((d["px"] for d in fq if d["side"] == "bid"), None)
    qa = next((d["px"] for d in fq if d["side"] == "ask"), None)
    mk_json = json.dumps([dict(outcome=oid, state=m["state"], quotes=quotes_str(m["quotes"]), fair=(m["fair"] or {}).get("fair"))
                          for oid, m in worked.items()])
    L.db.execute("""UPDATE runs SET status=?, market=?, market_name=?, fair=?, bid=?, ask=?, book_bid=?, book_ask=?, quotes_posted=?,
                    fills=?, position=?, cash=?, inv_value=?, equity=?, realized=?, unrealized=?, fees=?, note=?, markets=?, quotes_kept=?
                    WHERE run_id=?""",
                 (status, chosen, mname, fair_info.get("fair"), qb, qa, fair_info.get("bid"), fair_info.get("ask"), quotes_posted,
                  nfills, p_all, cash, inv_value, equity, realized_tot, unreal, fees_tot, "; ".join(note)[:500], mk_json, len(kept), run_id))
    # ---- 6a. self-grading + gated tuning (never breaks the run: errors go to the event log)
    grade_sum = {}
    try:
        if grade:
            grade_sum = gr.grade(L, feed, cfg, now, run_id, ev, outs=outs, settle_fn=settle_yes)
        if grade_sum.get("new_fills") or grade_sum.get("graded") or grade_sum.get("calibrated"):
            ev("self_grading", **{k: v for k, v in grade_sum.items() if k != "changes"})
    except Exception:
        ev("grading_error", error=traceback.format_exc()[-1200:])
    top_skips = dict(sorted(skip_reasons.items(), key=lambda kv: -kv[1])[:8])
    for k, v in skip_reasons.items():   # always show the book-guard counts, even when outside the top 8
        if "book" in k or "spread" in k or k.startswith(RULE_KEYS) or k.startswith("competition"):
            top_skips.setdefault(k, v)
    ev("run", run_id=run_id, status=status, market=chosen, markets=list(worked), quotes_new=quotes_posted, quotes_kept=len(kept),
       fills=nfills, equity=round(equity, 4), cash=round(cash, 4), realized=round(realized_tot, 4), unrealized=round(unreal, 4),
       fees=round(fees_tot, 6), skips=top_skips)
    changed = bool(nfills or run_settles or posted or n_cancel or dd in ("triggered", "resumed")
                   or (st["peak_equity"] or 0.0) > peak0 + 1e-9
                   or any(e["kind"] in LIGHT_KEEP_EVENTS for e in events)
                   or any(k.startswith(LIGHT_KEEP_KEYS) for k in L.dirty))
    persisted = not light or changed
    if not persisted:
        L.db.rollback()     # nothing happened: keep the ledger (and the report tables) small
        L.db.close()
        return dict(run_id=None, status=status, market=chosen, markets=list(worked), quotes=resting_now, new_quotes=posted,
                    kept_quotes=kept, fills=nfills, equity=equity, skips=top_skips, persisted=False, positions=len(positions))
    L.db.commit()
    with open(ev_path, "a") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    if reports:
        write_reports(L, data_dir, cfg, now, dict(run_id=run_id, status=status, worked=worked, fills=run_fills, settles=run_settles,
                                                  positions=positions, cash=cash, inv_value=inv_value, equity=equity,
                                                  realized=realized_tot, unreal=unreal, fees=fees_tot, note=note, skips=top_skips,
                                                  dd=dd, outs=outs, posted=posted, kept=kept, comp=comp_info,
                                                  headlines=tripwire.summary()))
    L.db.close()
    if tripwire.checked:
        errors = sum(e["kind"] == "headline_error" for e in events)
        log(f"headlines: assets={len(tripwire.checked)} checked={tripwire.n_checked} calls={tripwire.calls} "
            f"flagged={tripwire.n_flagged} capped={tripwire.n_capped} paused={len(headline_blocks)} errors={errors}")
    log(f"run {run_id}: {status} markets={list(worked)} new={quotes_posted} kept={len(kept)} fills={nfills} equity={equity:.4f}")
    return dict(run_id=run_id, status=status, market=chosen, markets=list(worked), quotes=resting_now, new_quotes=posted,
                kept_quotes=kept, fills=nfills, equity=equity, skips=top_skips, persisted=True, positions=len(positions))


def competition_filter(feed, cfg, rest, cands, book, v24, now, now_ms, skip, ev):
    """Drop not-held markets that fail eligibility or the competition filter; rank the rest by opportunity score
    (higher first, the old SOL > ETH > BTC > stocks order breaks ties). Returns (ranked oids, {oid: info})."""
    elig = []
    for oid in rest:
        why = mc.eligibility(cands[oid][0], None, book.get(oid), v24(oid), now, cfg, held=False)
        if why:
            skip(oid, why)
        else:
            elig.append(oid)
    cap = int(cfg.get("comp_max_markets", 30))
    for oid in elig[cap:]:
        skip(oid, f"competition: not scored (over {cap} markets this run)", "competition: not scored")
    elig = elig[:cap]
    coins = [c for oid in elig for c in (f"#{oid}0", f"#{oid}1")]
    with ThreadPoolExecutor(4) as ex:
        tr = dict(zip(coins, ex.map(feed.trades, coins)))
    info, keep = {}, []
    for i, oid in enumerate(elig):
        c = mc.competition(tr.get(f"#{oid}0") or [], tr.get(f"#{oid}1") or [], book.get(oid), v24(oid), now_ms, cfg)
        info[oid] = c
        if c["skip"]:
            skip(oid, f"{c['skip']} (spread {(c['spread'] or 0)*100:.1f}c, competitors {c['competitors']})", c["skip"])
        else:
            keep.append((-c["score"], i, oid))
    keep.sort()
    if info:
        ev("competition", markets=[dict(outcome=oid, score=c["score"], spread=c["spread"], competitors=c["competitors"],
                                        known_bots=c["known_bots"], two_sided=c["two_sided"], prints=c["prints"],
                                        skip=c["skip"]) for oid, c in info.items()])
    return [oid for _, _, oid in keep], info


RULE_KEYS = ("US hours", "earnings", "macro", "shock breaker", "calendar", "headline tripwire")


def rule_check(L, feed, cfg, oid, spec, book, now, ev, cache):
    """((skip key, detail) or None, extra half-width) for this market now. Blocks opening quotes only."""
    und = spec["underlying"]
    cls = mr.underlying_class(und)
    extra = 0.0
    # a) US regular hours for stock/index markets
    if spec.get("stock") and cls in cfg.get("us_hours_classes", []):
        ses = mr.us_session(now)
        if not ses["known"] and cfg.get("calendar_out_of_range_blocks", True):
            return ("calendar: NYSE table out of range", "NYSE calendar has no table for this year"), 0.0
        if not ses["is_open"]:
            return (f"US hours: {ses['reason']}", f"outside US regular hours ({ses['reason']})"), 0.0
        if ses["minutes_since_open"] is not None and ses["minutes_since_open"] < cfg.get("us_open_extra_width_min", 30):
            extra = cfg.get("us_open_extra_width", 0.0)
    # b) earnings (single stocks)
    if cls == "single_stock" and cfg.get("earnings_enabled", True):
        t = mr.ticker_of(und)
        if t not in cache:
            ec = L.get("earnings_cache", {}) or {}
            hit = ec.get(t)
            if hit and now - hit.get("ts", 0) < cfg.get("earnings_cache_hours", 12) * 3600 and hit.get("ok"):
                info = hit
            else:
                fn = getattr(feed, "earnings", None)
                info = fn(t) if fn else None
                if info is not None:
                    ec[t] = dict(info, ts=now); L.put("earnings_cache", ec)
            cache[t] = info
        why = mr.earnings_block(cache[t], now, cfg)
        if why:
            key = "earnings: blackout" if "blackout" in why else "earnings: date unknown"
            return (key, f"{mr.ticker_of(und)} {why}"), 0.0
    # c) scheduled macro releases
    if cls in cfg.get("macro_classes", []):
        why = mr.macro_block(now, cfg)
        if why:
            return ("macro: release window" if why.startswith("macro release") else "calendar: macro table out of range", why), 0.0
    # d) shock breaker
    if cfg.get("shock_enabled", True):
        sh = L.get("shock_until", {}) or {}
        cur = sh.get(str(oid))
        if cur and now < cur[0]:
            return ("shock breaker: pause", f"shock breaker until {datetime.fromtimestamp(cur[0], timezone.utc):%H:%M} UTC ({cur[1]})"), 0.0
        trip = None
        win = cfg["shock_window_min"]
        ck = ("perp", und)
        if ck not in cache:
            now_ms = int(now * 1000)
            cache[ck] = mr.perp_move(feed.candles(und, "1m", now_ms - int((win + 1) * 60000), now_ms), now, win)
        mv, thr = cache[ck], mr.shock_threshold(cls, cfg)
        if mv is not None and mv > thr + 1e-12:
            trip = f"{und} perp moved {mv*100:.2f}% in {win:g} min (> {thr*100:g}%)"
        if trip is None and book and book.get("bid") is not None and book.get("ask") is not None:
            rec = [r[0] for r in L.db.execute("SELECT book_ask-book_bid FROM marks WHERE outcome=? AND ts>=? AND ts<? "
                                               "AND book_bid IS NOT NULL AND book_ask IS NOT NULL",
                                               (oid, now - cfg["shock_spread_lookback_min"] * 60, now))]
            r = mr.spread_jump(book["ask"] - book["bid"], rec, cfg)
            if r:
                trip = f"book spread {(book['ask']-book['bid'])*100:.1f}c is {r:.1f}x its recent median"
        if trip:
            until = now + cfg["shock_pause_min"] * 60
            sh[str(oid)] = [until, trip]
            L.put("shock_until", {k: v for k, v in sh.items() if v[0] > now})
            ev("shock_breaker", outcome=oid, reason=trip, until=datetime.fromtimestamp(until, timezone.utc).isoformat())
            return ("shock breaker: tripped", f"shock breaker: {trip}; opening quotes off for {cfg['shock_pause_min']:g} min"), 0.0
    return None, extra


def exit_windows(L, cfg, oid, spec, now, headline_blocks):
    """Volatile windows on this market now, in which a closing quote may not get more aggressive."""
    out = []
    cls = mr.underlying_class(spec["underlying"])
    if cfg.get("rules_enabled", True):
        if spec.get("stock") and cls in cfg.get("us_hours_classes", []):
            ses = mr.us_session(now)
            mins = cfg.get("us_open_extra_width_min", 30)
            if ses["is_open"] and ses["minutes_since_open"] is not None and ses["minutes_since_open"] < mins:
                out.append(f"US open first {mins:g} min")
        if cfg.get("shock_enabled", True):
            cur = (L.get("shock_until", {}) or {}).get(str(oid))
            if cur and now < cur[0]:
                out.append("shock breaker pause")
        if cls in cfg.get("macro_classes", []):
            why = mr.macro_block(now, cfg)
            if why and why.startswith("macro release"):
                out.append("macro release pause")
    if oid in headline_blocks:
        out.append("headline pause")
    return out


def prev_close_px(L, exit_last, oid, side, pos, run_id):
    """Price of the previous closing quote on this market for this position, or None."""
    e = exit_last.get(str(oid))
    if e:
        return e["px"] if e.get("side") == side and e.get("pos_side") == pos["side"] else None
    # ledgers from before the guard: the closing order that rested in the run just before this one
    r = L.db.execute("SELECT px FROM orders WHERE outcome=? AND purpose='reduce' AND side=? AND last_run_id=? "
                     "ORDER BY id DESC LIMIT 1", (oid, side, run_id - 1)).fetchone()
    return r[0] if r else None


def exit_guard(L, cfg, oid, spec, pos, want, now, headline_blocks, exit_last, run_id):
    """Apply the exit guard to this market's closing quote in `want` (in place). Returns what it changed, or None."""
    d = next((x for x in want if x["purpose"] == "reduce"), None)
    if d is None or not pos.get("qty"):
        return None
    base = d.setdefault("want_px", d["px"])      # the normal price (kept so a second pass starts from it)
    d["px"] = base
    if not cfg.get("exit_guard_enabled", True) or spec["expiry"] - now < cfg.get("exit_guard_expiry_min", 30) * 60:
        return None
    windows = exit_windows(L, cfg, oid, spec, now, headline_blocks)
    prev = prev_close_px(L, exit_last, oid, d["side"], pos, run_id)
    px, reason = mc.guard_exit_price(d["side"], base, prev, bool(windows), cfg)
    d["px"] = px
    if reason is None:
        return None
    return dict(side=d["side"], wanted=base, px=px, prev=prev, reason=reason, windows=windows)


def exit_guard_text(g):
    why = ", ".join(g["windows"])
    if g["reason"] == "held":
        return f"exit guard: held {g['side']} at {fmt_c(g['px'])} (wanted {fmt_c(g['wanted'])}; {why})"
    if g["reason"] == "wider":
        return f"exit guard: widened {g['side']} to {fmt_c(g['px'])} (wanted {fmt_c(g['wanted'])}; no previous closing quote; {why})"
    return (f"exit guard: step-limited {g['side']} to {fmt_c(g['px'])} (wanted {fmt_c(g['wanted'])}; "
            f"previous {fmt_c(g['prev'])}, max step)")


def rules_line(cfg, now, L):
    """One report line: US session, next macro release, active shock pauses."""
    ses = mr.us_session(now)
    us = "open" if ses["is_open"] else f"closed ({ses['reason']})"
    nxt = next(((n, t) for n, t in mr.MACRO_EVENTS if t + cfg["macro_pause_after_min"] * 60 >= now
                and (not cfg.get("macro_event_kinds") or n in cfg["macro_event_kinds"])), None)
    nx = (f"{nxt[0]} {datetime.fromtimestamp(nxt[1], timezone.utc).astimezone(mr.ET):%Y-%m-%d %H:%M} ET" if nxt else "none in table")
    sh = {k: v for k, v in (L.get("shock_until", {}) or {}).items() if v[0] > now}
    shs = "; ".join(f"#{k} until {datetime.fromtimestamp(v[0], timezone.utc):%H:%M} UTC ({v[1]})" for k, v in sh.items()) or "none"
    return (f"- **Trading rules:** {'on' if cfg.get('rules_enabled', True) else 'OFF'}; US regular session {us}; "
            f"next macro release {nx} (crypto/index pause ±{cfg['macro_pause_before_min']:g}/{cfg['macro_pause_after_min']:g} min); "
            f"shock pauses: {shs}")


def quotes_str(qs):
    return ", ".join(f"{q['side']} {q['qty']} @ {q['px']*100:.1f}c ({q['purpose']}{', kept' if q.get('kept') else ''})" for q in qs) or "none"


def market_name(spec):
    if not spec:
        return ""
    exp = datetime.fromtimestamp(spec["expiry"], timezone.utc)
    kind = "daily" if spec["kind"] == "Recurring" else spec.get("venue", "")
    if spec.get("settle") == "fox_vwap":
        kind = f"fox {spec.get('avg_window_sec') or 60:g}s VWAP"
    return f"{spec['underlying']} >= {spec['strike']:g} at {exp:%m-%d %H:%M} UTC ({kind})"


# ---------------------------------------------------------------- reports
def write_reports(L, data_dir, cfg, now, r):
    cap = cfg["capital_usd"]
    ts = datetime.fromtimestamp(now, timezone.utc)
    lines = [f"# HIP-4 paper market-maker: latest run", "",
             f"Run {r['run_id']} at {ts:%Y-%m-%d %H:%M} UTC. **Paper only**: no wallet, no real orders.", "",
             f"- **Status:** {r['status']}",
             f"- **Markets worked:** {len(r['worked'])} of max {cfg['max_markets']}",
             f"- **Quotes resting:** {len(r['posted']) + len(r['kept'])} ({len(r['posted'])} new, {len(r['kept'])} kept from earlier runs)",
             "- **Fills this run:** " + (", ".join(f"#{x['outcome']} {x['side']} {x['qty']} @ {x['px']*100:.1f}c (print {x['trade_px']*100:.2f}c)" for x in r["fills"]) or "none")]
    if r["settles"]:
        lines.append("- **Settled:** " + ", ".join(f"#{s['outcome']} YES={s['yes']:g} ({s['qty']} {s['side']}, PnL {usd(s['realized'])})" for s in r["settles"]))
    lines += [f"- **Inventory:** " + ("; ".join(f"#{k} {pos_str(v)}" for k, v in r["positions"].items()) or "flat"),
              f"- **Equity:** ${r['equity']:,.2f} vs ${cap:,.2f} start ({usd(r['equity'] - cap)}); cash ${r['cash']:,.2f}, inventory ${r['inv_value']:,.2f}",
              f"- **PnL:** realized {usd(r['realized'])} (after fees), unrealized {usd(r['unreal'])}; fees paid ${r['fees']:,.4f}",
              f"- **Drawdown guard:** {r['dd']}",
              rules_line(cfg, now, L)]
    guards = [f"#{oid} {m['guard']['text']}" for oid, m in r["worked"].items() if (m.get("guard") or {}).get("text")]
    if guards or not cfg.get("exit_guard_enabled", True):
        lines.append("- **Exit guard:** " + ("; ".join(guards) if cfg.get("exit_guard_enabled", True) else "OFF"))
    if r.get("headlines"):
        lines.append(f"- **{r['headlines'].replace(': ', ':** ', 1)}")
    if r["note"]:
        lines.append("- **Notes:** " + "; ".join(r["note"]))
    if r["worked"]:
        lines += ["", "## Markets", "",
                  "| Market | State | Fair (band) | Book | Quotes | Position | Cost basis | Buying reserved | Inventory skew | Trend A/B |",
                  "| :--- | :--- | ---: | :--- | :--- | :--- | ---: | ---: | ---: | :--- |"]
        for oid, m in r["worked"].items():
            f = m["fair"] or {}
            p = r["positions"].get(oid, mc.empty_position(oid))
            res = sum(mc.buy_notional(q, p, q["qty"]) for q in m.get("quotes", []))
            fair = f"{fmt_c(f.get('fair'))} ({fmt_c(f.get('lo'))}-{fmt_c(f.get('hi'))})" if f else "n/a"
            book = f"{fmt_c(f.get('bid'))} / {fmt_c(f.get('ask'))}" if f else "n/a"
            lines.append(f"| #{oid} {market_name(m['spec'])} | {m['state']} | {fair} | {book} | {quotes_str(m.get('quotes', []))} | "
                         f"{pos_str(p)} | ${mc.exposure(p):,.2f} | ${res:,.2f} | {skew_str(f, p)} | {trend_str(f, oid, cfg)} |")
        lines.append("")
        for oid, m in r["worked"].items():
            f = m["fair"]
            desc = (r["outs"].get(oid) or {}).get("description", "")
            if f:
                lines.append(f"- **#{oid} model:** perp {f['S']:g}, sigma {f['sigma']*100:.1f}% (realized {fmt_pct(f['s_real'])}, "
                             f"book-implied {fmt_pct(f['s_imp'])}, realized weight {f.get('vw', cfg['vol_realized_weight']):.2f}), "
                             f"half-width {fmt_c(f['w'])} (width x{f.get('wm', 1.0):.2f}), fee x{f['fm']:g}"
                             + (f"; type {gr.TYPE_LABELS.get(f.get('mtype'), f.get('mtype'))}" if f.get("mtype") else "")
                             + (f"; reference **{f['ref']['source']}**, recent-print VWAP gap "
                                f"{'n/a' if f['ref']['gap'] is None else format(f['ref']['gap']*1e4, '+.1f') + ' bp'} "
                                f"({f['ref']['n']} prints), {m['spec'].get('avg_window_sec') or 60:g}s averaging in the variance"
                                if f.get("ref") else "")
                             + (f"; competition score {f['comp']['score']:g} ({f['comp']['competitors']} bot/two-sided makers)"
                                if f.get("comp") else "")
                             + (f"; `{desc}`" if desc else ""))
    if r.get("comp"):
        lines += ["", "## Competition filter (this run)", "",
                  f"Not-held markets that passed the other filters, scored on public prints of the last "
                  f"{cfg.get('comp_window_hours', 6):g}h. Skip when the spread is under {cfg.get('comp_min_spread', 0.02)*100:g}c "
                  f"or {cfg.get('comp_max_competitors', 2)}+ known-bot / two-sided-maker addresses traded.", "",
                  "| Market | Spread | Prints | Known bots | Two-sided makers | Score | Result |",
                  "| :--- | ---: | ---: | ---: | ---: | ---: | :--- |"]
        for oid, c in sorted(r["comp"].items(), key=lambda kv: (kv[1]["skip"] is not None, -kv[1]["score"]))[:15]:
            o = r["outs"].get(oid) or {}
            sp_, _ = mc._spec(o, cfg) if o else (None, None)
            lines.append(f"| #{oid} {market_name(sp_)} | {fmt_c(c['spread'])} | {c['prints']} | {c['known_bots']} | {c['two_sided']} | "
                         f"{c['score']:g} | {c['skip'] or 'ok'} |")
    if r["skips"]:
        lines += ["", "## Why markets were skipped (this run)", "", "| Reason | Markets |", "| :--- | ---: |"]
        lines += [f"| {k} | {v} |" for k, v in r["skips"].items()]
    lines += gr.section(L.db, cfg, L.get("learning"))
    lines += ["", f"Today's runs: [{ts:%Y-%m-%d}.md]({ts:%Y-%m-%d}.md)."]
    with open(os.path.join(data_dir, "reports", "latest.md"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    write_day(L, data_dir, cfg, ts.strftime("%Y-%m-%d"))


def skew_str(f, p):
    """Inventory-skew cell: the shift applied to the quote centre (negative = quotes lowered to sell YES)."""
    sk = (f or {}).get("skew")
    if sk is None:
        return "n/a"
    if not sk:
        return "0"
    return f"{sk*100:+.2f}c (holding {p['side']})" if p and p.get("qty") else f"{sk*100:+.2f}c"


def trend_str(f, oid, cfg):
    """Trend A/B cell: the market's group, the perp's recent return and the fair tilt applied (group B only)."""
    g = (f or {}).get("group") or mc.ab_group(oid, cfg)
    if not cfg.get("trend_tilt_enabled", True):
        return f"{g} (tilt off)"
    r = (f or {}).get("trend_ret")
    rs = "n/a" if r is None else f"{r*100:+.2f}%"
    if g == "A":
        return f"A control (perp {rs})"
    return f"B tilt {((f or {}).get('tilt') or 0)*100:+.2f}c (perp {rs})"


def fmt_pct(x):
    return "n/a" if x is None else f"{x*100:.1f}%"


def write_day(L, data_dir, cfg, day):
    cap = cfg["capital_usd"]
    t0 = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    t1 = t0 + 86400
    db = L.db
    runs = db.execute("SELECT run_id, ts, status, market, market_name, fair, bid, ask, book_bid, book_ask, quotes_posted, fills, position,"
                      " equity, realized, unrealized, note FROM runs WHERE ts>=? AND ts<? AND status!='RUNNING' ORDER BY ts", (t0, t1)).fetchall()
    fills = db.execute("SELECT ts, outcome, side, px, qty, trade_px, fee, realized, reduced FROM fills WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1)).fetchall()
    sets = db.execute("SELECT ts, outcome, yes_settle, settle_px, side, qty, payout, fee, realized FROM settlements WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1)).fetchall()
    prev = db.execute("SELECT equity FROM runs WHERE ts<? AND status!='RUNNING' ORDER BY ts DESC LIMIT 1", (t0,)).fetchone()
    eq0 = prev[0] if prev else cap
    eq1 = runs[-1][13] if runs else eq0
    fees = sum(x[6] for x in fills) + sum(x[7] for x in sets)
    real = sum(x[7] for x in fills) + sum(x[8] for x in sets)
    quotes = sum(x[10] or 0 for x in runs)
    total = eq1 - cap
    L_ = [f"# HIP-4 paper market-maker: {day} (UTC)", "",
          "Paper only (public Hyperliquid data, no wallet, no real orders). One row per run; when a run works several "
          "markets, the Market, Fair, Quote and Book cells list them in the same order, joined by \" / \".", "",
          "## Day summary", "",
          f"- **Runs:** {len(runs)}; new quotes posted {quotes}; fills {len(fills)}; settlements {len(sets)}",
          f"- **Fees:** ${fees:,.4f}; realized PnL today {usd(real)} (after fees)",
          f"- **Equity:** ${eq0:,.2f} at start of day -> ${eq1:,.2f} now ({usd(eq1 - eq0)} today, {usd(total)} vs ${cap:,.0f} start)",
          f"- **What we'd have earned:** live with ${cap:,.0f}, today's result would be {usd(eq1 - eq0)} "
          f"({(eq1 - eq0) / cap * 100:+.2f}% of capital; since start {usd(total)}), before the $1 withdrawal fee and deposit gas, "
          "and assuming the same fills (real fills would face queue competition and faster adverse selection).", ""]
    L_ += gr.section(db, cfg, L.get("learning"), day=day)[1:] + [""]
    if fills or sets:
        L_ += ["## Trades", ""]
        for x in fills:
            L_.append(f"- {datetime.fromtimestamp(x[0], timezone.utc):%H:%M} #{x[1]} {x[2]} {x[4]} @ {x[3]*100:.1f}c "
                      f"(print {x[5]*100:.2f}c){' reducing' if x[8] else ''}, fee ${x[6]:.4f}, realized {usd(x[7])}")
        for x in sets:
            L_.append(f"- {datetime.fromtimestamp(x[0], timezone.utc):%H:%M} #{x[1]} settled YES={x[2]:g} (perp {x[3]:g}): "
                      f"{x[5]} {x[4]} paid ${x[6]:.2f}, fee ${x[7]:.4f}, realized {usd(x[8])}")
        L_.append("")
    L_ += ["## Runs", "",
           "| Time (UTC) | Status | Market | Fair | Quote bid | Quote ask | Book | Quotes | Fills | Position | Realized | Unrealized | Equity | Note |",
           "| :--- | :--- | :--- | ---: | ---: | ---: | :--- | ---: | ---: | :--- | ---: | ---: | ---: | :--- |"]
    per_run = {}
    for rid, oid, fair, bb, ba, qs in db.execute("SELECT m.run_id, m.outcome, m.fair, m.book_bid, m.book_ask, m.quotes FROM run_markets m "
                                                  "WHERE m.ts>=? AND m.ts<? ORDER BY m.rowid", (t0, t1)):
        per_run.setdefault(rid, []).append((oid, fair, bb, ba, qs))
    for x in runs:
        book = f"{fmt_c(x[8])}/{fmt_c(x[9])}" if x[8] is not None else "n/a"
        mk = f"#{x[3]} {x[4]}" if x[3] else "none"
        note = (x[16] or "").replace("|", "/")[:160]
        ms = per_run.get(x[0])
        if ms and len(ms) > 1:
            # several markets in one run: each cell lists the markets in the same order, joined by " / "
            mk = " / ".join(f"#{m[0]}" for m in ms)
            book = " / ".join(f"{fmt_c(m[2])}-{fmt_c(m[3])}" for m in ms)
            L_.append(f"| {datetime.fromtimestamp(x[1], timezone.utc):%H:%M} | {x[2]} | {mk} | {' / '.join(fmt_c(m[1]) for m in ms)} | "
                      f"{' / '.join(q_side(m[4], 'bid') for m in ms)} | {' / '.join(q_side(m[4], 'ask') for m in ms)} | "
                      f"{book} | {x[10] or 0} | {x[11] or 0} | {x[12] or 'flat'} | {usd(x[14])} | {usd(x[15])} | ${x[13]:,.2f} | {note} |")
            continue
        L_.append(f"| {datetime.fromtimestamp(x[1], timezone.utc):%H:%M} | {x[2]} | {mk} | {fmt_c(x[5])} | {fmt_c(x[6])} | {fmt_c(x[7])} | "
                  f"{book} | {x[10] or 0} | {x[11] or 0} | {x[12] or 'flat'} | {usd(x[14])} | {usd(x[15])} | ${x[13]:,.2f} | {note} |")
    with open(os.path.join(data_dir, "reports", f"{day}.md"), "w") as fh:
        fh.write("\n".join(L_) + "\n")


def q_side(qs, side):
    """'40.2c x8' for the first quote of this side in a quotes_str() string, else 'none'."""
    for part in (qs or "").split(", "):
        if part.startswith(side + " "):
            try:
                _, qty, _, px = part.split(" ")[:4]
                return f"{px} x{qty}"
            except ValueError:
                return part
    return "none"


def load_config(path):
    cfg = dict(mc.DEFAULT_CONFIG)
    if path:
        with open(path) as f:
            cfg.update(json.load(f))
    return cfg


def batch_disabled(cfg, env=None):
    """Handover to hip4/daemon.py: when the daemon owns the ledger the batch run must not also write it.
    Set env HIP4_BATCH_DISABLED=true (the workflow maps the repo variable of the same name) or config batch_disabled."""
    v = str((os.environ if env is None else env).get("HIP4_BATCH_DISABLED", "")).strip().lower()
    return v in ("1", "true", "yes", "on") or bool(cfg.get("batch_disabled"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default="hip4-data")
    ap.add_argument("--config", help="JSON file overriding mm_core.DEFAULT_CONFIG keys")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if batch_disabled(cfg):
        print("HIP4_BATCH_DISABLED is set: the daemon owns the ledger, so this batch run writes nothing")
        return 0
    try:
        run(a.data_dir, cfg)
    except Exception:
        # never fail the job on an API hiccup; the traceback goes to the log and events.jsonl
        tb = traceback.format_exc()
        sys.stderr.write(tb)
        os.makedirs(a.data_dir, exist_ok=True)
        with open(os.path.join(a.data_dir, "events.jsonl"), "a") as f:
            f.write(json.dumps(dict(ts=time.time(), kind="error", error=tb[-1500:])) + "\n")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
