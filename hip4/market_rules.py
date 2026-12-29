"""Market-type trading rules for the HIP-4 paper market-maker (stdlib only).

Every rule here only blocks OPENING quotes (and top-ups); closing quotes on a held position are always allowed.

  a) US hours (stock/index markets, underlyings `xyz:*`): opening quotes only 09:30-16:00 America/New_York on NYSE
     trading days (built-in holiday / early-close table), +0.5c half-width in the first 30 min after the open.
  b) Earnings (single stocks only; indexes, ETFs, commodities, FX and pre-IPO names are exempt): no opening quotes
     from 48h before to 24h after the report. Dates come from the keyless Robinhood earnings endpoint and the CNBC
     quote events (same sources and window logic as the retired stock bot's risk_rules.py, before PR #6). An unknown
     date (both sources failed, or no upcoming report listed) counts as blocked.
  c) Scheduled US macro releases (crypto and index markets): no opening quotes from 30 min before to 30 min after
     FOMC decisions and minutes (14:00 ET), CPI, NFP, PPI, PCE (Personal Income and Outlays), GDP advance and Retail
     Sales (08:30 ET). Dated table below; no live fetch at run time.
  d) Shock breaker (every market): when the underlying perp moved more than 1.0% (crypto) / 0.6% (stock/index) in
     the last 10 min (1m candles), or the outcome book's spread is more than 2x its recent median, no opening quotes
     on that market for 30 min.

Sources for the tables (fetched 2026-12-29):
  NYSE holidays / early closes: https://www.nyse.com/markets/hours-calendars
  FOMC: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm (minutes: "released three weeks after the
        date of the policy decision", same page; the 2027 minutes dates below are decision + 21 days)
  CPI:  https://www.bls.gov/schedule/news_release/cpi.htm
  NFP:  https://www.bls.gov/schedule/news_release/empsit.htm
  PPI:  https://www.bls.gov/schedule/news_release/ppi.htm
  PCE (Personal Income and Outlays) and GDP advance: https://www.bea.gov/news/schedule/next-year
  Retail Sales (Advance Monthly Retail Trade): https://www.census.gov/retail/release_schedule.html
"""
from __future__ import annotations

import json
import statistics
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - zoneinfo/tzdata missing
    ET = None

UTC = timezone.utc

# ---------------------------------------------------------------- NYSE calendar
NYSE_HOLIDAYS = {
    # rest of 2026 (NYSE 2026 calendar)
    date(2026, 11, 26), date(2026, 12, 25),
    # 2027 (nyse.com/markets/hours-calendars)
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26), date(2027, 5, 31),
    date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25), date(2027, 12, 24),
}
NYSE_EARLY_CLOSE = {date(2026, 11, 27): (13, 0), date(2026, 12, 24): (13, 0), date(2027, 11, 26): (13, 0)}
NYSE_TABLE_YEARS = {2026, 2027}

# ---------------------------------------------------------------- macro releases (ET wall clock)
_830, _1400 = (8, 30), (14, 0)
MACRO_TABLE_YEARS = {2026, 2027}
_MACRO = {
    "FOMC decision": (_1400, ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15",
                              "2027-10-27", "2027-11-17"]),
    "FOMC minutes": (_1400, ["2026-12-30", "2027-02-17", "2027-04-07", "2027-05-19", "2027-06-30", "2027-08-18",
                             "2027-10-06", "2027-11-17", "2027-12-08"]),
    "CPI": (_830, ["2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12", "2027-06-10", "2027-07-14",
                   "2027-08-11", "2027-09-14", "2027-10-14", "2027-11-10", "2027-12-10"]),
    "NFP": (_830, ["2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07", "2027-06-04", "2027-07-02",
                   "2027-08-06", "2027-09-03", "2027-10-08", "2027-11-05", "2027-12-03"]),
    "PPI": (_830, ["2027-01-14", "2027-02-12", "2027-03-12", "2027-04-14", "2027-05-13", "2027-06-11", "2027-07-15",
                   "2027-08-10", "2027-09-10", "2027-10-15", "2027-11-12", "2027-12-15"]),
    "PCE": (_830, ["2027-01-28", "2027-02-25", "2027-03-31", "2027-04-29", "2027-05-27", "2027-06-25", "2027-07-29",
                   "2027-08-25", "2027-09-30", "2027-10-28", "2027-11-24", "2027-12-22"]),
    "GDP advance": (_830, ["2027-01-28", "2027-04-29", "2027-07-29", "2027-10-28"]),
    "Retail Sales": (_830, ["2027-01-15", "2027-02-17", "2027-03-16", "2027-04-16", "2027-05-14", "2027-06-16",
                            "2027-07-16", "2027-08-16", "2027-09-16", "2027-10-15", "2027-11-16", "2027-12-15"]),
}


