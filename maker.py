#!/usr/bin/env python3
"""
Maker (limit-order) strategy, after trader CBB's method (X article, 2026-09-02).
The paper default since 2026-12-29.

CBB's bot treats a fast real price as fair value, rests limit (maker) orders on
Hyperliquid HIP-3 perps a little away from fair, re-quotes when fair moves,
takes liquidity only on big gaps, hedges on another venue only once a quote is
filled, caps size per market, and stops everything when the legs drift apart
(maxDelta) or when any feed goes stale.

Our version (we cannot short the tokens, so the perp leg is always the short):

  open   flat market -> rest an ASK on the xyz perp at fair * (1 + offset);
         when it is filled (a short opened) buy the token for the same share
         count on the best pool (executable quote, per-share via multipliers)
  close  hedged pair -> rest a BID on the short at fair * (1 - offset); when it
         is filled (short covered) sell the token
  take   when the executable gap already pays (taker short at the HL bid vs an
         executable token buy, after taker fee + gas >= take threshold), open
         both legs at once as a taker, like the gap mode
  hold?  a hedged pair is NOT handed to the carry book: the maker book exists
         to harvest the quote spread and turn capital over; funding earned while
         a closing bid rests is counted, and carry mode stays available by flag

Fair value = the HL oracle price. During US hours trade.xyz feeds it from the
real stock price, so it is the closest thing we have to CBB's "fast real price";
the mark is a median that includes the very book we quote into (circular), and
the token mid is thin, lags, and carries the multiplier and pool basis. The
mark and the token are used as guards instead (see `fair_value`).

Paper fill model (conservative, see README "Maker mode"):
  - a quote rests from the run that posts it until the next run, capped at
    `quote_ttl_min` and at the session close (a live bot would re-quote);
  - it fills only if HL 1m candles that STARTED after it was posted traded
    THROUGH it by at least one price tick; no partial fills;
  - the hedge (or the token sale after a cover) is priced at the NEXT run's
    executable DEX quote, so hedge lag and adverse selection are paid honestly.

A 15-minute cron cannot do what a real maker bot does (an always-on websocket
process re-quoting within seconds); this is an approximation for learning.

Pure logic + a small SQLite book; all I/O goes through injected callables.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

# Paper position states
SHORT_UNHEDGED = "SHORT_UNHEDGED"   # ask filled, token not bought yet (delta = -short)
HEDGED = "HEDGED"                   # short + token, closing bid may rest
COVERED_UNSOLD = "COVERED_UNSOLD"   # bid filled, token not sold yet (delta = +token)
CLOSED = "CLOSED"
OPEN_STATES = (SHORT_UNHEDGED, HEDGED, COVERED_UNSOLD)

ASK_OPEN = "ASK_OPEN"
BID_CLOSE = "BID_CLOSE"


@dataclass
class MakerConfig:
    offset_pct: float = 0.20          # quote distance from fair (backtest pick, README "Maker mode")
    requote_pct: float = 0.02         # CBB re-quotes when fair moves this much (live only; paper re-posts every run)
    open_extra_pct: float = 0.05      # extra spread in the first `open_extra_min` minutes of the session
    open_extra_min: float = 30.0
    take_net_pct: float = 0.35        # take liquidity when the executable taker gap nets at least this
    size_usd: float = 1000.0          # per-market notional (one position per perp)
    max_markets: int = 5              # markets with a position or a resting ask
    max_total_usd: float = 5000.0     # open notional + resting asks
    max_delta_usd: float = 3000.0     # kill switch: |unhedged delta| (+ resting asks that could fill) above this
    leverage: float = 2.0             # short leverage for the margin/capital figure (clamped by tier caps)
    quote_ttl_min: float = 20.0       # longest a paper quote is assumed to rest
    max_unhedged_runs: int = 2        # hedge not possible for this many runs -> close the short as a taker
    max_hold_hours: float = 120.0     # a hedged pair whose closing bid never fills is closed as a taker
    # freshness / sanity (CBB lost $1.1M when a stale feed made his bot hedge a delta that did not exist)
    max_trade_age_s: float = 300.0    # newest HL 1m candle must end within this
    max_mark_oracle_pct: float = 0.50
    max_trade_oracle_pct: float = 0.50
    stale_oracle_move_pct: float = 0.10   # oracle frozen while trades moved this much since the last run -> stale
    max_token_dev_pct: float = 1.00   # |token per-share quote / fair - 1| above this -> do not quote


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #

def price_tick(px: float, sz_decimals: int | None) -> float:
    """HL perp price step: at most 5 significant figures and (6 - szDecimals) decimals."""
    if px <= 0:
        return 0.0
    max_dec = 6 - int(sz_decimals if sz_decimals is not None else 2)
    sig_dec = 5 - (int(math.floor(math.log10(px))) + 1)
    return 10.0 ** (-max(0, min(max_dec, sig_dec)))


def round_to_tick(px: float, tick: float, up: bool) -> float:
    if tick <= 0:
        return px
    n = px / tick
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * tick, 10)


def fair_value(hl: dict[str, Any] | None, candles: list[dict[str, Any]] | None, now_ms: int,
               prev: dict[str, Any] | None, cfg: MakerConfig) -> tuple[float | None, str | None, dict[str, Any]]:
    """
    Fair value for one perp = its oracle price, if every guard passes.

    Returns (fair, block_reason, state) where state is what to remember for the
    next run's stale-oracle check ({oracle, lastTrade}).
      NO_ORACLE           - no oracle price
      STALE_PERP_TRADES   - no HL 1m candle ended within max_trade_age_s
      MARK_ORACLE_GAP     - |mark - oracle| too wide
      TRADE_ORACLE_GAP    - |last trade - oracle| too wide
      STALE_ORACLE        - oracle identical to the last run while trades moved
    """
    hl = hl or {}
    oracle = float(hl.get("oraclePx") or 0.0)
    mark = float(hl.get("markPx") or 0.0)
    last_c, last_end = None, None
    for c in candles or []:
        try:
            end = int(c.get("T") or (int(c["t"]) + 59_999))
            if last_end is None or end > last_end:
                last_end, last_c = end, float(c["c"])
        except (KeyError, TypeError, ValueError):
            continue
    state = {"oracle": oracle or None, "lastTrade": last_c}
    if oracle <= 0:
        return None, "NO_ORACLE", state
    if last_end is None or (now_ms - last_end) / 1000.0 > cfg.max_trade_age_s:
        return None, "STALE_PERP_TRADES", state
    if mark > 0 and abs(mark - oracle) / oracle * 100.0 > cfg.max_mark_oracle_pct:
        return None, "MARK_ORACLE_GAP", state
    if abs(last_c - oracle) / oracle * 100.0 > cfg.max_trade_oracle_pct:
        return None, "TRADE_ORACLE_GAP", state
    if prev and prev.get("oracle") and prev.get("lastTrade") and float(prev["oracle"]) == oracle:
        moved = abs(last_c - float(prev["lastTrade"])) / float(prev["lastTrade"]) * 100.0
        if moved >= cfg.stale_oracle_move_pct:
            return None, "STALE_ORACLE", state
    return oracle, None, state


def quote_price(fair: float, side: str, cfg: MakerConfig, tick: float, minutes_since_open: float | None) -> float:
    """ASK above fair (rounded up to the tick), BID below (rounded down); wider just after the open."""
    off = cfg.offset_pct + (cfg.open_extra_pct if minutes_since_open is not None
                            and 0 <= minutes_since_open < cfg.open_extra_min else 0.0)
    if side == ASK_OPEN:
        return round_to_tick(fair * (1 + off / 100.0), tick, up=True)
    return round_to_tick(fair * (1 - off / 100.0), tick, up=False)


def needs_requote(posted_fair: float, fair: float, cfg: MakerConfig) -> bool:
    """CBB's re-quote rule (used live; the paper book re-posts every run anyway)."""
    return posted_fair <= 0 or abs(fair / posted_fair - 1) * 100.0 >= cfg.requote_pct


