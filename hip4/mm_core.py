"""Pure logic for the HIP-4 paper market-maker (stdlib only, no network).

Everything here is deterministic and unit-tested with fake data:
fair value, quote width, market selection, paper fills, expiry cutoffs,
inventory limits, settlement and the drawdown pause.

Price convention: every price is the YES price of the outcome (0..1).
A "bid" buys YES at p. An "ask" sells YES at p, which (on HIP-4's merged
book) is the same as buying NO at 1 - p when we hold no YES.
"""
from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _NY = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - zoneinfo/tzdata missing
    _NY = None

# ---------------------------------------------------------------- config
DEFAULT_CONFIG = {
    "capital_usd": 30.0,
    # Order minimums (checked 2026-12-29 from historicalOrders of 70 active outcome traders on the public
    # info API): buys are accepted from $1 notional; sells of held shares were accepted far below $1
    # (e.g. 1 share at 14.4c). The sell rule is INFERRED from order history, not documented.
    "min_order_usd": 1.0,           # minimum notional for any buying order (opening quotes, top-ups); whole shares
    "sell_min_usd": 0.0,            # minimum notional for a closing sell of held shares (0 = any whole-share size)
    "open_target_usd": 3.0,         # opening quotes aim at this notional each (falls back to the minimum when cash is short)
    "max_resting_orders": 2,        # per market
    "max_exposure_usd": 5.0,        # cost basis + new buying order notional, per market (8 x $5 > $30: the total cap binds)
    "max_total_exposure_usd": 30.0, # cost basis of every position + every resting buying order, all markets
    "max_markets": 8,               # markets worked at once (held markets count; a held market is always worked)
    "max_new_market_evals": 12,     # how many not-held markets get a model evaluation per run
    "requote_tolerance": 0.005,     # keep a resting paper order if the new desired price is within 0.5c (same side and purpose)
    "crypto_priority": ["SOL", "ETH", "BTC", "HYPE"],
    "crypto_max_hours": 36.0,       # a crypto binaryPrice counts as "daily" if it expires within this
    "include_stocks": True,         # single-price stock/index binaries on xyz perps
    "mid_min": 0.12,
    "mid_max": 0.88,
    "min_hours_to_expiry": 6.0,     # at entry (a market we already hold is kept)
    # Outfox ("fox") dailies only (added 2026-12-29): they list ~24h ahead and expire 21:00 UTC, so the 6h rule
    # blocked them 15:00-21:00 UTC. Batch (10-min) runs: 4h. The daemon overrides this to 1.0 (daemon.DAEMON_DEFAULTS).
    "min_hours_to_expiry_fox": 4.0,
    "fox_no_open_min": 60,          # fox: no new opening quotes / top-ups under 60 min to expiry (closing quotes only)
    "min_vol24_usd": 200.0,         # 24h notional, YES coin + NO coin (same $200 bar as the competition scan)
    "max_model_gap": 0.05,          # skip if |fair - mid| > 5c
    "vol_realized_weight": 0.5,     # sigma = 50% realized 7d + 50% book-implied
    "stock_vol_floor_mult": 1.3,    # stocks: sigma >= 1.3 x realized
    "band_lo_mult": 0.75,           # model uncertainty band: sigma x0.75 .. x1.5
    "band_hi_mult": 1.5,
    "min_half_width": 0.015,        # quote half-width >= 1.5c
    "spread_width_frac": 0.4,       # >= 0.4 x book spread
    "band_width_frac": 0.5,         # >= half the model uncertainty band
    "tick": 0.001,                  # our paper quoting increment
    "max_improve": 0.001,           # never more than 0.1c better than the best price
    "cancel_before_daily_min": 60,
    "cancel_before_multiday_min": 120,
    "us_close_guard": True,         # stocks: also stop before 16:00 New York on the expiry day
    "drawdown_usd": 6.0,            # 20% of $30
    "pause_hours": 24.0,
    "maker_fee": 0.0004,            # tier 0 spot rates, opening is free
    "taker_fee": 0.0007,
    "settle_fee": "taker",          # settlement pays the taker rate on the payout
    "fee_mult_override": None,      # None = max(1, 2 x deployerFeeScale) from live outcomeMeta
    # a third-party venue (e.g. "fox") that publishes NO deployerFeeScale: charge this multiplier on closing /
    # settlement fees (conservative 2x; Outfox advertises a 0% deployer fee, which would be 1x)
    "third_party_fee_mult_default": 2.0,
    "fill_size_frac": 0.5,          # a print through our price fills at most half its size
    "stale_sec": 120,               # books / mark older than 2 min => no quotes in that market this run
    "settle_delay_sec": 120,        # wait this long after expiry before settling
    # bad-book guard (bug fix 2026-12-29): a book with a missing side, a best bid <= 1c, a best ask >= 99c
    # or a spread above 30c is not a market. Never opened; a held market with a bad book gets reduce quotes only.
    "book_min_bid": 0.01,
    "book_max_ask": 0.99,
    "book_max_spread": 0.30,
    # top-up to unstick a position whose whole closing sell is under sell_min_usd. Off by default since
    # 2026-12-29: with sell_min_usd = 0 nothing gets stuck. Turn on (with a sell_min_usd > 0) to use it.
    "allow_topup": False,
    "topup_max_exposure_usd": 12.0,
    # ---- self-grading (hip4/grading.py, added 2026-12-29)
    "markout_horizons_min": [10, 30, 60],   # markouts at +10/+30/+60 min after the print that filled us (plus at settlement)
    "markout_tolerance_min": {"10": 5, "30": 10, "60": 15},   # how far a run snapshot / traded candle may be from the target
    "calib_logloss_eps": 0.001,             # log loss clips p to [eps, 1 - eps]
    "settle_lookup_max_per_run": 6,         # settlement-price lookups for priced (not held) markets per run
    "settle_giveup_hours": 48.0,            # after this, a market with no settle price is marked unavailable
    # ---- auto-tuning: master flag, gated per market type and bounded
    "learning_enabled": True,
    "learn_min_fills": 30,                  # graded fills (30-min markout) per market type before the width moves
    "learn_window_fills": 200,              # most recent graded fills used
    "learn_width_bad_margin": 0.005,        # avg 30-min markout below -0.5c/share -> widen one step
    "learn_width_good_margin": 0.01,        # above +1c/share -> tighten one step
    "learn_width_min": 0.8,
    "learn_width_max": 2.0,
    "learn_width_step": 0.1,                # at most one step per UTC day per market type
    "learn_min_settlements": 20,            # settled markets per type before the vol blend moves
    "learn_window_settlements": 100,
    "learn_vol_brier_margin": 0.002,        # realized-only vs implied-only Brier gap needed to move
    "learn_vol_min": 0.3,
    "learn_vol_max": 0.7,
    "learn_vol_step": 0.05,                 # at most one step per UTC day per market type
    # ---- market-type trading rules (hip4/market_rules.py, added 2026-12-29). Each one blocks OPENING quotes and
    # top-ups only; closing quotes on a held position are always allowed. Logged as skip reasons.
    "rules_enabled": True,
    # a) US regular hours for stock/index markets (xyz:* underlyings), NYSE holiday / early-close table
    "us_hours_classes": ["single_stock", "index", "other"],   # underlying classes held to 09:30-16:00 ET (all xyz:*)
    "us_open_extra_width": 0.005,           # +0.5c half-width ...
    "us_open_extra_width_min": 30,          # ... in the first 30 min after the open
    "calendar_out_of_range_blocks": True,   # a date outside the built-in NYSE / macro tables blocks (fail safe)
    # b) earnings (single stocks only)
    "earnings_enabled": True,
    "earnings_pre_hours": 48.0,
    "earnings_post_hours": 24.0,
    "earnings_date_slack_days": 1,          # an estimated (unverified) date is widened by a day each way
    "earnings_unknown_blocks": True,        # no date known => blocked
    "earnings_cache_hours": 12.0,           # earnings lookups are cached in the ledger this long
    # c) scheduled US macro releases (crypto and index markets)
    "macro_classes": ["crypto", "index"],
    "macro_pause_before_min": 30,
    "macro_pause_after_min": 30,
    "macro_event_kinds": ["FOMC decision", "FOMC minutes", "CPI", "NFP", "PPI", "PCE", "GDP advance", "Retail Sales"],
    # d) shock breaker for unscheduled news (every market)
    "shock_enabled": True,
    "shock_window_min": 10,                 # underlying perp move measured over the last 10 min of 1m candles
    "shock_move_crypto": 0.010,             # 1.0%
    "shock_move_stock": 0.006,              # 0.6% for stock / index / other xyz underlyings
    "shock_spread_mult": 2.0,               # outcome book spread > 2x its recent median
    "shock_spread_lookback_min": 120,       # median of our snapshots of this book over the last 2h ...
    "shock_spread_min_samples": 3,          # ... needing at least 3 of them
    "shock_pause_min": 30,                  # opening quotes off on that market for 30 min
    # Optional RSS + Gemini guard, independent of the calendar and shock rules.
    "headline_tripwire_enabled": True,
    "headline_min_confidence": 0.85,
    "headline_max_age_min": 45,             # ignore headlines whose RSS pubDate is older than this
    "headline_cap_min": 180,                # at most one headline pause per underlying per this window ...
    "headline_override_confidence": 0.95,   # ... unless a new flag reaches this confidence
    "headline_pause_min": 60,
    "headline_max_calls": 16,               # shared across all markets, including failed calls (2 per market at 8)
    # ---- exit guard (added 2026-12-29 after #91871): the rules above only block OPENING quotes, so a closing quote
    # used to chase fair value through a spike (run 100 posted a 51.3c bid that filled at 51.3c on 41-42c prints).
    "exit_guard_enabled": True,
    "exit_guard_extra_width": 0.02,         # volatile window, no previous closing quote: post at least 2c wider than normal
    "exit_max_step_c": 3.0,                 # in CENTS: a closing quote moves at most 3c more aggressive per run (any run)
    "exit_guard_expiry_min": 30,            # under 30 min to expiry the guard is off (old behaviour)
    # the 3c step is measured from an anchor price refreshed at most this often (0 = every run, the batch behaviour).
    # The daemon reprices every few seconds, so it sets 600: at most 3c more aggressive per 10 minutes.
    "exit_step_interval_sec": 0,
    # ---- inventory skew (added 2026-12-29): while holding, shift BOTH quotes toward offloading the position.
    # skew = k x (position cost / max_exposure_usd) x half-width, capped at one half-width; holding YES moves the
    # quote centre down (cheaper ask), holding NO moves it up. Applied before the exit guard, which keeps the final say.
    "inventory_skew_enabled": True,
    "inventory_skew_k": 0.5,
    # ---- trend-tilt A/B test (added 2026-12-29). Markets are split into group A (control) and B (tilt) by a hash
    # of the outcome id. Group B: S is moved by trend_beta x the underlying perp's return over the last
    # trend_window_min minutes (half the recent move continues at beta 0.5), and the change in fair is capped at
    # trend_tilt_cap. Group A: no tilt. Tuning gates ignore the group.
    "trend_tilt_enabled": True,
    "trend_window_min": 30,
    "trend_beta": 0.5,
    "trend_tilt_cap": 0.03,                 # 3c of fair
    "trend_ab_salt": "hip4-trend-ab-v1",    # changing it reshuffles the groups
    # ---- Outfox ("fox") binaryPrice markets (added 2026-12-29). They settle on a 60 s average of Outfox's 1 s
    # size-weighted VWAP of the Hyperliquid perp's trades. Fair value uses the HL perp mid as the reference price
    # (proxy: outfox.trade is geo-blocked from the sandbox and GitHub runners) and an averaging-adjusted variance.
    "fox_enabled": True,
    "fox_default_window_sec": 60,           # when the description has no seconds:N
    # ---- competition filter (added 2026-12-29; ported from the 2026-12-29 competition study). Per run, from the
    # outcome's public recentTrades (YES and NO coin) in the last comp_window_hours: skip a not-held market whose
    # book spread is under comp_min_spread, or where comp_max_competitors or more distinct addresses that are known
    # multi-market bots or two-sided makers traded. Survivors are ranked by the study's opportunity score.
    "comp_enabled": True,
    "comp_min_spread": 0.02,                # 2c
    "comp_max_competitors": 2,              # skip at >= 2 known-bot / two-sided-maker addresses
    "comp_window_hours": 6.0,
    "comp_max_markets": 30,                 # markets scored per run (2 recentTrades calls each)
    "comp_bots": [                          # 14 multi-market maker bots (>= 10 markets and >= 100 maker fills / 24h)
        "0x10de7b72b47fdd9d97e3a6cdc2c6285c2b2087e4", "0x2debbf0d7f181082fa9d2985fdc03d00d6484a4b",
        "0x365cc7ccbd2fe227ceb263b7af3062ed71219d21", "0x3bf39e4677efb07a775437b5e4bd6acf12906858",
        "0x47953f29af006b8514662a31bac4659f4d3b0759", "0x47aadb4edbbe8b2f2e6f8d89c20ca035495a22e2",
        "0x6bbcd52539b7c003661cbebff1fbe9c9a2f2cbb2", "0x73513a6ab68a8fdc1a6262a4d34962ee9af8590c",
        "0x8f53036ee23e7fdc0bc5b04d776465e0b97c4b6e", "0x987cf2a01bb8d065ceac740350cbc88e7823be46",
        "0x99a4f662c70dbf9019799346fdd798a0851431ba", "0xb75d358448829ad981830805cac9a114a593ea12",
        "0xddd5d62a333060f95def1de6b4fe6c519459550b", "0xf43ff8c5a3cbb146e2a98a1b3df74243050efba6"],
    # explicit exclusions (sports / touch / range / scalar are already skipped by type in _spec)
    "exclude_underlyings": [],              # e.g. ["xyz:CL"]
    "exclude_same_day_stock": True,         # stock / index / commodity (xyz:*) strikes expiring within 24h: never opened
}

