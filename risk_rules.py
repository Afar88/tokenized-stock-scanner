#!/usr/bin/env python3
"""
Entry / holding risk rules for the Spot + trade.xyz short (stdlib only).

Rules (each configurable through RiskConfig; defaults below):

  B1 Earnings blackout   no new entries from 48h before a report (72h when the
                         date is unconfirmed) until 24h after; report dates are
                         widened by +/-1 day. From 6h before the report an open
                         position is cut to <= 1x (or closed if the reserve
                         cannot fund it). Sources: Robinhood earnings (primary),
                         CNBC quote events (fallback / cross-check), union of
                         both. Fail-safe: if every source fails for a stock,
                         EARNINGS_UNKNOWN blocks entry for that ticker.
  B2 Weekend / holiday   Robinhood XNYS hours give holidays and early closes.
                         Max 1x (1.5x for 20x-max bluechips) from Fri 15:00 ET
                         to Sun 20:05 ET, on holidays, early-close days and from
                         15:00 ET on the day before a holiday. No new entries
                         while trade.xyz prices internally (Fri 20:00 -> Sun
                         20:05 ET, holidays, after an early close, the evening
                         before a holiday and the daily 20:00-20:05 window).
                         Liquidation distance at entry must exceed the
                         discovery bound + 5%. Fail-safe: if the hours source
                         fails, CALENDAR_UNKNOWN blocks new entries.
  B3 Volatility / news   skip if the perp's 1h range > 1.25/3/5% (bluechip/
                         standard/volatile) or 15m range > 1%, |mark-oracle| >
                         0.5%, the stock is halted (CNBC), or the gross spread
                         moved > 0.30 pts since the last run; the entry signal
                         must hold on 2 consecutive runs (persisted).
  B4 Ex-dividend         no entries on the ex-dividend date or the trading day
                         before (CNBC div_ex_date), or near a multiplier change.
  B5 Leverage caps       interim caps volatile 1x / standard 2x / bluechip 3x.

All network calls go through injectable `get` callables, so tests run offline.
"""

from __future__ import annotations

import json
import threading
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

ROBINHOOD_EARNINGS_URL = "https://api.robinhood.com/marketdata/earnings/?symbol={symbol}"
ROBINHOOD_HOURS_URL = "https://api.robinhood.com/markets/XNYS/hours/{day}/"
CNBC_QUOTE_URL = (
    "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?symbols={symbols}"
    "&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1"
)

# Tickers without earnings reports (ETFs / trusts): earnings rule does not apply
NO_EARNINGS_TICKERS = {"SPY", "QQQ", "GLD", "SLV", "SOXL", "TQQQ"}

# Interim leverage caps per volatility tier (B5 / A6) until the margin model
# has paper history at leverage.
INTERIM_LEVERAGE_CAPS = {"volatile": 1.0, "standard": 2.0, "bluechip": 3.0}

# trade.xyz discovery-bound re-anchors per direction (docs.trade.xyz
# specification index, read 2026-12-28). Unknown tickers use the conservative 2.
DISCOVERY_RESETS = {"NVDA": 1, "MU": 1, "INTC": 1, "CRCL": 1, "AAPL": 1, "MSTR": 2, "TSLA": 2, "AMZN": 2}
DEFAULT_DISCOVERY_RESETS = 2

GetFn = Callable[[str], Any]


def http_get_json(url: str, timeout: int = 10) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


