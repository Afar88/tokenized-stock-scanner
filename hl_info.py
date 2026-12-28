#!/usr/bin/env python3
"""
Hyperliquid HIP-3 (`xyz` dex) helpers: trailing funding projection & per-market taker fees.

Zero external dependencies (Python stdlib only). All network access goes
through an injectable `post` callable so the logic is unit-testable offline.

Funding
-------
A single hourly funding print on xyz markets is extremely noisy (observed
spikes from about -1100% to +1050% APR within three weeks, while the median sits
near +5.5% APR). We therefore project expected carry from the *trailing median*
of hourly `fundingHistory` over a configurable lookback (default 7 days), and
keep a short 24h median for exit decisions. The latest reading is kept only for
display.

Fees
----
`metaAndAssetCtxs` / `meta` with `dex="xyz"` return, per asset, `growthMode`
("enabled" or absent) and `deployerFeeScale`. Per the official Hyperliquid fee
docs (trading/fees and HIP-3 deployer actions):

    s <= 1 : user fee = base * (1 + s)
    s  > 1 : user fee = base * 2s
    growth mode: all-in user fee * 0.1

With the tier-0 core perp taker of 4.5 bps and trade.xyz's scale of 1.0 that is
9.0 bps standard and 0.9 bps in growth mode. Missing/unknown data falls back to
the conservative standard rate.
"""

from __future__ import annotations

import json
import statistics
import threading
import time
import urllib.request
from typing import Any, Callable, Iterable

HL_INFO_URL = "https://api.hyperliquid.xyz/info"

# Hyperliquid core perp taker / maker fees at tier 0 (no staking/referral discount)
HL_CORE_TAKER_BPS = 4.5
HL_CORE_MAKER_BPS = 1.5
GROWTH_MODE_MULTIPLIER = 0.1
# Conservative default if per-asset fee data is unavailable (standard HIP-3, scale 1.0)
HL_XYZ_STANDARD_TAKER_BPS = 9.0

HOURS_PER_YEAR = 24.0 * 365.0
FUNDING_HISTORY_PAGE_LIMIT = 500  # max rows the info API returns per call

PostFn = Callable[[dict[str, Any]], Any]


