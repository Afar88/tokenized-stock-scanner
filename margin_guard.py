#!/usr/bin/env python3
"""
Stage 4 — Margin & Liquidation Guard for 1x–5x Capital-Efficient Hedges.

Models Hyperliquid isolated short margin health, calculates distance to
liquidation, and recommends/applies automatic protection actions:
  - HEALTHY  (dist >= 25%) : no action
  - WARN     (15% <= dist < 25%) : log warning
  - CRITICAL (0% < dist < 15%) : auto top-up from idle USDC reserve if
                                  available, otherwise auto-trim both legs.
                                  The caller trims NOTIONAL only and keeps the
                                  full collateral on the remaining short (that
                                  is what moves the liquidation price away),
                                  books the trimmed slice and applies a
                                  cooldown (paper_trader.update_open_positions).

Maintenance margin: Hyperliquid MM = half the initial margin at the asset's max
leverage, i.e. mmr = 0.5 / maxLeverage (hl_info.maint_margin_rate_for); pass
it as `maint_margin_rate`. The 2.5% default below is the 20x-max case and is
only kept for back-compat; the paper flow uses the per-asset rate or the
conservative 5% when maxLeverage is unknown.
  - LIQUIDATED (dist <= 0%) : close simulated short at liquidation price
                              (spot leg remains on-chain for exit/unhedged log)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Conservative maintenance margin rate approximation for HIP-3 stock perps
DEFAULT_MAINT_MARGIN_RATE = 0.025  # 2.5% (matches ~20x max leverage tier)
WARN_DIST_PCT = 25.0
CRITICAL_DIST_PCT = 15.0
TARGET_SAFE_DIST_PCT = 30.0


@dataclass
class MarginHealth:
    status: str  # HEALTHY | WARN | CRITICAL | LIQUIDATED
    leverage: float
    notional_usd: float
    margin_usd: float
    buffer_usd: float
    total_collateral_usd: float
    maint_margin_usd: float
    liq_price_est: float
    cur_hl_px: float
    dist_to_liq_pct: float
    action: str  # NONE | WARN | TOP_UP | AUTO_TRIM | LIQUIDATE
    top_up_usd: float = 0.0
    trim_fraction: float = 0.0


def calc_short_liq_price(
    entry_hl_px: float,
    notional_usd: float,
    total_collateral_usd: float,
    maint_margin_rate: float = DEFAULT_MAINT_MARGIN_RATE,
) -> float:
    """
    Estimate isolated short liquidation price:
      equity(P) = total_collateral - (P - entry_px) * qty
      liquidated when equity(P) <= P * qty * maint_margin_rate
      => P_liq = (entry_px * qty + total_collateral) / (qty * (1 + maint_margin_rate))
    """
    if entry_hl_px <= 0 or notional_usd <= 0:
        return 0.0
    qty = notional_usd / entry_hl_px
    liq_px = (notional_usd + total_collateral_usd) / (qty * (1.0 + maint_margin_rate))
    return round(liq_px, 4)


def evaluate_short_margin(
    entry_hl_px: float,
    cur_hl_px: float,
    notional_usd: float,
    margin_usd: float,
    buffer_usd: float = 0.0,
    funding_accrued_usd: float = 0.0,
    reserve_available_usd: float = 0.0,
    maint_margin_rate: float = DEFAULT_MAINT_MARGIN_RATE,
    warn_dist_pct: float = WARN_DIST_PCT,
    critical_dist_pct: float = CRITICAL_DIST_PCT,
    target_dist_pct: float = TARGET_SAFE_DIST_PCT,
) -> MarginHealth:
    """Evaluate a single isolated short leg's margin health and safety action."""
    eff_collateral = max(0.0, margin_usd + buffer_usd + funding_accrued_usd)
    leverage = (notional_usd / margin_usd) if margin_usd > 0 else 1.0
    qty = (notional_usd / entry_hl_px) if entry_hl_px > 0 else 0.0
    maint_usd = cur_hl_px * qty * maint_margin_rate

    liq_px = calc_short_liq_price(entry_hl_px, notional_usd, eff_collateral, maint_margin_rate)
    dist_pct = ((liq_px - cur_hl_px) / cur_hl_px * 100.0) if (cur_hl_px > 0 and liq_px > 0) else 0.0

    # Liquidation check
    if dist_pct <= 0.0:
        return MarginHealth(
            status="LIQUIDATED",
            leverage=round(leverage, 2),
            notional_usd=round(notional_usd, 2),
            margin_usd=round(margin_usd, 2),
            buffer_usd=round(buffer_usd, 2),
            total_collateral_usd=round(eff_collateral, 2),
            maint_margin_usd=round(maint_usd, 2),
            liq_price_est=liq_px,
            cur_hl_px=cur_hl_px,
            dist_to_liq_pct=round(dist_pct, 2),
            action="LIQUIDATE",
        )

    if dist_pct < critical_dist_pct:
        # Compute collateral needed to lift liq_px to cur_hl_px * (1 + target_dist_pct / 100)
        desired_liq = cur_hl_px * (1.0 + target_dist_pct / 100.0)
        needed_total = desired_liq * qty * (1.0 + maint_margin_rate) - notional_usd
        top_up_needed = max(0.0, needed_total - eff_collateral)
        if reserve_available_usd >= top_up_needed and top_up_needed > 0:
            return MarginHealth(
                status="CRITICAL",
                leverage=round(leverage, 2),
                notional_usd=round(notional_usd, 2),
                margin_usd=round(margin_usd, 2),
                buffer_usd=round(buffer_usd, 2),
                total_collateral_usd=round(eff_collateral, 2),
                maint_margin_usd=round(maint_usd, 2),
                liq_price_est=liq_px,
                cur_hl_px=cur_hl_px,
                dist_to_liq_pct=round(dist_pct, 2),
                action="TOP_UP",
                top_up_usd=round(top_up_needed, 2),
            )
        # Otherwise auto-trim both legs proportionally (default 50% de-risk)
        return MarginHealth(
            status="CRITICAL",
            leverage=round(leverage, 2),
            notional_usd=round(notional_usd, 2),
            margin_usd=round(margin_usd, 2),
            buffer_usd=round(buffer_usd, 2),
            total_collateral_usd=round(eff_collateral, 2),
            maint_margin_usd=round(maint_usd, 2),
            liq_price_est=liq_px,
            cur_hl_px=cur_hl_px,
            dist_to_liq_pct=round(dist_pct, 2),
            action="AUTO_TRIM",
            top_up_usd=round(min(reserve_available_usd, top_up_needed), 2),
            trim_fraction=0.50,
        )

    if dist_pct < warn_dist_pct:
        return MarginHealth(
            status="WARN",
            leverage=round(leverage, 2),
            notional_usd=round(notional_usd, 2),
            margin_usd=round(margin_usd, 2),
            buffer_usd=round(buffer_usd, 2),
            total_collateral_usd=round(eff_collateral, 2),
            maint_margin_usd=round(maint_usd, 2),
            liq_price_est=liq_px,
            cur_hl_px=cur_hl_px,
            dist_to_liq_pct=round(dist_pct, 2),
            action="WARN",
        )

    return MarginHealth(
        status="HEALTHY",
        leverage=round(leverage, 2),
        notional_usd=round(notional_usd, 2),
        margin_usd=round(margin_usd, 2),
        buffer_usd=round(buffer_usd, 2),
        total_collateral_usd=round(eff_collateral, 2),
        maint_margin_usd=round(maint_usd, 2),
        liq_price_est=liq_px,
        cur_hl_px=cur_hl_px,
        dist_to_liq_pct=round(dist_pct, 2),
        action="NONE",
    )