def check_fill(side: str, price: float, tick: float, candles: Iterable[dict[str, Any]],
               start_ms: int, end_ms: int) -> int | None:
    """
    Conservative paper fill: only candles that STARTED at/after the quote was
    posted and ENDED by `end_ms` count, and the market must trade THROUGH the
    quote by at least one tick (ask: high >= price + tick; bid: low <= price -
    tick). Returns the fill time (ms, end of the first such candle) or None.
    """
    rows = []
    for c in candles or []:
        try:
            t = int(c["t"])
            end = int(c.get("T") or (t + 59_999))
            rows.append((t, end, float(c["h"]), float(c["l"])))
        except (KeyError, TypeError, ValueError):
            continue
    for t, end, h, lo in sorted(rows):
        if t < start_ms or end > end_ms:
            continue
        if side == ASK_OPEN and h >= price + tick - 1e-12:
            return end
        if side == BID_CLOSE and lo <= price - tick + 1e-12:
            return end
    return None


def book_delta_usd(positions: Iterable[dict[str, Any]], fair_by_coin: dict[str, float]) -> float:
    """
    Net share delta across both legs in USD (+ = long). SHORT_UNHEDGED counts the
    short only, COVERED_UNSOLD the token only, HEDGED the leg mismatch.
    """
    d = 0.0
    for p in positions:
        px = fair_by_coin.get(p["hl_coin"]) or float(p.get("last_fair") or p["short_px"])
        short = float(p["short_qty"]) if p["status"] in (SHORT_UNHEDGED, HEDGED) else 0.0
        token = float(p.get("hedge_shares") or 0.0) if p["status"] in (HEDGED, COVERED_UNSOLD) else 0.0
        d += (token - short) * px
    return d