@dataclass
class RiskConfig:
    # B1 earnings
    earnings_enabled: bool = True
    earnings_pre_hours: float = 48.0
    earnings_pre_hours_unconfirmed: float = 72.0
    earnings_post_hours: float = 24.0
    earnings_date_slack_days: int = 1
    earnings_derisk_hours: float = 6.0
    earnings_derisk_max_leverage: float = 1.0
    earnings_unknown_blocks: bool = True
    # B2 sessions
    regime_enabled: bool = True
    weekend_max_leverage: float = 1.0
    weekend_max_leverage_bluechip_20x: float = 1.5
    friday_cutoff_et: tuple[int, int] = (15, 0)
    holiday_eve_cutoff_et: tuple[int, int] = (15, 0)
    calendar_unknown_blocks: bool = True
    discovery_buffer_pct: float = 5.0
    # B3 volatility / news
    vol_enabled: bool = True
    vol_1h_max_pct: dict[str, float] = field(default_factory=lambda: {"bluechip": 1.25, "standard": 3.0, "volatile": 5.0})
    vol_15m_max_pct: float = 1.0
    max_mark_oracle_gap_pct: float = 0.5
    max_spread_jump_pts: float = 0.30
    confirm_runs: int = 2
    route_state_max_age_min: float = 45.0
    vol_data_missing_blocks: bool = True
    # B4 ex-dividend
    exdiv_enabled: bool = True
    multiplier_change_before_h: float = 24.0
    multiplier_change_after_h: float = 1.0
    # B5 leverage caps
    leverage_caps: dict[str, float] | None = field(default_factory=lambda: dict(INTERIM_LEVERAGE_CAPS))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def parse_iso_utc(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _et(d: date, hh: int, mm: int) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)


def discovery_bound_pct(max_leverage: float | None, resets: int) -> float:
    """Max one-way move while discovery bounds apply: (1 + 1/maxLev)^(resets+1) - 1, in %."""
    ml = float(max_leverage) if max_leverage and float(max_leverage) >= 1 else 10.0
    return ((1.0 + 1.0 / ml) ** (int(resets) + 1) - 1.0) * 100.0


def liq_distance_pct_at(leverage: float, maint_margin_rate: float) -> float:
    """Distance (%) from entry to an isolated short's liquidation at `leverage`."""
    lev = max(1.0, float(leverage))
    return ((1.0 + 1.0 / lev) / (1.0 + float(maint_margin_rate)) - 1.0) * 100.0


def min_liq_distance_pct(ticker: str, max_leverage: float | None, buffer_pct: float = 5.0) -> float:
    resets = DISCOVERY_RESETS.get(ticker.upper(), DEFAULT_DISCOVERY_RESETS)
    return discovery_bound_pct(max_leverage, resets) + buffer_pct


# --------------------------------------------------------------------------- #
# B2: market calendar and trade.xyz sessions
# --------------------------------------------------------------------------- #
class MarketCalendar:
    """XNYS hours per ET date from Robinhood (cached; None when unavailable)."""

    def __init__(self, get: GetFn = http_get_json) -> None:
        self._get = get
        self._cache: dict[str, dict[str, Any] | None] = {}
        self._lock = threading.Lock()

    def hours(self, day: date) -> dict[str, Any] | None:
        key = day.isoformat()
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        try:
            raw = self._get(ROBINHOOD_HOURS_URL.format(day=key)) or {}
            h = {
                "isOpen": bool(raw.get("is_open")),
                "opensAt": parse_iso_utc(raw.get("opens_at")),
                "closesAt": parse_iso_utc(raw.get("closes_at")),
            }
            if "is_open" not in raw:
                h = None
        except Exception:
            h = None
        with self._lock:
            self._cache[key] = h
        return h


