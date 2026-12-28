#!/usr/bin/env python3
"""
Stage 2 — Total Expected Edge Scoring, Volatility Tiers & Market Regime Engine.

Scores Spot + Hyperliquid Short routes beyond raw entry spread:
  Total Edge = Entry Net Spread (%)
             + Expected Funding over hold horizon (%)
             - Estimated Exit Cost (%)

Also defines per-ticker volatility tiers & safe leverage caps (1x–5x) and
detects US equity market open vs after-hours/weekend regimes.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# Leverage safety caps by volatility tier (used by Executor & Margin Guard)
VOLATILITY_TIERS: dict[str, dict[str, Any]] = {
    "volatile": {
        "maxLeverage": 2.0,
        "tickers": {"MSTR", "CRCL", "TSLA", "SOXL", "PLTR", "HOOD", "COIN"},
    },
    "standard": {
        "maxLeverage": 3.0,
        "tickers": {"NVDA", "MU", "AMD", "AVGO", "INTC", "ORCL", "TSM", "BABA", "MRVL", "NFLX", "META", "AMZN", "GOOGL"},
    },
    "bluechip": {
        "maxLeverage": 5.0,
        "tickers": {"AAPL", "MSFT", "LLY", "KO", "MCD", "SPY", "QQQ", "GLD", "SLV"},
    },
}


def get_volatility_tier(ticker: str) -> tuple[str, float]:
    """Return (tier_name, max_safe_leverage) for a ticker."""
    t = ticker.upper()
    for tier, cfg in VOLATILITY_TIERS.items():
        if t in cfg["tickers"]:
            return tier, float(cfg["maxLeverage"])
    return "standard", 3.0


def clamp_leverage(ticker: str, requested_leverage: float) -> tuple[float, str, bool]:
    """Clamp requested leverage (1x–5x) to the ticker's volatility-tier cap."""
    tier, max_lev = get_volatility_tier(ticker)
    req = max(1.0, float(requested_leverage))
    if req > max_lev:
        return max_lev, tier, True
    return req, tier, False


def get_market_regime(now_utc: datetime | None = None) -> dict[str, Any]:
    """Classify current US regular equity hours (Mon–Fri 09:30–16:00 ET)."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(ET)
    weekday = now.weekday()  # 0=Mon, 6=Sun
    mins = now.hour * 60 + now.minute
    is_weekend = weekday >= 5
    is_open = (not is_weekend) and (9 * 60 + 30 <= mins < 16 * 60)
    if is_weekend:
        regime = "weekend"
    elif is_open:
        regime = "us_market_open"
    else:
        regime = "after_hours"
    return {
        "regime": regime,
        "isUsOpen": is_open,
        "isWeekendOrAfterHours": not is_open,
        "etTime": now.strftime("%Y-%m-%d %H:%M %Z"),
    }


def score_verified_route(
    route: dict[str, Any],
    hold_days: float = 3.0,
    est_exit_dex_fee_pct: float = 0.05,
    hl_exit_fee_pct: float = 0.045,
    negative_funding_cutoff_apr: float = -20.0,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Compute Total Expected Edge Score combining:
      - Verified entry net spread (%)
      - Expected Hyperliquid funding carry over `hold_days`
      - Estimated exit costs (DEX swap + gas + HL taker fee)
    """
    funding_apr = float(route.get("fundingAprPct") or 0.0)
    expected_funding_pct = funding_apr * (hold_days / 365.0)
    est_exit_cost_pct = est_exit_dex_fee_pct + hl_exit_fee_pct + float(route.get("gasPct") or 0.0)

    entry_net = float(route.get("netEntryPct") or 0.0)
    total_edge_pct = entry_net + expected_funding_pct - est_exit_cost_pct
    total_edge_usd = float(route["sizeUsd"]) * total_edge_pct / 100.0

    regime = get_market_regime(now_utc)
    tier, max_lev = get_volatility_tier(route["ticker"])

    flags: list[str] = []
    if funding_apr <= negative_funding_cutoff_apr:
        flags.append("NEGATIVE_FUNDING_TRAP")
    elif funding_apr >= 10.0:
        flags.append("HIGH_POSITIVE_CARRY")
    if regime["isWeekendOrAfterHours"] and route["grossSpreadPct"] >= 0.40:
        flags.append("OFF_HOURS_DISLOCATION")
    if entry_net > 0 and total_edge_pct > 0:
        flags.append("ACTIONABLE_EDGE")
    elif entry_net > 0 and total_edge_pct <= 0:
        flags.append("THIN_AFTER_EXIT")

    return {
        **route,
        "holdDays": hold_days,
        "expectedFundingPct": round(expected_funding_pct, 3),
        "estExitCostPct": round(est_exit_cost_pct, 3),
        "totalEdgePct": round(total_edge_pct, 3),
        "totalEdgeUsd": round(total_edge_usd, 2),
        "regime": regime["regime"],
        "volatilityTier": tier,
        "maxSafeLeverage": max_lev,
        "flags": flags,
        "skipReason": (
            "NEGATIVE_FUNDING_TRAP"
            if funding_apr <= negative_funding_cutoff_apr
            else None
        ),
    }


def evaluate_exit_signal(
    entry_spot_px: float,
    entry_hl_px: float,
    cur_spot_px: float,
    cur_hl_px: float,
    funding_apr_pct: float,
    hours_held: float,
    converge_basis_pct: float = 0.05,
    take_profit_net_pct: float = 0.60,
    funding_flip_apr: float = -25.0,
    max_hold_hours: float = 168.0,
    est_roundtrip_pnl_pct: float | None = None,
) -> tuple[bool, str | None]:
    """Decide whether an open Spot + HL Short position should exit."""
    if cur_spot_px <= 0 or cur_hl_px <= 0:
        return False, None

    cur_basis_pct = (cur_hl_px - cur_spot_px) / cur_spot_px * 100.0

    # 1) Severe negative funding flip (shorts bleeding fast)
    if funding_apr_pct <= funding_flip_apr and hours_held >= 1.0:
        return True, f"FUNDING_FLIP ({funding_apr_pct:+.1f}% APR)"

    # 2) Take-profit target hit
    if est_roundtrip_pnl_pct is not None and est_roundtrip_pnl_pct >= take_profit_net_pct:
        return True, f"TAKE_PROFIT ({est_roundtrip_pnl_pct:+.2f}%)"

    # 3) Basis converged (perp no longer trades at a premium over spot)
    if cur_basis_pct <= converge_basis_pct and hours_held >= 0.25:
        return True, f"CONVERGED (basis {cur_basis_pct:+.3f}%)"

    # 4) Max holding window reached
    if hours_held >= max_hold_hours:
        return True, f"MAX_HOLD ({hours_held:.1f}h)"

    return False, None
