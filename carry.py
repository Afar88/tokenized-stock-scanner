#!/usr/bin/env python3
"""
Funding-carry strategy (the paper default since 2026-12-29).

Hold the tokenized stock and short the same share count on the Hyperliquid xyz
perp, and collect the funding the short is paid. There is no take-profit: a
position is held until its funding fades, a clearly better pair is worth the
switch, or a risk rule forces it out.

Funding statistics (APR %, from hourly fundingHistory; each is the LOWER of the
window's median and 10% trimmed mean, so one spike cannot carry a decision):
  F7  - 7-day window   (entry level and ranking)
  F3  - 3-day window   (entry confirmation and the slow exit)
  F24 - 24-hour window (sharp-flip exit)

Rules (defaults chosen on the 62-day study, kept few and round; see README
"Funding-carry mode" for the backtest):
  cost    rt = est. exit cost + max(0, -entry net)   (no credit for a discount)
          exit cost = HL taker fee + gas + max(0.03%, entry price impact)
  score   expected carry APR = F7 - rt * 365 / hold_days          (hold 30 days)
  entry   min(F7, F3) >= 5% APR, F24 above the flip level,
          spot no more than 0.25% above the perp's per-share bid,
          rt paid back by F7 within 7 days, pool deep enough, risk rules pass
  exit    F3 < 1% APR (hysteresis vs the 5% entry) or F24 <= -25% APR
  rotate  slots full and the best candidate's score, after also paying the
          held position's exit cost, beats the weakest held F7 by >= 2 APR
          points; the held position must be >= 72h old; one rotation per run
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass
class CarryConfig:
    entry_apr: float = 5.0
    exit_apr: float = 1.0
    flip_apr: float = -25.0
    max_adverse_pct: float = 0.25
    payback_days: float = 7.0
    hold_days: float = 30.0
    rotate_margin_apr: float = 2.0
    min_hold_rotate_hours: float = 72.0
    slots: int = 5
    exit_dex_min_pct: float = 0.03
    min_size_fraction: float = 0.25   # skip a pair whose pool cap allows less than this share of a slot


def conservative(*vals: float | None) -> float | None:
    """Lower of the available statistics (None when none is available)."""
    xs = [float(v) for v in vals if v is not None]
    return min(xs) if xs else None


def funding_windows(info: dict[str, Any]) -> tuple[float | None, float | None, float | None]:
    """(F7, F3, F24) from a route / HL info dict carrying the projector fields."""
    if info.get("fundingHistoryOk") is False:
        return None, None, None
    f7 = conservative(info.get("fundingAprMedianPct"), info.get("fundingAprTrimmedMeanPct"))
    f3 = conservative(info.get("fundingApr3dMedianPct"), info.get("fundingApr3dTrimmedMeanPct"))
    f24 = conservative(info.get("fundingApr24hMedianPct"), info.get("fundingApr24hTrimmedMeanPct"))
    return f7, f3, f24


def est_exit_cost_pct(route: dict[str, Any], cfg: CarryConfig) -> float:
    fee = float(route.get("hlFeePct") if route.get("hlFeePct") is not None else 0.09)
    gas = float(route.get("gasPct") or 0.0)
    impact = abs(float(route.get("priceImpactPct") or 0.0))
    return fee + gas + max(cfg.exit_dex_min_pct, impact)


def score_carry_route(route: dict[str, Any], cfg: CarryConfig) -> dict[str, Any]:
    """
    Carry metrics for one quoted route. Returns the fields to merge into it:
      carryF7/F3/F24, carryEntryCostPct, carryExitCostPct, carryRtPct,
      carryPaybackDays, carryScoreApr, adverseBasisPct, carrySkip (None = enterable)
    """
    f7, f3, f24 = funding_windows(route)
    out: dict[str, Any] = {"carryF7": _r(f7), "carryF3": _r(f3), "carryF24": _r(f24)}
    net = route.get("netEntryPct")
    gross = route.get("grossSpreadPct")
    if net is None or gross is None or not route.get("executable"):
        out.update({"carryScoreApr": None, "carrySkip": route.get("skipReason") or "NON_EXECUTABLE_QUOTE"})
        return out
    exit_c = est_exit_cost_pct(route, cfg)
    entry_c = max(0.0, -float(net))
    rt = exit_c + entry_c
    adverse = max(0.0, -float(gross))
    out.update({
        "carryEntryCostPct": round(entry_c, 4),
        "carryExitCostPct": round(exit_c, 4),
        "carryRtPct": round(rt, 4),
        "adverseBasisPct": round(adverse, 4),
    })
    if f7 is None or f3 is None:
        out.update({"carryScoreApr": None, "carryPaybackDays": None, "carrySkip": "FUNDING_HISTORY_UNAVAILABLE"})
        return out
    score = f7 - rt * 365.0 / cfg.hold_days
    payback = (rt / f7 * 365.0) if f7 > 0 else None
    out.update({"carryScoreApr": round(score, 3), "carryPaybackDays": round(payback, 2) if payback is not None else None})
    skip = None
    if min(f7, f3) < cfg.entry_apr:
        skip = f"CARRY_FUNDING_BELOW_ENTRY (F7 {f7:+.2f}%, F3 {f3:+.2f}% < {cfg.entry_apr:g}%)"
    elif f24 is not None and f24 <= cfg.flip_apr:
        skip = f"CARRY_FUNDING_FLIP (F24 {f24:+.1f}%)"
    elif adverse > cfg.max_adverse_pct:
        skip = f"CARRY_BASIS_ADVERSE (spot {adverse:.3f}% over perp > {cfg.max_adverse_pct:g}%)"
    elif payback is None or payback > cfg.payback_days:
        skip = f"CARRY_PAYBACK_SLOW ({payback if payback is not None else float('inf'):.1f}d > {cfg.payback_days:g}d)"
    out["carrySkip"] = skip
    return out


def carry_exit_reason(f3: float | None, f24: float | None, hours_held: float, cfg: CarryConfig) -> str | None:
    """Funding-driven exit for an open carry position (None = keep holding)."""
    if f24 is not None and f24 <= cfg.flip_apr and hours_held >= 1.0:
        return f"FUNDING_FLIP (F24 {f24:+.1f}% APR)"
    if f3 is not None and f3 < cfg.exit_apr:
        return f"FUNDING_LOW (F3 {f3:+.2f}% < {cfg.exit_apr:g}% APR)"
    return None


def pool_capped_size(slot_usd: float, pool_liq_usd: float | None, max_pool_share_pct: float | None) -> float:
    """Equal weight up to the pool capacity cap (open notional <= pct of pool liquidity)."""
    if not max_pool_share_pct or not pool_liq_usd or pool_liq_usd <= 0:
        return float(slot_usd)
    return float(min(slot_usd, pool_liq_usd * max_pool_share_pct / 100.0))


def scale_route(route: dict[str, Any], new_size: float) -> dict[str, Any]:
    """Copy of a quoted route resized to `new_size` USD (quotes at the larger size stay conservative)."""
    old = float(route["sizeUsd"])
    if old <= 0 or abs(new_size - old) < 1e-9:
        return dict(route)
    f = new_size / old
    r = dict(route)
    r["sizeUsd"] = round(new_size, 2)
    for k in ("qty", "rawQty", "hlFeeUsd", "netEntryUsd", "totalEdgeUsd"):
        if r.get(k) is not None:
            r[k] = float(r[k]) * f
    r["sizeScaledFrom"] = old
    return r


def plan_entries(
    candidates: Iterable[dict[str, Any]],
    open_positions: list[dict[str, Any]],
    held_f7: dict[int, float | None],
    held_exit_cost_pct: dict[int, float],
    hours_held: dict[int, float],
    cfg: CarryConfig,
    entries_blocked: bool = False,
) -> dict[str, Any]:
    """
    Decide this run's carry entries and (at most one) rotation.

    candidates: scored routes with no skipReason (risk rules and confirmation
    already applied). One position per HL coin. Returns
      {"open": [route, ...], "rotate": {"closeId", "route", "reason"} | None}
    """
    held_coins = {p["hl_coin"] for p in open_positions}
    ranked = sorted((c for c in candidates if c.get("carryScoreApr") is not None),
                    key=lambda c: float(c["carryScoreApr"]), reverse=True)
    out: dict[str, Any] = {"open": [], "rotate": None}
    if entries_blocked:
        return out
    free = cfg.slots - len(open_positions)
    taken = set(held_coins)
    for c in ranked:
        if c["hlCoin"] in taken:
            continue
        if free > 0:
            out["open"].append(c)
            taken.add(c["hlCoin"])
            free -= 1
            continue
        # slots full: weakest eligible held position vs this (best remaining) candidate
        eligible = [p for p in open_positions if hours_held.get(p["id"], 0.0) >= cfg.min_hold_rotate_hours]
        if not eligible:
            break
        weakest = min(eligible, key=lambda p: (held_f7.get(p["id"]) if held_f7.get(p["id"]) is not None else -1e9))
        hf = held_f7.get(weakest["id"])
        hf = hf if hf is not None else 0.0
        switch_score = float(c["carryF7"]) - (float(c["carryRtPct"]) + held_exit_cost_pct.get(weakest["id"], 0.0)) \
            * 365.0 / cfg.hold_days
        if switch_score - hf >= cfg.rotate_margin_apr:
            out["rotate"] = {
                "closeId": weakest["id"], "route": c,
                "reason": f"ROTATE -> {c['symbol']} (score {switch_score:+.2f}% vs held F7 {hf:+.2f}% APR)",
            }
        break
    return out


def _r(v: float | None) -> float | None:
    return round(v, 3) if v is not None else None