def _et_ts(d: date, hm: tuple[int, int]) -> float:
    return datetime(d.year, d.month, d.day, hm[0], hm[1], tzinfo=ET).timestamp()


def macro_events() -> list[tuple[str, float]]:
    """[(name, release unix ts)] sorted by time."""
    out = []
    for name, (hm, days) in _MACRO.items():
        for s in days:
            out.append((name, _et_ts(date.fromisoformat(s), hm)))
    return sorted(out, key=lambda x: x[1])


MACRO_EVENTS = macro_events()

# ---------------------------------------------------------------- underlying classes
INDEXES = {"XYZ100", "SP500", "JP225", "KR200", "NIFTY", "IBOV", "DXY", "VIX", "H100"}
ETFS = {"SPY", "QQQ", "SMH", "XLE", "XBI", "KRE", "EWY", "EWJ", "EWZ", "EWT", "TLT", "SOXL", "SOXS", "TQQQ", "MAGS",
        "URNM", "KORU", "VXX", "MUU", "SNXX", "GLD", "SLV"}
COMMODITY_FX = {"GOLD", "SILVER", "CL", "BRENTOIL", "COPPER", "NATGAS", "URANIUM", "ALUMINIUM", "PLATINUM", "PALLADIUM",
                "CORN", "WHEAT", "TTF", "HO", "JPY", "EUR", "GBP", "KRW", "VOL", "DRAM"}
PRIVATE = {"ANT", "OPENAI", "SPCX", "STRIPE", "ANDURIL", "KALSHI", "POLY", "KRAKEN", "COGNITION", "SSI", "REVOLUT",
           "CRUSOE", "DEEPSEEK", "MINIMAX", "ZHIPU", "SHEIN", "UNITREE", "RAMP", "THINK", "PERP", "BIRD", "PURRDAT",
           "YMTC", "CXMT", "JIO", "OURA"}


def ticker_of(und: str) -> str:
    return und.split(":", 1)[1].upper() if ":" in und else und.upper()


def underlying_class(und: str) -> str:
    """crypto | index (indexes and ETFs) | other (commodities, FX, pre-IPO) | single_stock."""
    if ":" not in und:
        return "crypto"
    t = ticker_of(und)
    if t in INDEXES or t in ETFS:
        return "index"
    if t in COMMODITY_FX or t in PRIVATE:
        return "other"
    return "single_stock"


# ---------------------------------------------------------------- US session
def us_session(now: float) -> dict:
    """{trading_day, open, close, is_open, minutes_since_open, known} for the New York date of `now`."""
    d = datetime.fromtimestamp(now, UTC).astimezone(ET).date()
    known = d.year in NYSE_TABLE_YEARS
    trading = d.weekday() < 5 and d not in NYSE_HOLIDAYS
    if not trading:
        return dict(trading_day=False, open=None, close=None, is_open=False, minutes_since_open=None, known=known,
                    reason="weekend" if d.weekday() >= 5 else "NYSE holiday")
    o = _et_ts(d, (9, 30))
    c = _et_ts(d, NYSE_EARLY_CLOSE.get(d, (16, 0)))
    is_open = o <= now < c
    return dict(trading_day=True, open=o, close=c, is_open=is_open, known=known,
                minutes_since_open=(now - o) / 60 if is_open else None,
                reason=None if is_open else ("before the open" if now < o else
                                             "after the early close" if d in NYSE_EARLY_CLOSE else "after the close"))


# ---------------------------------------------------------------- earnings (keyless; from the retired stock bot)
ROBINHOOD_EARNINGS_URL = "https://api.robinhood.com/marketdata/earnings/?symbol={symbol}"
CNBC_QUOTE_URL = ("https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?symbols={symbols}"
                  "&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1")
GetFn = Callable[[str], Any]