def round_trip_pnl(p: dict[str, Any]) -> dict[str, float]:
    """PnL parts of a closed (or closing) position in USD."""
    q = float(p["short_qty"])
    perp = q * (float(p["short_px"]) - float(p["cover_px"] or 0.0)) if p.get("cover_px") else 0.0
    token = (float(p.get("sell_usd") or 0.0) - float(p.get("hedge_cost_usd") or 0.0)) if p.get("sell_usd") is not None else 0.0
    fees = float(p.get("short_fee_usd") or 0.0) + float(p.get("cover_fee_usd") or 0.0)
    gas = float(p.get("hedge_gas_usd") or 0.0) + float(p.get("sell_gas_usd") or 0.0)
    fund = float(p.get("funding_usd") or 0.0)
    return {"perp": perp, "token": token, "fees": fees, "gas": gas, "funding": fund,
            "net": perp + token - fees - gas + fund}


# --------------------------------------------------------------------------- #
# SQLite book (same database as the paper ledger, separate tables)
# --------------------------------------------------------------------------- #

MAKER_SCHEMA = """
CREATE TABLE IF NOT EXISTS maker_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hl_coin TEXT NOT NULL,
    symbol TEXT,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    tick REAL NOT NULL,
    qty REAL NOT NULL,
    fair REAL NOT NULL,
    offset_pct REAL NOT NULL,
    token_px REAL,
    route_json TEXT,
    position_id INTEGER,
    posted_at TEXT NOT NULL,
    window_end TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'RESTING',
    filled_at TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS maker_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    hl_coin TEXT NOT NULL,
    symbol TEXT NOT NULL,
    chain TEXT NOT NULL,
    address TEXT NOT NULL,
    decimals INTEGER,
    multiplier REAL NOT NULL,
    quote_source TEXT,
    entry_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    leverage REAL NOT NULL,
    short_px REAL NOT NULL,
    short_qty REAL NOT NULL,
    short_fee_usd REAL NOT NULL,
    fair_at_post REAL,
    token_px_at_post REAL,
    opened_at TEXT NOT NULL,
    hedge_px REAL,
    hedge_raw_qty REAL,
    hedge_shares REAL,
    hedge_cost_usd REAL,
    hedge_gas_usd REAL,
    fair_at_hedge REAL,
    hedged_at TEXT,
    unhedged_runs INTEGER NOT NULL DEFAULT 0,
    cover_px REAL,
    cover_fee_usd REAL,
    covered_at TEXT,
    fair_at_unwind REAL,
    sell_px REAL,
    sell_usd REAL,
    sell_gas_usd REAL,
    closed_at TEXT,
    funding_usd REAL NOT NULL DEFAULT 0.0,
    last_funding_ms INTEGER,
    last_fair REAL,
    last_token_px REAL,
    realized_pnl_usd REAL,
    exit_reason TEXT
);
CREATE TABLE IF NOT EXISTS maker_fair_state (
    hl_coin TEXT PRIMARY KEY,
    oracle REAL,
    last_trade REAL,
    ts TEXT NOT NULL
);
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    d = datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class MakerBook:
    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.conn.executescript(MAKER_SCHEMA)
        self.conn.commit()

    # ---- rows
    def _rows(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        cur = self.conn.execute(sql, args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def open_positions(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM maker_positions WHERE status IN (?,?,?) ORDER BY id",
                          OPEN_STATES)

    def resting_orders(self) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM maker_orders WHERE status IN ('RESTING','UNRESOLVED') ORDER BY id")

    def update_position(self, pid: int, **fields: Any) -> None:
        if not fields:
            return
        keys = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE maker_positions SET {keys} WHERE id = ?", (*fields.values(), pid))

    def update_order(self, oid: int, **fields: Any) -> None:
        keys = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE maker_orders SET {keys} WHERE id = ?", (*fields.values(), oid))

    def insert(self, table: str, row: dict[str, Any]) -> int:
        cols = ", ".join(row)
        qs = ", ".join("?" for _ in row)
        cur = self.conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({qs})", tuple(row.values()))
        return int(cur.lastrowid)

    def fair_state(self, coin: str) -> dict[str, Any] | None:
        r = self._rows("SELECT oracle, last_trade FROM maker_fair_state WHERE hl_coin = ?", (coin,))
        return {"oracle": r[0]["oracle"], "lastTrade": r[0]["last_trade"]} if r else None

    def set_fair_state(self, coin: str, st: dict[str, Any], now: datetime) -> None:
        self.conn.execute("INSERT INTO maker_fair_state (hl_coin, oracle, last_trade, ts) VALUES (?,?,?,?) "
                          "ON CONFLICT(hl_coin) DO UPDATE SET oracle=excluded.oracle, last_trade=excluded.last_trade, "
                          "ts=excluded.ts", (coin, st.get("oracle"), st.get("lastTrade"), _iso(now)))

    def meta(self, key: str, default: str | None = None) -> str | None:
        try:
            r = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        except Exception:  # noqa: BLE001 - no meta table in a bare test db
            return default
        return r[0] if r else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (key, value))

    def log(self, now: datetime, event: str, detail: str, pid: int | None = None, ticker: str | None = None) -> None:
        try:
            self.conn.execute("INSERT INTO events (ts, position_id, ticker, event_type, detail) VALUES (?,?,?,?,?)",
                              (_iso(now), pid, ticker, event, detail))
        except Exception:  # noqa: BLE001 - bare test db without the events table
            pass

    def close_position(self, p: dict[str, Any], now: datetime, reason: str) -> dict[str, float]:
        merged = {**p}
        pnl = round_trip_pnl(merged)
        self.update_position(p["id"], status=CLOSED, closed_at=_iso(now), realized_pnl_usd=round(pnl["net"], 6),
                             exit_reason=reason)
        return pnl

    # ---- report
    def report(self, now: datetime, capital_usd: float) -> dict[str, Any]:
        rows = self._rows("SELECT * FROM maker_positions ORDER BY id")
        closed = [r for r in rows if r["status"] == CLOSED]
        open_ = [r for r in rows if r["status"] in OPEN_STATES]
        tot = {"perp": 0.0, "token": 0.0, "fees": 0.0, "gas": 0.0, "funding": 0.0, "net": 0.0}
        for r in closed:
            for k, v in round_trip_pnl(r).items():
                tot[k] += v
        unreal = 0.0
        for r in open_:
            q = float(r["short_qty"])
            fair = float(r.get("last_fair") or r["short_px"])
            u = float(r.get("funding_usd") or 0) - float(r.get("short_fee_usd") or 0) - float(r.get("hedge_gas_usd") or 0)
            if r["status"] in (SHORT_UNHEDGED, HEDGED):
                u += q * (float(r["short_px"]) - fair)
            else:
                u += q * (float(r["short_px"]) - float(r["cover_px"])) - float(r.get("cover_fee_usd") or 0)
            if r["status"] in (HEDGED, COVERED_UNSOLD) and r.get("hedge_shares"):
                tok_px = float(r.get("last_token_px") or r["hedge_px"])
                u += float(r["hedge_shares"]) * tok_px - float(r["hedge_cost_usd"] or 0)
            unreal += u
        orders = self._rows("SELECT side, status, COUNT(*) AS n FROM maker_orders GROUP BY side, status")
        cnt = {(o["side"], o["status"]): int(o["n"]) for o in orders}
        posted_asks = sum(v for (s, _), v in cnt.items() if s == ASK_OPEN)
        filled_asks = cnt.get((ASK_OPEN, "FILLED"), 0)
        adv = [(float(r["fair_at_hedge"]) / float(r["short_px"]) - 1) * 100 for r in rows
               if r.get("fair_at_hedge") and r["entry_kind"] == "maker"]
        lag = [(float(r["hedge_px"]) / float(r["token_px_at_post"]) - 1) * 100 for r in rows
               if r.get("hedge_px") and r.get("token_px_at_post") and r["entry_kind"] == "maker"]
        started = _parse(self.meta("maker_started_at"))
        days = (now - started).total_seconds() / 86400.0 if started else 0.0
        total_net = tot["net"] + unreal
        apr = (total_net / capital_usd / days * 365 * 100) if (capital_usd > 0 and days >= 1 / 24) else None
        notional = sum(float(r["short_qty"]) * float(r.get("last_fair") or r["short_px"]) for r in open_)
        return {
            "totals": {k: round(v, 4) for k, v in tot.items()},
            "unrealizedUsd": round(unreal, 4),
            "totalNetUsd": round(total_net, 4),
            "roundTrips": len(closed),
            "avgNetPerTripUsd": round(tot["net"] / len(closed), 4) if closed else None,
            "avgNetPerTripPct": (round(sum(round_trip_pnl(r)["net"] / (float(r["short_qty"]) * float(r["short_px"])) * 100
                                           for r in closed) / len(closed), 4) if closed else None),
            "asksPosted": posted_asks, "asksFilled": filled_asks,
            "bidsPosted": sum(v for (s, _), v in cnt.items() if s == BID_CLOSE),
            "bidsFilled": cnt.get((BID_CLOSE, "FILLED"), 0),
            "takerEntries": sum(1 for r in rows if r["entry_kind"] == "taker"),
            "adverseSelectionPct": round(sum(adv) / len(adv), 4) if adv else None,
            "hedgeLagPct": round(sum(lag) / len(lag), 4) if lag else None,
            "openCount": len(open_), "openNotionalUsd": round(notional, 2),
            "capitalUsd": capital_usd, "days": round(days, 3), "aprOnCapitalPct": round(apr, 2) if apr is not None else None,
            "positions": rows[-25:],
            "resting": self.resting_orders(),
        }


# --------------------------------------------------------------------------- #
# One paper cycle
# --------------------------------------------------------------------------- #

@dataclass
class MakerIO:
    """Everything the cycle reads from the outside world (injectable for tests)."""
    candles: Callable[[str, int, int], list[dict[str, Any]]]                  # (coin, start_ms, end_ms) -> 1m candles
    buy_quote: Callable[[dict[str, Any], float], dict[str, Any] | None]       # (route, size_usd) -> {effectivePx(raw), qty(raw), gasUsd, quoteSource}
    sell_quote: Callable[[dict[str, Any], float], dict[str, Any] | None]      # (position, raw_qty) -> {effectivePx(raw), sizeUsd, gasUsd}
    cover_px: Callable[[str, float], float | None]                            # (coin, share qty) -> taker buy VWAP on the HL book
    funding: Callable[[str, int, int], list[float] | None]                    # (coin, start_ms, end_ms) -> hourly rates
    entry_blocks: Callable[[dict[str, Any]], list[str]] = field(default=lambda r: [])  # risk_rules for a new ask
    derisk: Callable[[str], bool] = field(default=lambda t: False)            # earnings de-risk window for a ticker


def _minutes_since_open(session: dict[str, Any], now: datetime) -> float | None:
    o = _parse(session.get("opensAtUtc"))
    return (now - o).total_seconds() / 60.0 if o else None


def run_maker_cycle(book: MakerBook, *, now: datetime, cfg: MakerConfig, hl_by_coin: dict[str, dict[str, Any]],
                    routes: list[dict[str, Any]], session: dict[str, Any], io: MakerIO,
                    leverage_for: Callable[[str], float] | None = None) -> dict[str, Any]:
    """
    One run: resolve last run's quotes, hedge / unwind filled legs, accrue
    funding, apply the kill switches, then post this run's quotes. Returns a
    plan dict for the snapshot and reports.
    """
    if book.meta("maker_started_at") is None:
        book.set_meta("maker_started_at", _iso(now))
    now_ms = _ms(now)
    plan: dict[str, Any] = {"filled": [], "hedged": [], "closed": [], "posted": [], "taken": [], "blocks": {},
                            "kill": None, "session": session.get("session"), "offsetPct": cfg.offset_pct,
                            "config": {k: getattr(cfg, k) for k in ("offset_pct", "take_net_pct", "size_usd", "max_markets",
                                                                     "max_total_usd", "max_delta_usd", "quote_ttl_min")}}

    def blk(reason: str) -> None:
        k = reason.split(" ")[0]
        plan["blocks"][k] = plan["blocks"].get(k, 0) + 1

    # Best quoted, executable route per perp (most token for the money vs the perp)
    best: dict[str, dict[str, Any]] = {}
    for r in routes:
        if not r.get("executable") or r.get("buyPx") is None or r.get("netEntryPct") is None:
            continue
        if r.get("skipReason") in ("MULTIPLIER_UNKNOWN", "HL_L2BOOK_UNAVAILABLE", "HL_L2BOOK_THIN", "NON_EXECUTABLE_QUOTE"):
            continue
        c = r["hlCoin"]
        if c not in best or float(r["netEntryPct"]) > float(best[c]["netEntryPct"]):
            best[c] = r

    # Fair value per coin we care about (held, ordered, or quotable)
    coins = {p["hl_coin"] for p in book.open_positions()} | {o["hl_coin"] for o in book.resting_orders()} | set(best)
    fair: dict[str, float] = {}
    fair_block: dict[str, str] = {}
    recent: dict[str, list[dict[str, Any]]] = {}
    for coin in sorted(coins):
        cs = io.candles(coin, now_ms - 30 * 60_000, now_ms)
        recent[coin] = cs
        f, why, st = fair_value(hl_by_coin.get(coin), cs, now_ms, book.fair_state(coin), cfg)
        if st.get("oracle"):
            book.set_fair_state(coin, st, now)
        if f is None:
            fair_block[coin] = why or "NO_FAIR"
        else:
            fair[coin] = f

    # 1) resolve last run's resting quotes
    for o in book.resting_orders():
        posted = _parse(o["posted_at"])
        wend = min(_parse(o["window_end"]), now)
        if wend <= posted:
            book.update_order(o["id"], status="CANCELLED", note="no window")
            continue
        cs = io.candles(o["hl_coin"], _ms(posted), _ms(wend))
        if not cs:
            # unknown: keep trying (candles stay available for days); the coin is frozen meanwhile
            book.update_order(o["id"], status="UNRESOLVED", note="candles unavailable")
            fair_block[o["hl_coin"]] = "FILL_UNRESOLVED"
            fair.pop(o["hl_coin"], None)
            continue
        t_fill = check_fill(o["side"], float(o["price"]), float(o["tick"]), cs, _ms(posted), _ms(wend))
        if t_fill is None:
            book.update_order(o["id"], status="EXPIRED")
            continue
        fill_dt = datetime.fromtimestamp(t_fill / 1000, timezone.utc)
        book.update_order(o["id"], status="FILLED", filled_at=_iso(fill_dt))
        hl = hl_by_coin.get(o["hl_coin"]) or {}
        mk_bps = float(hl.get("hlMakerBps") if hl.get("hlMakerBps") is not None else 3.0)
        notional = float(o["qty"]) * float(o["price"])
        if o["side"] == ASK_OPEN:
            import json as _json
            r = _json.loads(o["route_json"] or "{}")
            lev = float(leverage_for(r.get("ticker", "")) if leverage_for else cfg.leverage)
            pid = book.insert("maker_positions", {
                "ticker": r.get("ticker", ""), "hl_coin": o["hl_coin"], "symbol": r.get("symbol", ""),
                "chain": r.get("chain", ""), "address": r.get("address", ""), "decimals": r.get("decimals"),
                "multiplier": float(r.get("multiplier") or 1.0), "quote_source": r.get("quoteSource"),
                "entry_kind": "maker", "status": SHORT_UNHEDGED, "leverage": lev,
                "short_px": float(o["price"]), "short_qty": float(o["qty"]),
                "short_fee_usd": notional * mk_bps / 10_000.0, "fair_at_post": float(o["fair"]),
                "token_px_at_post": o["token_px"], "opened_at": _iso(fill_dt), "last_funding_ms": t_fill,
                "last_fair": float(o["price"]),
            })
            book.update_order(o["id"], position_id=pid)
            book.log(now, "MAKER_ASK_FILLED", f"{o['hl_coin']} short {float(o['qty']):.4f} @ {float(o['price']):.4f}", pid,
                     r.get("ticker"))
            plan["filled"].append(f"{o['hl_coin']} ask")
        else:
            pid = int(o["position_id"])
            book.update_position(pid, status=COVERED_UNSOLD, cover_px=float(o["price"]),
                                 cover_fee_usd=notional * mk_bps / 10_000.0, covered_at=_iso(fill_dt))
            book.log(now, "MAKER_BID_FILLED", f"{o['hl_coin']} cover {float(o['qty']):.4f} @ {float(o['price']):.4f}", pid)
            plan["filled"].append(f"{o['hl_coin']} bid")
    book.conn.commit()

    # 2) funding on open shorts, then hedge / unwind filled legs at THIS run's executable quotes
    for p in book.open_positions():
        if p["status"] in (SHORT_UNHEDGED, HEDGED) and p.get("last_funding_ms"):
            end_ms = now_ms
            rates = io.funding(p["hl_coin"], int(p["last_funding_ms"]), end_ms)
            if rates is not None:
                px = fair.get(p["hl_coin"]) or float(p.get("last_fair") or p["short_px"])
                usd = sum(rates) * float(p["short_qty"]) * px   # positive rate: longs pay the short
                book.update_position(p["id"], funding_usd=float(p["funding_usd"] or 0) + usd, last_funding_ms=end_ms)
        if p["hl_coin"] in fair:
            book.update_position(p["id"], last_fair=fair[p["hl_coin"]])
    for p in book.open_positions():
        coin = p["hl_coin"]
        if p["status"] == SHORT_UNHEDGED:
            q = None
            route = best.get(coin) if best.get(coin, {}).get("address", "").lower() == p["address"].lower() else None
            size = float(p["short_qty"]) * float(p["short_px"])
            try:
                q = io.buy_quote(route or p, size)
            except Exception:  # noqa: BLE001
                q = None
            if not q or float(q.get("effectivePx") or 0) <= 0:
                n = int(p["unhedged_runs"] or 0) + 1
                book.update_position(p["id"], unhedged_runs=n)
                book.log(now, "MAKER_HEDGE_WAIT", f"{coin}: no executable token quote (run {n})", p["id"])
                if n >= cfg.max_unhedged_runs:
                    cpx = io.cover_px(coin, float(p["short_qty"]))
                    if cpx:
                        tk = float((hl_by_coin.get(coin) or {}).get("hlTakerBps") or 9.0)
                        book.update_position(p["id"], cover_px=cpx, covered_at=_iso(now),
                                             cover_fee_usd=float(p["short_qty"]) * cpx * tk / 10_000.0)
                        pnl = book.close_position({**p, "cover_px": cpx,
                                                   "cover_fee_usd": float(p["short_qty"]) * cpx * tk / 10_000.0},
                                                  now, "HEDGE_UNAVAILABLE_TAKER_COVER")
                        plan["closed"].append(f"{coin} hedge abort {pnl['net']:+.2f}")
                        plan["kill"] = plan["kill"] or "HEDGE_UNAVAILABLE"
                continue
            mult = float(p["multiplier"] or 1.0)
            px_share = float(q["effectivePx"]) / mult
            shares = float(p["short_qty"])
            raw = shares / mult
            book.update_position(p["id"], status=HEDGED, hedge_px=px_share, hedge_raw_qty=raw, hedge_shares=shares,
                                 hedge_cost_usd=shares * px_share, hedge_gas_usd=float(q.get("gasUsd") or 0.0),
                                 fair_at_hedge=fair.get(coin) or float(p.get("last_fair") or 0) or None,
                                 hedged_at=_iso(now), last_token_px=px_share,
                                 quote_source=q.get("quoteSource") or p.get("quote_source"))
            book.log(now, "MAKER_HEDGED", f"{coin}: bought {raw:.6f} {p['symbol']} @ {px_share:.4f}/share", p["id"])
            plan["hedged"].append(coin)
        elif p["status"] == COVERED_UNSOLD:
            try:
                q = io.sell_quote(p, float(p["hedge_raw_qty"]))
            except Exception:  # noqa: BLE001
                q = None
            if not q or float(q.get("sizeUsd") or 0) <= 0:
                book.log(now, "MAKER_UNWIND_WAIT", f"{coin}: no executable token sell quote", p["id"])
                continue
            mult = float(p["multiplier"] or 1.0)
            fields = {"sell_px": float(q["effectivePx"]) / mult, "sell_usd": float(q["sizeUsd"]),
                      "sell_gas_usd": float(q.get("gasUsd") or 0.0),
                      "fair_at_unwind": fair.get(coin)}
            book.update_position(p["id"], **fields)
            pnl = book.close_position({**p, **fields}, now, "ROUND_TRIP")
            book.log(now, "MAKER_CLOSED", f"{coin}: round trip net ${pnl['net']:+.2f}", p["id"])
            plan["closed"].append(f"{coin} {pnl['net']:+.2f}")
    book.conn.commit()

    # 3) taker exits for hedged pairs: earnings de-risk, max hold
    for p in book.open_positions():
        if p["status"] != HEDGED:
            continue
        held_h = (now - _parse(p["hedged_at"] or p["opened_at"])).total_seconds() / 3600.0
        reason = "EARNINGS_DERISK" if io.derisk(p["ticker"]) else ("MAX_HOLD" if held_h >= cfg.max_hold_hours else None)
        if not reason:
            continue
        cpx = io.cover_px(p["hl_coin"], float(p["short_qty"]))
        try:
            sq = io.sell_quote(p, float(p["hedge_raw_qty"]))
        except Exception:  # noqa: BLE001
            sq = None
        if not cpx or not sq:
            book.log(now, "MAKER_EXIT_WAIT", f"{p['hl_coin']}: {reason} but an exit leg is not quotable", p["id"])
            continue
        tk = float((hl_by_coin.get(p["hl_coin"]) or {}).get("hlTakerBps") or 9.0)
        mult = float(p["multiplier"] or 1.0)
        fields = {"cover_px": cpx, "cover_fee_usd": float(p["short_qty"]) * cpx * tk / 10_000.0, "covered_at": _iso(now),
                  "sell_px": float(sq["effectivePx"]) / mult, "sell_usd": float(sq["sizeUsd"]),
                  "sell_gas_usd": float(sq.get("gasUsd") or 0.0), "fair_at_unwind": fair.get(p["hl_coin"])}
        book.update_position(p["id"], **fields)
        pnl = book.close_position({**p, **fields}, now, reason)
        plan["closed"].append(f"{p['hl_coin']} {reason} {pnl['net']:+.2f}")
    book.conn.commit()

    # 4) kill switches
    open_pos = book.open_positions()
    delta = book_delta_usd(open_pos, fair)
    plan["deltaUsd"] = round(delta, 2)
    if abs(delta) > cfg.max_delta_usd:
        plan["kill"] = plan["kill"] or f"MAX_DELTA (|{delta:,.0f}| > {cfg.max_delta_usd:,.0f})"
    regular = session.get("session") == "regular" and session.get("calendarOk", True)
    close_at = _parse(session.get("closesAtUtc"))
    if not regular:
        plan["quoting"] = f"off ({session.get('session')})"
        return plan
    if close_at and (close_at - now).total_seconds() < 60:
        plan["quoting"] = "off (session closing)"
        return plan
    window_end = now + timedelta(minutes=cfg.quote_ttl_min)
    if close_at:
        window_end = min(window_end, close_at)
    mso = _minutes_since_open(session, now)
    plan["quoting"] = "on"

    # 5) closing bids on hedged pairs (allowed under the kill switch: they reduce risk; stale data blocks them)
    import json as _json
    for p in open_pos:
        if p["status"] != HEDGED:
            continue
        coin = p["hl_coin"]
        if coin not in fair:
            blk(fair_block.get(coin, "NO_FAIR"))
            continue
        hl = hl_by_coin.get(coin) or {}
        tick = price_tick(fair[coin], hl.get("szDecimals"))
        bid = quote_price(fair[coin], BID_CLOSE, cfg, tick, mso)
        book.insert("maker_orders", {"hl_coin": coin, "symbol": p["symbol"], "side": BID_CLOSE, "price": bid, "tick": tick,
                                     "qty": float(p["short_qty"]), "fair": fair[coin], "offset_pct": cfg.offset_pct,
                                     "token_px": p.get("last_token_px"), "route_json": None, "position_id": p["id"],
                                     "posted_at": _iso(now), "window_end": _iso(window_end)})
        plan["posted"].append(f"{coin} bid {bid:g}")

    # 6) new asks (or taker entries on big gaps) on flat markets
    if plan["kill"]:
        plan["quoting"] = f"closing bids only ({plan['kill']})"
        book.conn.commit()
        return plan
    busy = {p["hl_coin"] for p in book.open_positions()}
    notional = sum(float(p["short_qty"]) * (fair.get(p["hl_coin"]) or float(p["short_px"])) for p in open_pos)
    pending_ask = 0.0
    markets = len(busy)
    for coin, r in sorted(best.items(), key=lambda kv: -float(kv[1]["netEntryPct"])):
        if coin in busy:
            continue
        if coin not in fair:
            blk(fair_block.get(coin, "NO_FAIR"))
            continue
        hl = hl_by_coin.get(coin) or {}
        tok_px = float(r["buyPx"])
        dev = abs(tok_px / fair[coin] - 1) * 100.0
        if dev > cfg.max_token_dev_pct:
            blk(f"TOKEN_FAIR_GAP ({dev:.2f}%)")
            continue
        blocks = [b for b in io.entry_blocks(r) if b not in ("AWAIT_CONFIRMATION", "SPREAD_JUMP")]
        if blocks:
            blk(blocks[0])
            continue
        if markets >= cfg.max_markets:
            blk("MAX_MARKETS")
            continue
        size = cfg.size_usd
        if notional + pending_ask + size > cfg.max_total_usd + 1e-9:
            blk("MAX_TOTAL")
            continue
        if abs(delta) + pending_ask + size > cfg.max_delta_usd + 1e-9:
            blk("MAX_DELTA_PENDING")
            continue
        lev = float(leverage_for(r["ticker"]) if leverage_for else cfg.leverage)
        # take liquidity only on big gaps: both legs executable now
        if float(r["netEntryPct"]) >= cfg.take_net_pct and r.get("hlShortVwap") and not r.get("skipReason"):
            scale = size / float(r["sizeUsd"]) if float(r.get("sizeUsd") or 0) > 0 else 1.0
            shares = float(r["qty"]) * scale
            mult = float(r.get("multiplier") or 1.0)
            pid = book.insert("maker_positions", {
                "ticker": r["ticker"], "hl_coin": coin, "symbol": r["symbol"], "chain": r["chain"],
                "address": r["address"], "decimals": r.get("decimals"), "multiplier": mult,
                "quote_source": r.get("quoteSource"), "entry_kind": "taker", "status": HEDGED, "leverage": lev,
                "short_px": float(r["hlShortVwap"]), "short_qty": shares,
                "short_fee_usd": shares * float(r["hlShortVwap"]) * float(r.get("hlFeeBps") or 9.0) / 10_000.0,
                "fair_at_post": fair[coin], "token_px_at_post": tok_px, "opened_at": _iso(now),
                "hedge_px": tok_px, "hedge_raw_qty": shares / mult, "hedge_shares": shares,
                "hedge_cost_usd": shares * tok_px, "hedge_gas_usd": float(r.get("gasUsd") or 0.0) * scale,
                "fair_at_hedge": fair[coin], "hedged_at": _iso(now), "last_funding_ms": now_ms,
                "last_fair": fair[coin], "last_token_px": tok_px,
            })
            book.log(now, "MAKER_TAKE", f"{coin}: taker gap {float(r['netEntryPct']):+.3f}% net, both legs filled", pid,
                     r["ticker"])
            plan["taken"].append(coin)
            notional += size
            markets += 1
            continue
        tick = price_tick(fair[coin], hl.get("szDecimals"))
        ask = quote_price(fair[coin], ASK_OPEN, cfg, tick, mso)
        keep = {k: r.get(k) for k in ("ticker", "symbol", "chain", "address", "decimals", "multiplier", "quoteSource")}
        book.insert("maker_orders", {"hl_coin": coin, "symbol": r["symbol"], "side": ASK_OPEN, "price": ask, "tick": tick,
                                     "qty": size / ask, "fair": fair[coin], "offset_pct": cfg.offset_pct,
                                     "token_px": tok_px, "route_json": _json.dumps(keep), "position_id": None,
                                     "posted_at": _iso(now), "window_end": _iso(window_end)})
        plan["posted"].append(f"{coin} ask {ask:g}")
        pending_ask += size
        markets += 1
    book.conn.commit()
    return plan