SKIP_TYPES_PREFIX = ("template:sports", "template:priceTouch", "template:scalarPrice",
                     "template fallback", "Recurring Named Outcome", "Recurring Fallback",
                     "template:policyRate", "template:binaryPriceExternal")


# ---------------------------------------------------------------- parsing
def parse_desc(d: str | None) -> dict:
    out = {}
    for part in (d or "").split("|"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def parse_time(s: str | None) -> float | None:
    try:
        return datetime.strptime(s, "%Y%m%d-%H%M").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def fee_mult(outcome: dict, cfg: dict = DEFAULT_CONFIG) -> float:
    if cfg.get("fee_mult_override"):
        return float(cfg["fee_mult_override"])
    s = outcome.get("deployerFeeScale")
    if s is None and outcome.get("venue") not in (None, "", "protocol"):
        return float(cfg.get("third_party_fee_mult_default", 2.0))   # third-party venue without a published scale
    s = float(s) if s is not None else 0.0
    return max(1.0, 2 * s)   # protocol "Recurring" markets: no scale -> 1x; deployer scale 1.0 -> 2x


def market_spec(o: dict) -> dict | None:
    """Describe a single-price "above K at T" market, or None if it is not one we trade.

    Returns dict(outcome, kind, underlying, strike, expiry, daily, stock, venue) or None plus a reason
    via market_skip_reason()."""
    return _spec(o)[0]


def market_skip_reason(o: dict) -> str | None:
    return _spec(o)[1]


def _spec(o: dict, cfg: dict = DEFAULT_CONFIG):
    n = o.get("name", "")
    window, settle = None, None
    if n.startswith(SKIP_TYPES_PREFIX):
        kind = ("sports" if "sports" in n else "touch" if "Touch" in n else "range/scalar" if "scalar" in n or "Named" in n
                else "external-feed" if "External" in n else "other")
        return None, f"type {kind}"
    d = parse_desc(o.get("description"))
    if n == "Recurring":
        und, K, exp = d.get("underlying"), d.get("targetPrice"), parse_time(d.get("expiry"))
        daily = d.get("period", "1d") == "1d"
    elif n == "template:binaryPrice":
        und, K, exp = d.get("perp"), d.get("threshold"), parse_time(d.get("time"))
        desc = (o.get("description") or "").lower()
        if o.get("venue") == "fox":
            if not cfg.get("fox_enabled", True):
                return None, "fox markets disabled"
            pd = d.get("priceDescription", "").lower()
            if "vwap" not in pd:
                return None, "fox: unknown price source"
            try:
                window = float(d.get("seconds") or cfg.get("fox_default_window_sec", 60))
            except ValueError:
                return None, "fox: bad averaging window"
            settle = "fox_vwap"
        elif "vwap" in desc or "average" in desc:
            return None, "averaged-price settlement"
        daily = None
    else:
        return None, f"type {n or 'unknown'}"
    if not und or K is None or exp is None:
        return None, "unparsed description"
    try:
        K = float(K)
    except ValueError:
        return None, "bad strike"
    stock = und.startswith("xyz:") or ":" in und
    if daily is None:
        daily = not stock
    out = dict(outcome=o["outcome"], kind=n, underlying=und, strike=K, expiry=exp, daily=daily,
               stock=stock, venue=o.get("venue", "protocol"), coin=f"#{o['outcome']}0")
    if settle:
        out.update(settle=settle, avg_window_sec=window)
    return out, None


# ---------------------------------------------------------------- averaging window
def averaged_T(T_years: float, window_sec: float | None) -> float:
    """Variance time (years) for a settlement price that is the arithmetic average of the path over the last
    `window_sec` seconds before expiry (Outfox's 60 s VWAP), seen from now with T_years to expiry.

    Brownian path W, window A, time left tau. If tau >= A the average is W(T-A) plus the mean of a fresh
    Brownian motion over A, so Var = (tau - A) + A/3 = tau - 2A/3. If tau < A part of the window is already
    fixed and Var = tau^3 / (3 A^2). (Using that variance as sigma^2 * T in the lognormal formula is the usual
    moment-matching approximation; at 60 s against hours to expiry the change is tiny.)"""
    if not window_sec or window_sec <= 0 or T_years <= 0:
        return max(T_years, 0.0)
    A = window_sec / (365 * 86400)
    if T_years >= A:
        return T_years - 2.0 * A / 3.0
    return T_years ** 3 / (3.0 * A * A)


def effective_T(spec: dict, now: float) -> float:
    """Years of variance left for this market at `now` (averaging-adjusted for fox VWAP markets)."""
    T = (spec["expiry"] - now) / (365 * 86400)
    return averaged_T(T, spec.get("avg_window_sec")) if spec.get("settle") == "fox_vwap" else T


# ---------------------------------------------------------------- model
def ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def p_above(S: float, K: float, sig: float, T_years: float) -> float:
    """Driftless lognormal P(S_T >= K)."""
    if T_years <= 0 or sig <= 0:
        return 1.0 if S >= K else 0.0
    st = sig * math.sqrt(T_years)
    return ncdf((math.log(S / K) - 0.5 * st * st) / st)


def implied_vol(price: float, S: float, K: float, T_years: float, lo=0.01, hi=5.0) -> float | None:
    """Solve sigma so that p_above = price (bisection). None when no sigma fits."""
    if T_years <= 0 or not (0.001 < price < 0.999):
        return None
    f = lambda s: p_above(S, K, s, T_years) - price
    flo, fhi = f(lo), f(hi)
    if flo * fhi > 0:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        fm = f(mid)
        if flo * fm <= 0:
            hi = mid
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


def realized_vol_from_closes(closes: list[float]) -> float | None:
    """Annualized vol from hourly closes; flat hours dropped so closed sessions do not dilute it."""
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    nz = [x for x in rets if x != 0.0]
    if len(nz) < 20:
        return None
    m = sum(nz) / len(nz)
    var = sum((x - m) ** 2 for x in nz) / (len(nz) - 1)
    return math.sqrt(var * 24 * 365 * len(nz) / len(rets))


def blend_sigma(realized: float | None, implied: float | None, stock: bool, cfg: dict = DEFAULT_CONFIG) -> float | None:
    if realized is None and implied is None:
        return None
    w = cfg["vol_realized_weight"]
    if realized is None:
        sig = implied
    elif implied is None:
        sig = realized
    else:
        sig = w * realized + (1 - w) * implied
    if stock and realized is not None:
        sig = max(sig, cfg["stock_vol_floor_mult"] * realized)
    return sig


def fair_value(S: float, K: float, sig: float, T_years: float, cfg: dict = DEFAULT_CONFIG) -> dict:
    """Fair YES price plus the uncertainty band from sigma x band_lo .. x band_hi."""
    f = p_above(S, K, sig, T_years)
    a = p_above(S, K, sig * cfg["band_lo_mult"], T_years)
    b = p_above(S, K, sig * cfg["band_hi_mult"], T_years)
    lo, hi = min(f, a, b), max(f, a, b)
    return dict(fair=f, lo=lo, hi=hi, band=hi - lo)


def half_width(book_spread: float | None, band: float, cfg: dict = DEFAULT_CONFIG) -> float:
    return max(cfg["min_half_width"], cfg["spread_width_frac"] * (book_spread or 0.0), cfg["band_width_frac"] * band)


def _floor_tick(x, t):
    return math.floor(x / t + 1e-9) * t


def _ceil_tick(x, t):
    return math.ceil(x / t - 1e-9) * t


def quote_prices(fair: float, w: float, best_bid: float | None, best_ask: float | None,
                 cfg: dict = DEFAULT_CONFIG, anchor: bool = True) -> tuple[float | None, float | None]:
    """bid = fair - w, ask = fair + w; never cross the book, never more than max_improve inside it.

    anchor=False (bad book) drops the max_improve rule, which would otherwise pin a quote to a
    0.02c / 99.98c placeholder price; the no-cross rule always holds."""
    t = cfg["tick"]
    bid, ask = _floor_tick(fair - w, t), _ceil_tick(fair + w, t)
    if best_ask is not None:
        bid = min(bid, best_ask - t)          # a bid at/above the best ask would cross
    if best_bid is not None:
        if anchor:
            bid = min(bid, best_bid + cfg["max_improve"])
        ask_floor = best_bid + t
        ask = max(ask, ask_floor)             # an ask at/below the best bid would cross
    if best_ask is not None and anchor:
        ask = max(ask, best_ask - cfg["max_improve"])
    bid = round(bid, 6) if bid is not None and t <= bid < 1 else None
    ask = round(ask, 6) if ask is not None and 0 < ask <= 1 - t else None
    if bid is not None and ask is not None and bid >= ask:
        return None, None
    return bid, ask


def shares_for(px_side: float, cfg: dict = DEFAULT_CONFIG, usd: float | None = None) -> int:
    """Whole shares for a BUYING order of `usd` notional (never below min_order_usd) at this side's price."""
    usd = max(cfg["min_order_usd"], usd if usd is not None else cfg["min_order_usd"])
    return int(math.ceil(usd / px_side - 1e-9))


BAD_BOOK_EMPTY = "empty/one-sided book"


def book_problem(book: dict | None, cfg: dict = DEFAULT_CONFIG) -> str | None:
    """None for a usable book, otherwise a short skip reason (also the skip-count key).

    A missing side, a best bid <= book_min_bid or a best ask >= book_max_ask all count as an
    empty/one-sided book (HIP-4 shows 0.02c / 99.98c placeholder levels on an empty market)."""
    if not book or book.get("bid") is None or book.get("ask") is None:
        return BAD_BOOK_EMPTY
    if book["bid"] <= cfg["book_min_bid"] + 1e-12 or book["ask"] >= cfg["book_max_ask"] - 1e-12:
        return BAD_BOOK_EMPTY
    if book["ask"] - book["bid"] > cfg["book_max_spread"] + 1e-12:
        return f"spread over {cfg['book_max_spread']*100:g}c"
    return None


def usable_sides(book: dict | None, cfg: dict = DEFAULT_CONFIG) -> tuple[float | None, float | None]:
    """Best bid / ask with placeholder extremes (<= book_min_bid, >= book_max_ask) treated as missing."""
    b = (book or {}).get("bid")
    a = (book or {}).get("ask")
    if b is not None and b <= cfg["book_min_bid"] + 1e-12:
        b = None
    if a is not None and a >= cfg["book_max_ask"] - 1e-12:
        a = None
    return b, a


# ---------------------------------------------------------------- expiry
def us_close_utc(ts: float) -> float | None:
    if _NY is None:
        return None
    d = datetime.fromtimestamp(ts, timezone.utc).astimezone(_NY).date()
    return datetime(d.year, d.month, d.day, 16, 0, tzinfo=_NY).timestamp()


def quote_cutoff(spec: dict, cfg: dict = DEFAULT_CONFIG) -> float:
    """Time after which we stop quoting this market (and cancel resting quotes)."""
    exp = spec["expiry"]
    if spec["daily"]:
        return exp - cfg["cancel_before_daily_min"] * 60
    cut = exp - cfg["cancel_before_multiday_min"] * 60
    if spec.get("stock") and cfg.get("us_close_guard"):
        c = us_close_utc(exp)
        if c is not None and c <= exp:
            cut = min(cut, c - 5 * 60)   # a few minutes before the 16:00 New York close
    return cut


# ---------------------------------------------------------------- inventory / accounting
def empty_position(outcome: int) -> dict:
    return dict(outcome=outcome, side=None, qty=0, avg=0.0)


def side_price(side: str, yes_px: float) -> float:
    return yes_px if side == "YES" else 1.0 - yes_px


def exposure(pos: dict) -> float:
    return pos["qty"] * pos["avg"] if pos["qty"] else 0.0


def apply_fill(pos: dict, order_side: str, yes_px: float, qty: int, mult: float, cfg: dict = DEFAULT_CONFIG) -> dict:
    """Apply a maker fill. order_side 'bid' buys YES at yes_px; 'ask' sells YES (or buys NO at 1-yes_px).

    Returns dict(realized, fee, reduced, opened). Opening is free; reducing pays maker fee x mult on the
    notional of the side being sold."""
    buy_side = "YES" if order_side == "bid" else "NO"
    px = side_price(buy_side, yes_px)
    res = dict(realized=0.0, fee=0.0, reduced=0, opened=0, cash=0.0)
    if pos["qty"] and pos["side"] != buy_side:
        # reducing: selling our held side at (1 - px) of the bought side
        q = min(qty, pos["qty"])
        sell_px = 1.0 - px
        fee = q * sell_px * cfg["maker_fee"] * mult
        res["realized"] = q * (sell_px - pos["avg"]) - fee
        res["fee"] = fee
        res["cash"] = q * sell_px - fee
        res["reduced"] = q
        pos["qty"] -= q
        if pos["qty"] == 0:
            pos["side"], pos["avg"] = None, 0.0
        qty -= q
    if qty > 0:
        tot = pos["qty"] * pos["avg"] + qty * px
        pos["qty"] += qty
        pos["side"] = buy_side
        pos["avg"] = tot / pos["qty"]
        res["cash"] -= qty * px
        res["opened"] = qty
    return res


def settle_position(pos: dict, yes_settle: float, mult: float, cfg: dict = DEFAULT_CONFIG) -> dict:
    """Settle at expiry. YES pays yes_settle per share, NO pays 1 - yes_settle; fee on the payout."""
    if not pos["qty"]:
        return dict(payout=0.0, fee=0.0, realized=0.0)
    pay_px = yes_settle if pos["side"] == "YES" else 1.0 - yes_settle
    payout = pos["qty"] * pay_px
    rate = cfg["taker_fee"] if cfg.get("settle_fee", "taker") == "taker" else cfg["maker_fee"]
    fee = payout * rate * mult
    realized = payout - fee - pos["qty"] * pos["avg"]
    pos.update(side=None, qty=0, avg=0.0)
    return dict(payout=payout, fee=fee, realized=realized)


def mark_value(pos: dict, yes_mid: float | None) -> float | None:
    if not pos["qty"]:
        return 0.0
    if yes_mid is None:
        return None
    return pos["qty"] * side_price(pos["side"], yes_mid)


# ---------------------------------------------------------------- paper fills
def match_fills(orders: list[dict], trades: list[dict], cfg: dict = DEFAULT_CONFIG) -> list[dict]:
    """Paper fill rule. A resting order fills only on a public trade printed AFTER it was placed whose
    price went THROUGH our price (strictly below our bid / strictly above our ask). A touch does not fill.
    Each print fills at most fill_size_frac of its size, whole shares, and only one of our orders.

    orders: dict(id, side 'bid'|'ask', px, remaining, placed_ms)
    trades: dict(px, sz, time, tid). Returns fills dict(order_id, side, px, qty, trade_tid, trade_px, trade_time)."""
    fills = []
    for tr in sorted(trades, key=lambda t: (t["time"], str(t.get("tid")))):
        px, sz, tm = float(tr["px"]), float(tr["sz"]), int(tr["time"])
        cap = int(math.floor(sz * cfg["fill_size_frac"] + 1e-9))
        if cap <= 0:
            continue
        for o in orders:
            if o["remaining"] <= 0 or tm <= o["placed_ms"]:
                continue
            through = (o["side"] == "bid" and px < o["px"] - 1e-12) or (o["side"] == "ask" and px > o["px"] + 1e-12)
            if not through:
                continue
            q = min(cap, o["remaining"])
            o["remaining"] -= q
            fills.append(dict(order_id=o["id"], side=o["side"], px=o["px"], qty=q,
                              trade_tid=tr.get("tid"), trade_px=px, trade_time=tm))
            break
    return fills


# ---------------------------------------------------------------- drawdown
def drawdown_check(state: dict, equity: float, now: float, cfg: dict = DEFAULT_CONFIG) -> str:
    """Update peak / pause. Returns 'paused', 'resumed', 'triggered' or 'ok'. Mutates state."""
    pu = state.get("pause_until") or 0
    if pu and now < pu:
        return "paused"
    out = "ok"
    if pu and now >= pu:
        state["pause_until"] = 0
        state["peak_equity"] = equity      # restart the drawdown clock from here
        out = "resumed"
    state["peak_equity"] = max(state.get("peak_equity") or cfg["capital_usd"], equity)
    if state["peak_equity"] - equity >= cfg["drawdown_usd"] - 1e-9:
        state["pause_until"] = now + cfg["pause_hours"] * 3600
        return "triggered"
    return out


# ---------------------------------------------------------------- selection
def candidate_rank(spec: dict, vol24: float, cfg: dict = DEFAULT_CONFIG) -> tuple:
    """Lower sorts first: crypto daily markets in priority order (SOL, ETH, BTC), then stocks by volume."""
    pri = cfg["crypto_priority"]
    if not spec["stock"]:
        i = pri.index(spec["underlying"]) if spec["underlying"] in pri else len(pri)
        return (0, i, 0 if spec["kind"] == "Recurring" else 1, -vol24)
    return (1, 0, 0, -vol24)


def is_fox(spec: dict | None) -> bool:
    return bool(spec) and spec.get("settle") == "fox_vwap"


def min_hours_to_expiry(spec: dict, cfg: dict = DEFAULT_CONFIG) -> float:
    """Entry rule: hours to expiry a not-held market needs. Fox VWAP dailies have their own (shorter) rule."""
    if is_fox(spec) and cfg.get("min_hours_to_expiry_fox") is not None:
        return float(cfg["min_hours_to_expiry_fox"])
    return float(cfg["min_hours_to_expiry"])


def eligibility(spec: dict | None, reason: str | None, book: dict | None, vol24: float, now: float,
                cfg: dict = DEFAULT_CONFIG, held: bool = False) -> str | None:
    """None if tradable, otherwise the skip reason (kept short, it is logged)."""
    if spec is None:
        return reason or "not a single-price market"
    if spec["stock"] and not cfg["include_stocks"]:
        return "stocks disabled"
    if not spec["stock"] and spec["underlying"] not in cfg["crypto_priority"]:
        return f"underlying {spec['underlying']} not in crypto list"
    if not spec["stock"] and (not spec["daily"] or (spec["kind"] != "Recurring"
                                                     and (spec["expiry"] - now) / 3600 > cfg["crypto_max_hours"])):
        return "crypto market not daily"
    if spec["expiry"] <= now:
        return "expired"
    mh = min_hours_to_expiry(spec, cfg)
    if not held and (spec["expiry"] - now) / 3600 < mh:
        return f"under {mh:g}h to expiry"
    if not held and vol24 < cfg["min_vol24_usd"]:
        return f"24h volume ${vol24:,.0f} < ${cfg['min_vol24_usd']:,.0f}"
    if held:
        return None          # a held market is always worked (reduce quotes); paper_mm applies the book guard
    if spec["underlying"] in (cfg.get("exclude_underlyings") or []):
        return "excluded underlying (config)"
    if spec["stock"] and cfg.get("exclude_same_day_stock", True) and spec["expiry"] - now < 24 * 3600:
        return "same-day stock/index/commodity strike"
    bad = book_problem(book, cfg)
    if bad:
        return bad
    mid = (book["bid"] + book["ask"]) / 2
    if not (cfg["mid_min"] <= mid <= cfg["mid_max"]):
        return f"mid {mid*100:.1f}c outside {cfg['mid_min']*100:.0f}-{cfg['mid_max']*100:.0f}c"
    return None


def desired_orders(spec: dict, pos: dict, fair: float, w: float, book: dict, cash: float,
                   cfg: dict = DEFAULT_CONFIG, book_ok: bool = True) -> tuple[list[dict], list[str]]:
    """Orders we want resting for this market. Returns (orders, notes).

    `cash` is the buying budget for this market (paper cash and the total cap, less what other markets reserve).
    Flat: a YES bid and a YES ask (= NO bid), each sized to open_target_usd (or the min_order_usd buy minimum
    when the budget is short), each within max_exposure_usd. Never on a bad book (book_ok=False).
    Holding: only the reducing side, a closing sell of the whole position, at any size >= sell_min_usd
    (default 0). Only if it is below sell_min_usd and allow_topup is on (and the book is good): a same-side
    buying order that makes the position closable, within max_exposure_usd, or up to topup_max_exposure_usd
    when only that rescues a stuck position."""
    notes = []
    if book_ok:
        bid, ask = quote_prices(fair, w, book.get("bid"), book.get("ask"), cfg)
    else:
        bid, ask = quote_prices(fair, w, *usable_sides(book, cfg), cfg, anchor=False)
    out = []
    if pos["qty"] == 0:
        if not book_ok:
            return [], ["bad book: no opening quotes"]
        for target in (cfg.get("open_target_usd") or cfg["min_order_usd"], cfg["min_order_usd"]):
            out, need = [], 0.0
            if bid is not None:
                q = shares_for(bid, cfg, target)
                out.append(dict(side="bid", px=bid, qty=q, purpose="open"))
                need += q * bid
            if ask is not None:
                q = shares_for(1 - ask, cfg, target)
                out.append(dict(side="ask", px=ask, qty=q, purpose="open"))
                need += q * (1 - ask)
            if need <= cash + 1e-9:
                break
        for o in list(out):
            notional = o["qty"] * side_price("YES" if o["side"] == "bid" else "NO", o["px"])
            if notional > cfg["max_exposure_usd"] + 1e-9:
                out.remove(o); notes.append(f"{o['side']} over exposure cap")
        if need > cash + 1e-9:
            out = []; notes.append("not enough paper cash for both quotes")
        if bid is None or ask is None:
            notes.append("one side would cross the book")
    else:
        red_side = "ask" if pos["side"] == "YES" else "bid"
        red_px = ask if red_side == "ask" else bid
        sell_min = cfg.get("sell_min_usd", cfg["min_order_usd"]) or 0.0
        if red_px is None:
            notes.append("reducing quote would cross the book")
        else:
            sell_px = red_px if pos["side"] == "YES" else 1 - red_px
            if pos["qty"] * sell_px >= sell_min - 1e-9:
                out.append(dict(side=red_side, px=red_px, qty=pos["qty"], purpose="reduce"))
            else:
                notes.append(f"closing sell ${pos['qty']*sell_px:.2f} below ${sell_min:g} sell minimum")
                add_side = "bid" if pos["side"] == "YES" else "ask"
                add_px = bid if add_side == "bid" else ask
                if not cfg.get("allow_topup"):
                    notes.append("top-up off; holding")
                elif not book_ok:
                    notes.append("bad book: no top-up; holding")
                elif add_px is not None:
                    px_side = add_px if add_side == "bid" else 1 - add_px
                    # a valid buying order AND enough shares for the whole position to sell for >= sell_min
                    q = max(shares_for(px_side, cfg),
                            int(math.ceil(sell_min / sell_px - 1e-9)) - pos["qty"])
                    after = exposure(pos) + q * px_side
                    cap = cfg["max_exposure_usd"]
                    rescue_cap = max(cap, cfg.get("topup_max_exposure_usd") or cap)
                    if q * px_side > cash + 1e-9:
                        notes.append("top-up needs more paper cash than we have; holding")
                    elif after <= cap + 1e-9:
                        out.append(dict(side=add_side, px=add_px, qty=q, purpose="topup"))
                    elif after <= rescue_cap + 1e-9:
                        out.append(dict(side=add_side, px=add_px, qty=q, purpose="topup"))
                        notes.append(f"rescue top-up: exposure ${after:.2f} over the ${cap:g} cap "
                                     f"(allowed up to ${rescue_cap:g} to make the position closable)")
                    else:
                        notes.append(f"top-up would take exposure to ${after:.2f}, over the ${rescue_cap:g} rescue cap; holding")
    return out[: cfg["max_resting_orders"]], notes


# ---------------------------------------------------------------- exit guard (closing quotes)
def more_aggressive(side: str, px: float, than: float) -> bool:
    """A bid is more aggressive when higher, an ask when lower (closer to crossing the book)."""
    return px > than + 1e-9 if side == "bid" else px < than - 1e-9


def guard_exit_price(side: str, want: float, prev: float | None, volatile: bool,
                     cfg: dict = DEFAULT_CONFIG) -> tuple[float, str | None]:
    """Price a closing ('reduce') quote may rest at. Returns (px, reason) with reason None when unchanged.

    side 'bid' (we hold NO) or 'ask' (we hold YES); want = the normal closing price (fair -/+ width, book-capped);
    prev = the price of the previous run's closing quote on this market (None if there was none).
      - volatile window with a previous quote: no more aggressive than prev (hold it or back off)       -> 'held'
      - volatile window, no previous quote: at least exit_guard_extra_width less aggressive than want   -> 'wider'
      - always, with a previous quote: at most exit_max_step_c cents more aggressive than prev         -> 'step'
    Moving less aggressive is never limited. The result stays on the tick grid inside (0, 1), so a closing quote
    always exists."""
    t = cfg["tick"]
    sign = 1 if side == "bid" else -1          # +1: aggressive = up
    px, reason = want, None
    if prev is not None:
        cap = prev if volatile else prev + sign * (cfg.get("exit_max_step_c", 3.0) or 0.0) / 100.0
        if more_aggressive(side, px, cap):
            px, reason = cap, ("held" if volatile else "step")
    elif volatile:
        px, reason = want - sign * (cfg.get("exit_guard_extra_width", 0.02) or 0.0), "wider"
    if reason is None:
        return want, None
    px = _floor_tick(px, t) if side == "bid" else _ceil_tick(px, t)
    px = round(min(max(px, t), 1 - t), 6)
    return px, reason


# ---------------------------------------------------------------- inventory skew
def inventory_skew(pos: dict | None, w: float, cfg: dict = DEFAULT_CONFIG) -> float:
    """Signed shift of the quote centre (YES-price units) that leans both quotes toward offloading the position.

    magnitude = inventory_skew_k x (cost basis / max_exposure_usd) x w, capped at w (one half-width).
    Holding YES -> negative (lower bid and ask: our closing ask gets cheaper); holding NO -> positive. Flat or off -> 0."""
    if not cfg.get("inventory_skew_enabled", True) or not pos or not pos.get("qty") or w <= 0:
        return 0.0
    cap = cfg.get("max_exposure_usd") or 0.0
    if cap <= 0:
        return 0.0
    mag = min(w, float(cfg.get("inventory_skew_k", 0.5)) * exposure(pos) / cap * w)
    return -mag if pos["side"] == "YES" else mag


# ---------------------------------------------------------------- trend-tilt A/B test
def ab_group(outcome: int, cfg: dict = DEFAULT_CONFIG) -> str:
    """'A' (control) or 'B' (trend tilt), fixed per outcome id: parity of a SHA-256 of salt:outcome."""
    h = hashlib.sha256(f"{cfg.get('trend_ab_salt', 'hip4-trend-ab-v1')}:{int(outcome)}".encode()).digest()
    return "B" if h[-1] & 1 else "A"


def trend_return(candles: list[dict], S: float | None, now: float, window_min: float) -> float | None:
    """Return of the perp over the last window_min minutes: S (current mid) vs the open of the 1m candle that
    contains now - window_min (allowed up to 2 min older when that minute has no candle). None when missing."""
    if not S or S <= 0:
        return None
    target = (now - window_min * 60) * 1000
    cs = [c for c in candles or [] if int(c["t"]) <= target and target - int(c["t"]) <= 180000]
    if not cs:
        return None
    base = float(max(cs, key=lambda c: int(c["t"]))["o"])
    if base <= 0:
        return None
    return S / base - 1.0


def trend_tilt(S: float, K: float, sig: float, T_years: float, ret: float | None, fair: float,
               cfg: dict = DEFAULT_CONFIG) -> float:
    """Change in fair (YES units) from moving S by trend_beta x ret, capped at +-trend_tilt_cap."""
    if ret is None or not S or not sig:
        return 0.0
    tilted = p_above(S * (1.0 + float(cfg.get("trend_beta", 0.5)) * ret), K, sig, T_years)
    cap = float(cfg.get("trend_tilt_cap", 0.03))
    return max(-cap, min(cap, tilted - fair))


# ---------------------------------------------------------------- resting quotes across runs
def buy_notional(order: dict, pos: dict | None, qty: int | None = None) -> float:
    """Cash an order would spend if it filled: 0 for a closing sell of held shares."""
    q = order.get("remaining", order.get("qty")) if qty is None else qty
    held = (pos or {}).get("side") if (pos or {}).get("qty") else None
    if order["side"] == "bid":
        return 0.0 if held == "NO" else q * order["px"]
    return 0.0 if held == "YES" else q * (1 - order["px"])


def reconcile(existing: list[dict], desired: list[dict], cfg: dict = DEFAULT_CONFIG) -> tuple[list, list, list]:
    """Match this run's desired orders against the paper orders still resting in the market.

    An existing order is KEPT (same id, original placement time, its remaining size) when its side and purpose
    are unchanged and its price is within requote_tolerance of the desired price. A closing ('reduce') order is
    kept only while its remaining size equals the whole position; an opening / top-up order only while its
    remaining size is not more than one share above what we would post now. Everything else is cancelled and
    the unmatched desired orders are placed fresh.

    existing: dict(id, side, px, remaining, purpose); desired: dict(side, px, qty, purpose).
    Returns (keep: list of (existing, desired), cancel: list of existing, place: list of desired)."""
    tol = cfg.get("requote_tolerance", 0.0) or 0.0
    left = [e for e in existing if e.get("remaining", 0) > 0]
    keep, place = [], []
    for d in desired:
        match = None
        for e in left:
            if e["side"] != d["side"] or (e.get("purpose") or "open") != d["purpose"]:
                continue
            if abs(e["px"] - d["px"]) > tol + 1e-9:
                continue
            if d["purpose"] == "reduce" and e["remaining"] != d["qty"]:
                continue
            if d["purpose"] != "reduce" and e["remaining"] > d["qty"] + 1:
                continue
            match = e
            break
        if match:
            left.remove(match)
            keep.append((match, d))
        else:
            place.append(d)
    cancel = left + [e for e in existing if e.get("remaining", 0) <= 0 and e not in left]
    return keep, cancel, place


def fresh_trades(trades: list[dict], seen: list | None) -> list[dict]:
    """Drop prints already counted by an earlier run. seen = [last trade time ms, [tids at that time]]."""
    if not seen:
        return list(trades)
    lt, tids = int(seen[0]), {str(t) for t in (seen[1] or [])}
    return [t for t in trades if int(t["time"]) > lt or (int(t["time"]) == lt and str(t.get("tid")) not in tids)]


def update_seen(trades: list[dict], seen: list | None) -> list | None:
    """New [last time, tids at that time] after looking at `trades` (keeps the old mark if nothing newer)."""
    if not trades:
        return seen
    mt = max(int(t["time"]) for t in trades)
    tids = sorted({str(t.get("tid")) for t in trades if int(t["time"]) == mt})
    if seen:
        lt = int(seen[0])
        if mt < lt:
            return seen
        if mt == lt:
            tids = sorted(set(tids) | {str(t) for t in (seen[1] or [])})
    return [mt, tids]


# ---------------------------------------------------------------- competition filter
def maker_of(trade: dict, yes_coin: bool = True) -> tuple[str | None, str | None]:
    """(maker address, maker's side in YES terms 'B' buy / 'A' sell) from a public recentTrades print.

    Hyperliquid prints `side` = the aggressor's side and `users` = [buyer, seller], so the maker is the seller on
    an aggressive buy ('B') and the buyer on an aggressive sell ('A'). Buying the NO coin is selling YES."""
    users = trade.get("users") or []
    if len(users) != 2:
        return None, None
    if trade.get("side") == "B":
        addr, side = users[1], "A"
    else:
        addr, side = users[0], "B"
    if not yes_coin:
        side = "A" if side == "B" else "B"
    return str(addr).lower(), side


def taker_of(trade: dict) -> str | None:
    users = trade.get("users") or []
    if len(users) != 2:
        return None
    return str(users[0] if trade.get("side") == "B" else users[1]).lower()


def competition(trades_yes: list[dict], trades_no: list[dict], book: dict | None, vol24: float, now_ms: int,
                cfg: dict = DEFAULT_CONFIG) -> dict:
    """Lightweight per-run version of the 2026-12-29 competition study (hip4 research, competition.py).

    From the public prints of the last comp_window_hours (YES coin and NO coin, NO prices converted to YES):
      known_bots        maker addresses in cfg["comp_bots"]
      two_sided_makers  addresses that made on both sides (bought and sold YES as maker)
      repeat_two_sided  addresses with >= 2 buys and >= 2 sells in any role
      competitors       distinct addresses that are a known bot or a two-sided maker
    opportunity = min(spread_c, 15) * min(1, vol24/200)^0.5 * min(1, takers/3) / (1 + two_sided + bots + 0.5*repeat)
    skip: spread < comp_min_spread, or competitors >= comp_max_competitors."""
    t0 = now_ms - int(cfg.get("comp_window_hours", 6.0) * 3600 * 1000)
    bots = {a.lower() for a in cfg.get("comp_bots") or []}
    prints = [(t, True) for t in trades_yes or [] if int(t.get("time", 0)) >= t0]
    prints += [(t, False) for t in trades_no or [] if int(t.get("time", 0)) >= t0]
    seen = set()
    msides, roles, takers = {}, {}, set()
    for t, yes in prints:
        key = (t.get("hash"), t.get("tid"), yes)
        if key in seen:
            continue
        seen.add(key)
        m, ms = maker_of(t, yes)
        if m:
            msides.setdefault(m, set()).add(ms)
        tk = taker_of(t)
        if tk:
            takers.add(tk)
        users = [str(u).lower() for u in (t.get("users") or [])]
        if len(users) == 2:
            buyer, seller = (users[0], users[1]) if yes else (users[1], users[0])   # in YES terms
            roles.setdefault(buyer, [0, 0])[0] += 1
            roles.setdefault(seller, [0, 0])[1] += 1
    known = {a for a in msides if a in bots}
    two = {a for a, s in msides.items() if len(s) == 2}
    rep = {a for a, (b, s) in roles.items() if b >= 2 and s >= 2}
    comp_addrs = known | two
    spread = None
    if book and book.get("bid") is not None and book.get("ask") is not None:
        spread = book["ask"] - book["bid"]
    sc = min((spread or 0) * 100, 15.0)
    comp = len(two) + len(known) + 0.5 * len(rep)
    score = sc * min(1.0, max(vol24, 0) / 200.0) ** 0.5 * min(1.0, len(takers) / 3.0) / (1.0 + comp)
    skip = None
    if spread is None:
        skip = "competition: no two-sided book"
    elif spread < cfg.get("comp_min_spread", 0.02) - 1e-9:
        skip = f"competition: spread under {cfg.get('comp_min_spread', 0.02)*100:g}c"
    elif len(comp_addrs) >= cfg.get("comp_max_competitors", 2):
        skip = f"competition: {cfg.get('comp_max_competitors', 2)}+ known-bot/two-sided makers"
    return dict(score=round(score, 3), spread=spread, prints=len(seen), known_bots=len(known), two_sided=len(two),
                repeat_two_sided=len(rep), competitors=len(comp_addrs), takers=len(takers),
                competitor_addrs=sorted(comp_addrs), skip=skip)