def http_get_json(url: str, timeout: int = 10) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_iso_utc(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_mdy(s):
    """'02/23/2027(est)' -> (date, estimated)."""
    if not s:
        return None, False
    est = "est" in s.lower()
    try:
        return datetime.strptime(s.split("(")[0].strip(), "%m/%d/%Y").date(), est
    except ValueError:
        return None, est


def fetch_robinhood(symbol: str, get: GetFn) -> list[dict] | None:
    try:
        rows = (get(ROBINHOOD_EARNINGS_URL.format(symbol=symbol)) or {}).get("results")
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
        t = parse_iso_utc(rep.get("time"))
        out.append(dict(date=d.isoformat(), time=t.timestamp() if t else None, timing=rep.get("timing"),
                        verified=bool(rep.get("verified")), source="robinhood"))
    return out


def fetch_cnbc(symbol: str, get: GetFn) -> list[dict] | None:
    try:
        res = get(CNBC_QUOTE_URL.format(symbols=symbol)) or {}
        qs = (res.get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
        if isinstance(qs, dict):
            qs = [qs]
    except Exception:
        return None
    out = []
    for q in qs:
        if str(q.get("symbol") or "").upper() != symbol.upper():
            continue
        ev = q.get("EventData") or {}
        d, est = _parse_mdy(ev.get("next_earnings_date"))
        if d:
            out.append(dict(date=d.isoformat(), time=None, timing=ev.get("announce_time"), verified=not est, source="cnbc"))
    return out if qs else None


def fetch_earnings(symbol: str, get: GetFn = http_get_json) -> dict:
    """{ok, events, sources}: ok False only when every source failed."""
    rh, cn = fetch_robinhood(symbol, get), fetch_cnbc(symbol, get)
    sources = [n for n, x in (("robinhood", rh), ("cnbc", cn)) if x is not None]
    return dict(ok=bool(sources), events=(rh or []) + (cn or []), sources=sources)


def _event_bounds(d: date, timing, exact):
    """Earliest / latest plausible report time (unix) for one dated event (risk_rules._event_bounds)."""
    if exact:
        return exact, exact
    t = (timing or "").lower()
    if t in ("am", "b"):
        return _et_ts(d, (7, 0)), _et_ts(d, (9, 30))
    if t in ("pm", "a"):
        return _et_ts(d, (16, 0)), _et_ts(d, (17, 30))
    return _et_ts(d, (7, 0)), _et_ts(d, (17, 30))


def earnings_block(info: dict | None, now: float, cfg: dict) -> str | None:
    """None if opening quotes are allowed, else a skip reason. info from fetch_earnings (possibly cached)."""
    if not info or not info.get("ok"):
        return "earnings date unknown (sources failed)" if cfg.get("earnings_unknown_blocks", True) else None
    pre = cfg["earnings_pre_hours"] * 3600
    post = cfg["earnings_post_hours"] * 3600
    slack = cfg.get("earnings_date_slack_days", 1) * 86400
    relevant = False
    for e in info.get("events", []):
        lo, hi = _event_bounds(date.fromisoformat(e["date"]), e.get("timing"), e.get("time"))
        if not e.get("verified"):
            lo, hi = lo - slack, hi + slack
        if hi + post < now:
            continue                       # a past report, its window is over
        relevant = True
        if lo - pre <= now <= hi + post:
            return (f"earnings blackout ({e['date']}{'' if e.get('verified') else ' est'}, "
                    f"{cfg['earnings_pre_hours']:g}h before to {cfg['earnings_post_hours']:g}h after)")
    if not relevant and cfg.get("earnings_unknown_blocks", True):
        return "earnings date unknown (no upcoming report listed)"
    return None


# ---------------------------------------------------------------- macro window
def macro_block(now: float, cfg: dict, events=None) -> str | None:
    before, after = cfg["macro_pause_before_min"] * 60, cfg["macro_pause_after_min"] * 60
    kinds = set(cfg.get("macro_event_kinds") or [])
    for name, ts in (events or MACRO_EVENTS):
        if kinds and name not in kinds:
            continue
        if ts - before <= now <= ts + after:
            t = datetime.fromtimestamp(ts, UTC).astimezone(ET)
            return f"macro release: {name} {t:%m-%d %H:%M} ET (±{cfg['macro_pause_before_min']:g}/{cfg['macro_pause_after_min']:g} min)"
    y = datetime.fromtimestamp(now, UTC).astimezone(ET).year
    if y not in MACRO_TABLE_YEARS and cfg.get("calendar_out_of_range_blocks", True):
        return f"macro table has no {y} dates (update market_rules.py)"
    return None


# ---------------------------------------------------------------- shock breaker
def perp_move(candles: list[dict], now: float, window_min: float) -> float | None:
    """Largest |high or low vs the first open| in 1m candles starting within the last window_min, as a fraction."""
    lo_t = (now - window_min * 60) * 1000
    cs = sorted([c for c in candles or [] if int(c["t"]) >= lo_t - 60000], key=lambda c: int(c["t"]))
    if not cs:
        return None
    o = float(cs[0]["o"])
    if o <= 0:
        return None
    hi = max(float(c.get("h", c["c"])) for c in cs)
    lo = min(float(c.get("l", c["c"])) for c in cs)
    return max(abs(hi / o - 1), abs(lo / o - 1))


def spread_jump(spread: float | None, recent: list[float], cfg: dict) -> float | None:
    """Ratio spread / median(recent) when it trips the breaker, else None."""
    rec = [s for s in recent if s is not None and s > 0]
    if spread is None or len(rec) < cfg["shock_spread_min_samples"]:
        return None
    med = statistics.median(rec)
    if med > 0 and spread > cfg["shock_spread_mult"] * med + 1e-12:
        return spread / med
    return None


def shock_threshold(cls: str, cfg: dict) -> float:
    return cfg["shock_move_crypto"] if cls == "crypto" else cfg["shock_move_stock"]