def session_state(now_utc: datetime, cal: MarketCalendar, cfg: RiskConfig | None = None) -> dict[str, Any]:
    """
    Classify now for trade.xyz US single-stock perps.

    Returns {calendarOk, isHoliday, isEarlyClose, holidayEve, weekendWindow,
    leverageRestricted, restrictReason, internalPricing, internalReason, session}.
    """
    cfg = cfg or RiskConfig()
    now = now_utc.astimezone(ET)
    d = now.date()
    wd = now.weekday()  # Mon=0 .. Sun=6
    mins = now.hour * 60 + now.minute
    today = cal.hours(d) if wd < 5 else {"isOpen": False, "weekend": True}
    nxt_day = d + timedelta(days=1)
    tomorrow = cal.hours(nxt_day) if nxt_day.weekday() < 5 else {"isOpen": False, "weekend": True}
    cal_ok = today is not None and tomorrow is not None

    is_holiday = bool(wd < 5 and today is not None and not today.get("isOpen"))
    early_close_at = None
    if wd < 5 and today and today.get("isOpen") and today.get("closesAt"):
        close_et = today["closesAt"].astimezone(ET)
        if close_et.hour * 60 + close_et.minute < 16 * 60:
            early_close_at = close_et
    is_early = early_close_at is not None
    tomorrow_holiday = bool(nxt_day.weekday() < 5 and tomorrow is not None and not tomorrow.get("isOpen"))

    fri_cut = cfg.friday_cutoff_et[0] * 60 + cfg.friday_cutoff_et[1]
    eve_cut = cfg.holiday_eve_cutoff_et[0] * 60 + cfg.holiday_eve_cutoff_et[1]
    weekend_window = (wd == 4 and mins >= fri_cut) or wd == 5 or (wd == 6 and mins < 20 * 60 + 5)
    holiday_eve = tomorrow_holiday and mins >= eve_cut

    restrict = None
    if weekend_window:
        restrict = "WEEKEND"
    elif is_holiday:
        restrict = "HOLIDAY"
    elif is_early:
        restrict = "EARLY_CLOSE_DAY"
    elif holiday_eve:
        restrict = "HOLIDAY_EVE"

    internal = None
    if (wd == 4 and mins >= 20 * 60) or wd == 5 or (wd == 6 and mins < 20 * 60 + 5):
        internal = "WEEKEND_INTERNAL"
    elif is_holiday and mins < 20 * 60 + 5:
        internal = "HOLIDAY_INTERNAL"
    elif is_early and now >= early_close_at:
        internal = "AFTER_EARLY_CLOSE"
    elif tomorrow_holiday and mins >= 20 * 60:
        internal = "HOLIDAY_EVE_OVERNIGHT_CLOSED"
    elif 20 * 60 <= mins < 20 * 60 + 5:
        internal = "DAILY_MAINTENANCE"

    if internal:
        session = "internal"
    elif wd < 5 and today and today.get("isOpen") and today.get("opensAt") and today.get("closesAt") \
            and today["opensAt"] <= now_utc < today["closesAt"]:
        session = "regular"
    else:
        session = "extended_overnight"
    return {
        "calendarOk": cal_ok,
        "isHoliday": is_holiday,
        "isEarlyClose": is_early,
        "holidayEve": holiday_eve,
        "weekendWindow": weekend_window,
        "leverageRestricted": restrict is not None,
        "restrictReason": restrict,
        "internalPricing": internal is not None,
        "internalReason": internal,
        "session": session,
        "etTime": now.strftime("%Y-%m-%d %H:%M %Z"),
        # today's regular session bounds (UTC ISO; None when closed or unknown) - the maker book stops quoting at the close
        "opensAtUtc": (today["opensAt"].astimezone(timezone.utc).isoformat()
                       if wd < 5 and today and today.get("isOpen") and today.get("opensAt") else None),
        "closesAtUtc": (today["closesAt"].astimezone(timezone.utc).isoformat()
                        if wd < 5 and today and today.get("isOpen") and today.get("closesAt") else None),
    }


def regime_leverage_cap(state: dict[str, Any], tier: str, max_leverage: float | None,
                        cfg: RiskConfig | None = None) -> float | None:
    """Leverage cap from the session (None when unrestricted)."""
    cfg = cfg or RiskConfig()
    if not state.get("leverageRestricted"):
        return None
    if tier == "bluechip" and max_leverage and float(max_leverage) >= 20:
        return cfg.weekend_max_leverage_bluechip_20x
    return cfg.weekend_max_leverage


# --------------------------------------------------------------------------- #
# B1/B3/B4: Robinhood earnings + CNBC quote events
# --------------------------------------------------------------------------- #
def _parse_mdy(s: str | None) -> tuple[date | None, bool]:
    """'02/23/2027(est)' -> (date, estimated)."""
    if not s:
        return None, False
    est = "est" in s.lower()
    core = s.split("(")[0].strip()
    try:
        return datetime.strptime(core, "%m/%d/%Y").date(), est
    except ValueError:
        return None, est