def hl_info_post(payload: dict[str, Any], timeout: int = 12) -> Any:
    req = urllib.request.Request(
        HL_INFO_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ----------------------------------------------------------------------------
# Fees
# ----------------------------------------------------------------------------

def is_growth_mode(asset_meta: dict[str, Any] | None) -> bool:
    """True only when the asset's universe entry explicitly says growth mode is on."""
    if not asset_meta:
        return False
    gm = asset_meta.get("growthMode")
    if isinstance(gm, bool):
        return gm
    return str(gm or "").strip().lower() in ("enabled", "true", "on")


def hip3_taker_bps(
    growth_mode: bool,
    deployer_fee_scale: float | None = 1.0,
    core_taker_bps: float = HL_CORE_TAKER_BPS,
) -> float:
    """All-in HIP-3 taker fee in bps per the official Hyperliquid fee formula."""
    try:
        s = float(deployer_fee_scale) if deployer_fee_scale is not None else 1.0
    except (TypeError, ValueError):
        s = 1.0
    s = max(0.0, s)
    fee = core_taker_bps * (1.0 + s) if s <= 1.0 else core_taker_bps * 2.0 * s
    if growth_mode:
        fee *= GROWTH_MODE_MULTIPLIER
    return round(fee, 4)


def hip3_maker_bps(growth_mode: bool, deployer_fee_scale: float | None = 1.0,
                   core_maker_bps: float = HL_CORE_MAKER_BPS) -> float:
    """
    All-in HIP-3 MAKER fee in bps: the same deployer-scale and growth-mode
    multipliers as the taker fee, applied to the tier-0 core maker fee (1.5 bps).
    trade.xyz (scale 1.0): 3.0 bps standard, 0.3 bps in growth mode. Tier-0
    accounts get no rebate (rebates need >0.5% of 14d maker volume share, and
    growth mode cuts them by 90% too).
    """
    return hip3_taker_bps(growth_mode, deployer_fee_scale, core_taker_bps=core_maker_bps)


def select_hl_maker_bps(asset_meta: dict[str, Any] | None) -> tuple[float, str]:
    """(maker bps, source) for one market; conservative standard 3.0 bps without data."""
    if not asset_meta:
        return hip3_maker_bps(False, 1.0), "default"
    growth = is_growth_mode(asset_meta)
    return hip3_maker_bps(growth, asset_meta.get("deployerFeeScale")), ("growth" if growth else "standard")


def select_hl_taker_bps(
    asset_meta: dict[str, Any] | None,
    override_bps: float | None = None,
) -> tuple[float, str]:
    """
    Pick the HL taker fee for one market.

    Returns (bps, source) where source is one of:
      "override"  - user forced a value with --hl-taker-bps
      "growth"    - asset reports growthMode=enabled
      "standard"  - asset reports no growth mode
      "default"   - no per-asset data: conservative standard rate
    """
    if override_bps is not None:
        return float(override_bps), "override"
    if not asset_meta:
        return HL_XYZ_STANDARD_TAKER_BPS, "default"
    growth = is_growth_mode(asset_meta)
    bps = hip3_taker_bps(growth, asset_meta.get("deployerFeeScale"))
    return bps, ("growth" if growth else "standard")


# ----------------------------------------------------------------------------
# Funding
# ----------------------------------------------------------------------------

def rate_to_apr_pct(hourly_rate: float) -> float:
    return hourly_rate * HOURS_PER_YEAR * 100.0


def median_funding_apr_pct(hourly_rates: Iterable[float]) -> float | None:
    """Median of hourly funding rates, annualised to APR %. None if empty."""
    rates = [float(r) for r in hourly_rates]
    if not rates:
        return None
    return rate_to_apr_pct(statistics.median(rates))


def mean_funding_apr_pct(hourly_rates: Iterable[float]) -> float | None:
    """Plain mean of hourly funding rates, annualised to APR %. None if empty."""
    rates = [float(r) for r in hourly_rates]
    if not rates:
        return None
    return rate_to_apr_pct(statistics.fmean(rates))


def trimmed_mean_funding_apr_pct(hourly_rates: Iterable[float], trim: float = 0.10) -> float | None:
    """
    Mean after dropping the lowest and highest `trim` fraction of hourly rates
    (10% each side by default), annualised to APR %. None if empty.
    """
    rates = sorted(float(r) for r in hourly_rates)
    if not rates:
        return None
    k = int(len(rates) * max(0.0, min(0.49, trim)))
    core = rates[k:len(rates) - k] if len(rates) - 2 * k > 0 else rates
    return rate_to_apr_pct(statistics.fmean(core))


def conservative_funding_apr_pct(median_apr: float | None, trimmed_mean_apr: float | None) -> tuple[float | None, str]:
    """
    The lower (more conservative for a short that receives funding) of the
    median and the trimmed mean. Returns (apr, basis) with basis
    "median" | "trimmed_mean" | "none".
    """
    if median_apr is None and trimmed_mean_apr is None:
        return None, "none"
    if trimmed_mean_apr is None:
        return median_apr, "median"
    if median_apr is None:
        return trimmed_mean_apr, "trimmed_mean"
    return (median_apr, "median") if median_apr <= trimmed_mean_apr else (trimmed_mean_apr, "trimmed_mean")


def fetch_funding_history(
    coin: str,
    start_ms: int,
    end_ms: int | None = None,
    post: PostFn = hl_info_post,
    max_pages: int = 10,
) -> list[dict[str, Any]]:
    """Fetch hourly fundingHistory rows for `coin` since `start_ms` (paginated)."""
    rows: list[dict[str, Any]] = []
    cursor = int(start_ms)
    for _ in range(max_pages):
        payload: dict[str, Any] = {"type": "fundingHistory", "coin": coin, "startTime": cursor}
        if end_ms is not None:
            payload["endTime"] = int(end_ms)
        page = post(payload) or []
        if not isinstance(page, list) or not page:
            break
        rows.extend(page)
        if len(page) < FUNDING_HISTORY_PAGE_LIMIT:
            break
        last_t = int(page[-1].get("time") or 0)
        if last_t <= cursor:
            break
        cursor = last_t + 1
    return rows


def project_funding(
    rows: list[dict[str, Any]],
    now_ms: int,
    lookback_days: float = 7.0,
    short_window_hours: float = 24.0,
    latest_apr_pct: float | None = None,
    mid_window_hours: float = 72.0,
) -> dict[str, Any]:
    """
    Turn fundingHistory rows into a projection dict:
      fundingAprPct             - projection APR: the LOWER of the trailing median
                                  and the 10% trimmed mean over lookback (0.0 if unavailable)
      fundingAprMedianPct       - trailing median over lookback (reported)
      fundingAprMeanPct         - plain mean over lookback (reported; tail-sensitive)
      fundingAprTrimmedMeanPct  - 10% trimmed mean over lookback (reported)
      fundingProjectionBasis    - which of median / trimmed_mean was used
      fundingApr24hMedianPct    - trailing median over the short window (exit signal)
      fundingApr24hTrimmedMeanPct - trimmed mean over the short window (exit signal)
      fundingApr3dMedianPct / fundingApr3dTrimmedMeanPct - same over the mid window
                                  (carry mode: entry confirmation and the slow exit)
      fundingAprLatestPct       - most recent reading (display only)
      fundingHistoryOk          - False when no usable history (projection forced to 0)
    """
    lb_start = now_ms - int(lookback_days * 86_400_000)
    sw_start = now_ms - int(short_window_hours * 3_600_000)
    pts: list[tuple[int, float]] = []
    for r in rows or []:
        try:
            pts.append((int(r["time"]), float(r["fundingRate"])))
        except (KeyError, TypeError, ValueError):
            continue
    pts.sort()
    lb = [rate for t, rate in pts if lb_start <= t <= now_ms]
    sw = [rate for t, rate in pts if sw_start <= t <= now_ms]
    mw_start = now_ms - int(mid_window_hours * 3_600_000)
    mw = [rate for t, rate in pts if mw_start <= t <= now_ms]

    med = median_funding_apr_pct(lb)
    mean = mean_funding_apr_pct(lb)
    tmean = trimmed_mean_funding_apr_pct(lb)
    proj, basis = conservative_funding_apr_pct(med, tmean)
    med_short = median_funding_apr_pct(sw)
    tmean_short = trimmed_mean_funding_apr_pct(sw)
    latest = latest_apr_pct
    if latest is None and pts:
        latest = rate_to_apr_pct(pts[-1][1])

    ok = med is not None

    def _r(v: float | None) -> float | None:
        return round(v, 2) if v is not None else None

    return {
        "fundingAprPct": round(proj, 2) if ok and proj is not None else 0.0,
        "fundingAprMedianPct": _r(med),
        "fundingAprMeanPct": _r(mean),
        "fundingAprTrimmedMeanPct": _r(tmean),
        "fundingProjectionBasis": basis if ok else "none",
        "fundingApr24hMedianPct": round(med_short, 2) if med_short is not None else None,
        "fundingApr24hTrimmedMeanPct": _r(tmean_short),
        "fundingApr3dMedianPct": _r(median_funding_apr_pct(mw)),
        "fundingApr3dTrimmedMeanPct": _r(trimmed_mean_funding_apr_pct(mw)),
        "fundingAprLatestPct": round(latest, 2) if latest is not None else None,
        "fundingLookbackDays": lookback_days,
        "fundingSamples": len(lb),
        "fundingHistoryOk": ok,
    }


class FundingProjector:
    """Fetches fundingHistory once per coin per run (thread-safe cache)."""

    def __init__(
        self,
        lookback_days: float = 7.0,
        short_window_hours: float = 24.0,
        post: PostFn = hl_info_post,
        now_ms: int | None = None,
    ) -> None:
        self.lookback_days = float(lookback_days)
        self.short_window_hours = float(short_window_hours)
        self._post = post
        self._now_ms = now_ms
        self._cache: dict[str, list[dict[str, Any]] | None] = {}
        self._lock = threading.Lock()

    def now_ms(self) -> int:
        return self._now_ms if self._now_ms is not None else int(time.time() * 1000)

    def _rows(self, coin: str) -> list[dict[str, Any]] | None:
        with self._lock:
            if coin in self._cache:
                return self._cache[coin]
        span_days = max(self.lookback_days, self.short_window_hours / 24.0, 3.0)
        start = self.now_ms() - int(span_days * 86_400_000)
        try:
            rows: list[dict[str, Any]] | None = fetch_funding_history(coin, start, post=self._post)
        except Exception:
            rows = None
        with self._lock:
            self._cache[coin] = rows
        return rows

    def project(self, coin: str, latest_apr_pct: float | None = None) -> dict[str, Any]:
        rows = self._rows(coin)
        return project_funding(
            rows or [],
            now_ms=self.now_ms(),
            lookback_days=self.lookback_days,
            short_window_hours=self.short_window_hours,
            latest_apr_pct=latest_apr_pct,
        )

    @property
    def fetch_count(self) -> int:
        return len(self._cache)


# ----------------------------------------------------------------------------
# Margin: per-asset maintenance margin from max leverage
# ----------------------------------------------------------------------------

# Used when an asset's maxLeverage is unknown: 10x max -> 5% MM (the highest MM
# among trade.xyz single-stock perps, i.e. the conservative choice).
CONSERVATIVE_MAINT_MARGIN_RATE = 0.05


def maint_margin_rate_for(max_leverage: float | None) -> tuple[float, str]:
    """
    Hyperliquid maintenance margin = half of the initial margin at max leverage:
    mmr = 0.5 / maxLeverage. Returns (rate, source) where source is "meta" or
    "fallback" (conservative 5%).
    """
    try:
        ml = float(max_leverage) if max_leverage is not None else 0.0
    except (TypeError, ValueError):
        ml = 0.0
    if ml >= 1.0:
        return round(0.5 / ml, 6), "meta"
    return CONSERVATIVE_MAINT_MARGIN_RATE, "fallback"


def fetch_xyz_max_leverage(post: PostFn = hl_info_post) -> dict[str, float]:
    """{coin: maxLeverage} from `meta` with dex="xyz" ({} on any failure)."""
    try:
        meta = post({"type": "meta", "dex": "xyz"}) or {}
        return {
            u["name"]: float(u["maxLeverage"])
            for u in meta.get("universe") or []
            if u.get("name") and u.get("maxLeverage")
        }
    except Exception:
        return {}


# ----------------------------------------------------------------------------
# Market history: candles (intra-gap liquidation checks, volatility filter)
# and realized funding between two timestamps
# ----------------------------------------------------------------------------

def fetch_candles(
    coin: str,
    start_ms: int,
    end_ms: int,
    interval: str = "1m",
    post: PostFn = hl_info_post,
) -> list[dict[str, Any]]:
    """HL `candleSnapshot` rows ({t, o, h, l, c, ...}); [] on failure."""
    try:
        rows = post({"type": "candleSnapshot",
                     "req": {"coin": coin, "interval": interval, "startTime": int(start_ms), "endTime": int(end_ms)}})
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def candle_interval_for_gap(gap_ms: int) -> str:
    """1m candles for gaps up to 3 days (max ~5000 rows per call), 5m beyond that."""
    return "1m" if gap_ms <= 3 * 86_400_000 else "5m"


def range_pct(candles: list[dict[str, Any]]) -> float | None:
    """(max high - min low) / min low in %, or None without usable candles."""
    hs, ls = [], []
    for c in candles or []:
        try:
            hs.append(float(c["h"]))
            ls.append(float(c["l"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not hs or not ls or min(ls) <= 0:
        return None
    return (max(hs) - min(ls)) / min(ls) * 100.0


class MarketHistory:
    """
    Per-run cached access to HL candles and fundingHistory (injectable `post`).

      max_high(coin, start_ms, end_ms) -> highest traded price in the window or None
      funding_rates(coin, start_ms, end_ms) -> list of hourly rates in (start, end] or None
      recent_candles(coin, minutes) -> 1m candles for the last `minutes`
    """

    def __init__(self, post: PostFn = hl_info_post, now_ms: int | None = None) -> None:
        self._post = post
        self._now_ms = now_ms
        self._candles: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def now_ms(self) -> int:
        return self._now_ms if self._now_ms is not None else int(time.time() * 1000)

    def max_high(self, coin: str, start_ms: int, end_ms: int | None = None) -> float | None:
        end = int(end_ms if end_ms is not None else self.now_ms())
        if end <= start_ms:
            return None
        rows = fetch_candles(coin, start_ms, end, candle_interval_for_gap(end - int(start_ms)), post=self._post)
        highs = []
        for c in rows:
            try:
                highs.append(float(c["h"]))
            except (KeyError, TypeError, ValueError):
                continue
        return max(highs) if highs else None

    def funding_rates(self, coin: str, start_ms: int, end_ms: int | None = None) -> list[float] | None:
        end = int(end_ms if end_ms is not None else self.now_ms())
        try:
            rows = fetch_funding_history(coin, int(start_ms), end, post=self._post)
        except Exception:
            return None
        out = []
        for r in rows:
            try:
                t = int(r["time"])
                if int(start_ms) < t <= end:
                    out.append(float(r["fundingRate"]))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def recent_candles(self, coin: str, minutes: int = 60) -> list[dict[str, Any]]:
        key = (coin, int(minutes))
        with self._lock:
            if key in self._candles:
                return self._candles[key]
        now = self.now_ms()
        rows = fetch_candles(coin, now - int(minutes) * 60_000, now, "1m", post=self._post)
        with self._lock:
            self._candles[key] = rows
        return rows