def fetch_cnbc_events(symbols: list[str], get: GetFn = http_get_json) -> dict[str, dict[str, Any]] | None:
    """{symbol: {nextEarnings, nextEarningsEstimated, announceTime, exDivDate, isHalted}} or None on failure."""
    if not symbols:
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        for i in range(0, len(symbols), 40):
            chunk = symbols[i:i + 40]
            res = get(CNBC_QUOTE_URL.format(symbols="|".join(chunk))) or {}
            quotes = ((res.get("FormattedQuoteResult") or {}).get("FormattedQuote")) or []
            if isinstance(quotes, dict):
                quotes = [quotes]
            for q in quotes:
                ev = q.get("EventData") or {}
                ne, est = _parse_mdy(ev.get("next_earnings_date"))
                exd, _ = _parse_mdy(ev.get("div_ex_date"))
                out[str(q.get("symbol") or "").upper()] = {
                    "nextEarnings": ne,
                    "nextEarningsEstimated": est,
                    "announceTime": ev.get("announce_time"),   # 'B' before open, 'A' after close
                    "exDivDate": exd,
                    "isHalted": str(ev.get("is_halted") or "").upper() == "Y",
                }
    except Exception:
        return None
    return out


def fetch_robinhood_earnings(symbol: str, get: GetFn = http_get_json) -> list[dict[str, Any]] | None:
    """[{date, time (UTC datetime|None), timing 'am'/'pm'/None, verified}] or None on failure."""
    try:
        res = get(ROBINHOOD_EARNINGS_URL.format(symbol=symbol)) or {}
        rows = res.get("results")
        if rows is None:
            return None
    except Exception:
        return None
    out = []
    for r in rows:
        rep = r.get("report") or {}
        try:
            d = date.fromisoformat(rep.get("date"))
        except (TypeError, ValueError):
            continue
        out.append({"date": d, "time": parse_iso_utc(rep.get("time")),
                    "timing": rep.get("timing"), "verified": bool(rep.get("verified"))})
    return out


def _event_bounds(d: date, timing: str | None, exact: datetime | None) -> tuple[datetime, datetime]:
    """Earliest / latest plausible report time for one dated event."""
    if exact:
        return exact, exact
    t = (timing or "").lower()
    if t in ("am", "b"):
        return _et(d, 7, 0), _et(d, 9, 30)
    if t in ("pm", "a"):
        return _et(d, 16, 0), _et(d, 17, 30)
    return _et(d, 7, 0), _et(d, 17, 30)


class EarningsCalendar:
    """Upcoming/recent earnings per ticker from Robinhood + CNBC (cached per run)."""

    def __init__(self, get: GetFn = http_get_json, cnbc: dict[str, dict[str, Any]] | None = None,
                 cfg: RiskConfig | None = None) -> None:
        self._get = get
        self._cnbc = cnbc
        self.cfg = cfg or RiskConfig()
        self._cache: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def window(self, ticker: str, now_utc: datetime) -> dict[str, Any]:
        """
        {known, events:[...], blackout:(start,end)|None, derisk:(start,end)|None, sources:[...]}
        known=False only when every source failed (fail-safe block).
        """
        t = ticker.upper()
        with self._lock:
            if t in self._cache:
                return self._cache[t]
        cfg = self.cfg
        rh = fetch_robinhood_earnings(t, self._get)
        cn = (self._cnbc or {}).get(t) if self._cnbc is not None else None
        sources = []
        events: list[dict[str, Any]] = []
        horizon_lo = now_utc.astimezone(ET).date() - timedelta(days=3)
        if rh is not None:
            sources.append("robinhood")
            for e in rh:
                if e["date"] >= horizon_lo:
                    events.append({**e, "source": "robinhood"})
        if cn is not None:
            sources.append("cnbc")
            if cn.get("nextEarnings") and cn["nextEarnings"] >= horizon_lo:
                events.append({"date": cn["nextEarnings"], "time": None, "timing": cn.get("announceTime"),
                               "verified": not cn.get("nextEarningsEstimated"), "source": "cnbc"})
        known = rh is not None or cn is not None
        blackout = derisk = None
        if events:
            slack = timedelta(days=cfg.earnings_date_slack_days)
            lo = hi = None
            d_lo = d_hi = None
            unconfirmed = False
            for e in events:
                a, b = _event_bounds(e["date"], e.get("timing"), e.get("time"))
                lo = a if lo is None or a < lo else lo
                hi = b if hi is None or b > hi else hi
                # de-risk window: exact for verified events, slacked for estimates
                da, db = (a, b) if e.get("verified") else (a - slack, b + slack)
                d_lo = da if d_lo is None or da < d_lo else d_lo
                d_hi = db if d_hi is None or db > d_hi else d_hi
                unconfirmed = unconfirmed or not e.get("verified")
            pre = timedelta(hours=cfg.earnings_pre_hours_unconfirmed if unconfirmed else cfg.earnings_pre_hours)
            post = timedelta(hours=cfg.earnings_post_hours)
            blackout = (lo - slack - pre, hi + slack + post)
            derisk = (d_lo - timedelta(hours=cfg.earnings_derisk_hours), d_hi + timedelta(hours=1))
        res = {"known": known, "events": events, "blackout": blackout, "derisk": derisk, "sources": sources}
        with self._lock:
            self._cache[t] = res
        return res


def exdiv_blocks(ex_date: date | None, now_utc: datetime) -> bool:
    """True on the ex-dividend date or the trading day before it (weekends bridged)."""
    if not ex_date:
        return False
    today = now_utc.astimezone(ET).date()
    days = (ex_date - today).days
    if days in (0, 1):
        return True
    # ex-date on Monday: block the preceding Fri/Sat/Sun
    return ex_date.weekday() == 0 and 0 < days <= 3 and today.weekday() >= 4


# --------------------------------------------------------------------------- #
# Run context + entry-rule evaluation
# --------------------------------------------------------------------------- #
class RiskContext:
    """Everything the rules need for one run, fetched lazily and cached."""

    def __init__(
        self,
        now_utc: datetime,
        cfg: RiskConfig | None = None,
        get: GetFn = http_get_json,
        market_history: Any = None,
        tickers: list[str] | None = None,
    ) -> None:
        self.now = now_utc
        self.cfg = cfg or RiskConfig()
        self.get = get
        self.history = market_history
        self.calendar = MarketCalendar(get)
        self.session = session_state(now_utc, self.calendar, self.cfg) if self.cfg.regime_enabled else {
            "calendarOk": True, "leverageRestricted": False, "internalPricing": False, "session": "disabled"}
        stocks = sorted({t.upper() for t in (tickers or [])})
        self.cnbc = fetch_cnbc_events(stocks, get) if stocks else {}
        self.earnings = EarningsCalendar(get, self.cnbc, self.cfg)

    def earnings_window(self, ticker: str) -> dict[str, Any] | None:
        if not self.cfg.earnings_enabled or ticker.upper() in NO_EARNINGS_TICKERS:
            return None
        return self.earnings.window(ticker, self.now)

    def in_earnings_derisk(self, ticker: str) -> bool:
        w = self.earnings_window(ticker)
        return bool(w and w.get("derisk") and w["derisk"][0] <= self.now <= w["derisk"][1])

    def position_leverage_cap(self, ticker: str, tier: str, max_leverage: float | None) -> tuple[float | None, str | None]:
        """Max leverage an OPEN position may hold now, and why (None = unrestricted)."""
        caps: list[tuple[float, str]] = []
        if self.in_earnings_derisk(ticker):
            caps.append((self.cfg.earnings_derisk_max_leverage, "EARNINGS_DERISK"))
        rc = regime_leverage_cap(self.session, tier, max_leverage, self.cfg) if self.cfg.regime_enabled else None
        if rc is not None:
            caps.append((rc, f"REGIME_{self.session.get('restrictReason')}"))
        if not caps:
            return None, None
        return min(caps, key=lambda c: c[0])


def evaluate_entry_rules(
    route: dict[str, Any],
    ctx: RiskContext,
    *,
    tier: str,
    max_leverage: float | None,
    hl_info: dict[str, Any] | None,
    mult_info: dict[str, Any] | None,
    mult_changed: bool,
    prev_state: dict[str, Any] | None,
) -> tuple[list[str], dict[str, Any]]:
    """
    Evaluate B1-B4 (and the A1 multiplier-change block) for one route.
    Returns (block reasons, extras) where extras carries the regime leverage cap
    and the minimum liquidation distance for the executor.
    """
    cfg = ctx.cfg
    t = route["ticker"].upper()
    now = ctx.now
    blocks: list[str] = []
    extras: dict[str, Any] = {}

    # A1: multiplier changed since the last run / pending change (B4)
    if mult_changed:
        blocks.append("MULTIPLIER_CHANGED")
    if cfg.exdiv_enabled and mult_info is not None:
        from multipliers import pending_change_near
        if pending_change_near(mult_info, now.timestamp(), cfg.multiplier_change_before_h, cfg.multiplier_change_after_h):
            blocks.append("MULTIPLIER_CHANGE_PENDING")
        if mult_info.get("paused"):
            blocks.append("MULTIPLIER_PAUSED")

    # B1 earnings
    w = ctx.earnings_window(t)
    if w is not None:
        if not w["known"]:
            if cfg.earnings_unknown_blocks:
                blocks.append("EARNINGS_UNKNOWN")
        elif w["blackout"] and w["blackout"][0] <= now <= w["blackout"][1]:
            blocks.append("EARNINGS_BLACKOUT")

    # B2 sessions
    s = ctx.session
    if cfg.regime_enabled:
        if not s.get("calendarOk", True) and cfg.calendar_unknown_blocks:
            blocks.append("CALENDAR_UNKNOWN")
        if s.get("internalPricing"):
            blocks.append("INTERNAL_PRICING")
        cap = regime_leverage_cap(s, tier, max_leverage, cfg)
        if cap is not None:
            extras["regimeLeverageCap"] = cap
        extras["minLiqDistPct"] = round(min_liq_distance_pct(t, max_leverage, cfg.discovery_buffer_pct), 2)

    # B4 ex-dividend (CNBC)
    cn = (ctx.cnbc or {}).get(t) if ctx.cnbc is not None else None
    if cfg.exdiv_enabled and cn and exdiv_blocks(cn.get("exDivDate"), now):
        blocks.append("EX_DIVIDEND")

    # B3 volatility / news
    if cfg.vol_enabled:
        if cn and cn.get("isHalted"):
            blocks.append("HALTED")
        if hl_info:
            mark, oracle = float(hl_info.get("markPx") or 0), float(hl_info.get("oraclePx") or 0)
            if mark > 0 and oracle > 0 and abs(mark - oracle) / oracle * 100.0 > cfg.max_mark_oracle_gap_pct:
                blocks.append("MARK_ORACLE_GAP")
        if ctx.history is not None and route.get("hlCoin"):
            from hl_info import range_pct
            candles = ctx.history.recent_candles(route["hlCoin"], 60)
            r1h = range_pct(candles)
            cut = ctx.now.timestamp() * 1000 - 15 * 60_000
            r15 = range_pct([c for c in candles if float(c.get("t") or 0) >= cut])
            extras["perpRange1hPct"] = round(r1h, 3) if r1h is not None else None
            extras["perpRange15mPct"] = round(r15, 3) if r15 is not None else None
            if r1h is None:
                if cfg.vol_data_missing_blocks:
                    blocks.append("VOL_DATA_UNAVAILABLE")
            else:
                if r1h > cfg.vol_1h_max_pct.get(tier, cfg.vol_1h_max_pct["standard"]):
                    blocks.append("VOL_1H")
                if r15 is not None and r15 > cfg.vol_15m_max_pct:
                    blocks.append("VOL_15M")
        if prev_state and route.get("grossSpreadPct") is not None and prev_state.get("lastGross") is not None:
            jump = abs(float(route["grossSpreadPct"]) - float(prev_state["lastGross"]))
            extras["spreadJumpPts"] = round(jump, 3)
            if jump > cfg.max_spread_jump_pts:
                blocks.append("SPREAD_JUMP")
    return blocks, extras
