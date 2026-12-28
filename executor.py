#!/usr/bin/env python3
"""
Stage 3 — Dual-Venue Execution Engine (Dry-Run / Paper Default).

Implements the safe two-legged Spot + Hyperliquid Short state machine:
  PRECHECK -> SPOT_LEG -> CONFIRM -> HL_SHORT_LEG -> ACTIVE
                                           |
                                     (failure)
                                           v
                                       ROLLBACK (unwind spot leg)

Live signing is intentionally disabled unless LIVE_TRADING_ENABLED=1 AND a
user-supplied live adapter is plugged in. No private keys are stored or read
by default, and no external alert service (e.g., Telegram) is required.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from signals import clamp_leverage, get_volatility_tier


@dataclass
class ExecutionLimits:
    max_open_positions: int = 5
    max_ticker_notional_usd: float = 5_000.0
    daily_loss_limit_usd: float = 150.0
    max_slippage_bps: int = 50
    min_net_entry_pct: float = 0.15
    min_total_edge_pct: float = 0.0
    requested_leverage: float = 1.0
    # Per-tier caps that override the long-run tier caps (e.g. the interim
    # {"volatile": 1, "standard": 2, "bluechip": 3}); None keeps signals.VOLATILITY_TIERS.
    leverage_caps: dict[str, float] | None = None
    # One open position per (ticker, token address)
    one_position_per_route: bool = True
    # Carry mode: at most one open position per HL perp (no stacking shorts on one coin)
    one_position_per_coin: bool = False
    # Open notional on a token (existing + this fill) must stay within this %
    # of its healthy-pool liquidity (signal["poolLiqUsd"]); None disables.
    max_pool_share_pct: float | None = None


@dataclass
class ExecutionResult:
    ok: bool
    state: str  # ACTIVE | REJECTED | ROLLED_BACK | BLOCKED_LIVE
    reason: str
    leverage_used: float = 1.0
    leverage_clamped: bool = False
    volatility_tier: str = "standard"
    spot_fill: dict[str, Any] = field(default_factory=dict)
    hl_fill: dict[str, Any] = field(default_factory=dict)
    rollback_fill: dict[str, Any] = field(default_factory=dict)
    history: list[str] = field(default_factory=list)


class VenueAdapter(Protocol):
    def execute_spot_buy(self, signal: dict[str, Any], max_slippage_bps: int) -> dict[str, Any]: ...
    def execute_spot_sell(self, signal: dict[str, Any], qty: float, max_slippage_bps: int) -> dict[str, Any]: ...
    def execute_hl_short(self, signal: dict[str, Any], qty: float, leverage: float) -> dict[str, Any]: ...


class PaperVenueAdapter:
    """Zero-risk simulated execution adapter using verified live quotes."""

    def __init__(self, simulate_hedge_fail: bool = False) -> None:
        self.simulate_hedge_fail = simulate_hedge_fail

    def execute_spot_buy(self, signal: dict[str, Any], max_slippage_bps: int) -> dict[str, Any]:
        return {
            "ok": True,
            "mode": "paper",
            "qty": float(signal["qty"]),
            "fillPx": float(signal["buyPx"]),
            "gasUsd": float(signal.get("gasUsd") or 0.0),
            "txRef": f"paper-buy-{signal['ticker']}-{int(datetime.now(timezone.utc).timestamp())}",
        }

    def execute_spot_sell(self, signal: dict[str, Any], qty: float, max_slippage_bps: int) -> dict[str, Any]:
        # Rollback unwind models realistic small slippage cost
        unwind_px = float(signal["buyPx"]) * 0.9990
        return {
            "ok": True,
            "mode": "paper_rollback",
            "qty": qty,
            "fillPx": round(unwind_px, 4),
            "gasUsd": float(signal.get("gasUsd") or 0.0),
            "txRef": f"paper-unwind-{signal['ticker']}-{int(datetime.now(timezone.utc).timestamp())}",
        }

    def execute_hl_short(self, signal: dict[str, Any], qty: float, leverage: float) -> dict[str, Any]:
        if self.simulate_hedge_fail:
            return {"ok": False, "error": "SIMULATED_IOC_UNFILLED"}
        return {
            "ok": True,
            "mode": "paper",
            "qty": qty,
            "fillPx": float(signal["hlShortVwap"]),
            "leverage": leverage,
            "feeUsd": float(signal.get("hlFeeUsd") or 0.0),
            "txRef": f"paper-short-{signal['hlCoin']}-{int(datetime.now(timezone.utc).timestamp())}",
        }


def append_event_log(event: dict[str, Any], path: str | Path | None) -> None:
    """Append a structured JSONL audit event (local file alternative to alerts)."""
    if not path:
        return
    p = Path(path)
    record = {"ts": datetime.now(timezone.utc).isoformat(), **event}
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


class DualVenueExecutor:
    """Runs pre-flight risk checks and executes Spot + HL Short atomically with rollback."""

    def __init__(
        self,
        adapter: VenueAdapter | None = None,
        limits: ExecutionLimits | None = None,
        live_mode: bool = False,
        event_log_path: str | Path | None = None,
    ) -> None:
        self.adapter = adapter or PaperVenueAdapter()
        self.limits = limits or ExecutionLimits()
        self.live_mode = live_mode
        self.event_log_path = event_log_path

    def precheck(
        self,
        signal: dict[str, Any],
        open_positions: list[dict[str, Any]],
        today_realized_pnl_usd: float,
    ) -> tuple[bool, str, float, str, bool]:
        lim = self.limits
        if self.live_mode and os.environ.get("LIVE_TRADING_ENABLED") != "1":
            return False, "BLOCKED_LIVE: set LIVE_TRADING_ENABLED=1 and supply a live wallet adapter", 1.0, "standard", False

        # Never enter a route priced from a non-executable source (e.g. DexScreener mid)
        if signal.get("executable") is False or signal.get("quoteSource") == "dexscreener_estimate":
            return False, "NON_EXECUTABLE_QUOTE: route has no executable quote", 1.0, signal.get("volatilityTier", "standard"), False

        if signal.get("skipReason"):
            return False, f"SKIP_SIGNAL: {signal['skipReason']}", 1.0, signal.get("volatilityTier", "standard"), False

        if float(signal.get("netEntryPct") or 0.0) < lim.min_net_entry_pct:
            return (
                False,
                f"NET_ENTRY_TOO_LOW ({signal.get('netEntryPct', 0):+.3f}% < {lim.min_net_entry_pct:+.3f}%)",
                1.0,
                signal.get("volatilityTier", "standard"),
                False,
            )

        if float(signal.get("totalEdgePct") or 0.0) < lim.min_total_edge_pct:
            return (
                False,
                f"TOTAL_EDGE_TOO_LOW ({signal.get('totalEdgePct', 0):+.3f}% < {lim.min_total_edge_pct:+.3f}%)",
                1.0,
                signal.get("volatilityTier", "standard"),
                False,
            )

        if today_realized_pnl_usd <= -abs(lim.daily_loss_limit_usd):
            return False, f"DAILY_LOSS_LIMIT_HIT (${today_realized_pnl_usd:.2f})", 1.0, "standard", False

        if len(open_positions) >= lim.max_open_positions:
            return False, f"MAX_OPEN_POSITIONS ({len(open_positions)}/{lim.max_open_positions})", 1.0, "standard", False

        ticker_open_usd = sum(
            float(p["size_usd"]) for p in open_positions if p["ticker"] == signal["ticker"]
        )
        if ticker_open_usd + float(signal["sizeUsd"]) > lim.max_ticker_notional_usd:
            return (
                False,
                f"MAX_TICKER_NOTIONAL (${ticker_open_usd + signal['sizeUsd']:.0f} > ${lim.max_ticker_notional_usd:.0f})",
                1.0,
                "standard",
                False,
            )

        addr = str(signal.get("address") or "").lower()
        if lim.one_position_per_route and addr and any(
            p["ticker"] == signal["ticker"] and str(p.get("address") or "").lower() == addr for p in open_positions
        ):
            return False, f"ROUTE_ALREADY_OPEN ({signal.get('symbol')})", 1.0, signal.get("volatilityTier", "standard"), False

        if lim.one_position_per_coin and signal.get("hlCoin") and any(
            p.get("hl_coin") == signal["hlCoin"] for p in open_positions
        ):
            return False, f"COIN_ALREADY_OPEN ({signal['hlCoin']})", 1.0, signal.get("volatilityTier", "standard"), False

        pool_liq = float(signal.get("poolLiqUsd") or 0.0)
        if lim.max_pool_share_pct is not None and pool_liq > 0:
            on_token = sum(float(p["size_usd"]) for p in open_positions if str(p.get("address") or "").lower() == addr)
            cap_usd = pool_liq * lim.max_pool_share_pct / 100.0
            if on_token + float(signal["sizeUsd"]) > cap_usd:
                return (False, f"POOL_DEPTH (${on_token + float(signal['sizeUsd']):.0f} > {lim.max_pool_share_pct:g}% "
                        f"of ${pool_liq:,.0f} pool liquidity)", 1.0, signal.get("volatilityTier", "standard"), False)

        eff_lev, tier, clamped = clamp_leverage(signal["ticker"], lim.requested_leverage)
        if lim.leverage_caps:
            tier = get_volatility_tier(signal["ticker"])[0]
            cap = float(lim.leverage_caps.get(tier, eff_lev))
            req = max(1.0, float(lim.requested_leverage))
            eff_lev, clamped = (cap, True) if req > cap else (req, False)
        regime_cap = signal.get("regimeLeverageCap")
        if regime_cap is not None and eff_lev > float(regime_cap):
            eff_lev, clamped = max(1.0, float(regime_cap)), True

        min_liq = signal.get("minLiqDistPct")
        if min_liq is not None:
            from risk_rules import liq_distance_pct_at
            from hl_info import CONSERVATIVE_MAINT_MARGIN_RATE
            mmr = float(signal.get("maintMarginRate") or CONSERVATIVE_MAINT_MARGIN_RATE)
            dist = liq_distance_pct_at(eff_lev, mmr)
            if dist <= float(min_liq):
                return (False, f"LIQ_DIST_BELOW_DISCOVERY_BOUND ({dist:.1f}% <= {float(min_liq):.1f}% at {eff_lev:g}x)",
                        eff_lev, tier, clamped)
        return True, "OK", eff_lev, tier, clamped

    def execute_pair(
        self,
        signal: dict[str, Any],
        open_positions: list[dict[str, Any]],
        today_realized_pnl_usd: float = 0.0,
    ) -> ExecutionResult:
        history = ["PRECHECK"]
        ok, reason, eff_lev, tier, clamped = self.precheck(
            signal, open_positions, today_realized_pnl_usd
        )
        if not ok:
            state = "BLOCKED_LIVE" if reason.startswith("BLOCKED_LIVE") else "REJECTED"
            append_event_log({"event": state, "ticker": signal.get("ticker"), "reason": reason}, self.event_log_path)
            return ExecutionResult(
                ok=False, state=state, reason=reason,
                leverage_used=eff_lev, leverage_clamped=clamped,
                volatility_tier=tier, history=history,
            )

        # Leg 1: slower/thinner DEX spot buy
        history.append("SPOT_LEG")
        spot = self.adapter.execute_spot_buy(signal, self.limits.max_slippage_bps)
        if not spot.get("ok"):
            append_event_log({"event": "SPOT_FAIL", "ticker": signal["ticker"], "spot": spot}, self.event_log_path)
            return ExecutionResult(
                ok=False, state="REJECTED", reason=f"SPOT_LEG_FAILED: {spot.get('error', 'unknown')}",
                leverage_used=eff_lev, leverage_clamped=clamped,
                volatility_tier=tier, spot_fill=spot, history=history,
            )

        history.append("CONFIRM")
        filled_qty = float(spot["qty"])

        # Leg 2: fast Hyperliquid IOC short hedge
        history.append("HL_SHORT_LEG")
        hl = self.adapter.execute_hl_short(signal, filled_qty, eff_lev)
        if not hl.get("ok"):
            # Emergency rollback: immediately unwind spot leg so we are never left naked
            history.append("ROLLBACK")
            rb = self.adapter.execute_spot_sell(signal, filled_qty, self.limits.max_slippage_bps * 2)
            append_event_log(
                {
                    "event": "ROLLBACK",
                    "ticker": signal["ticker"],
                    "hlError": hl.get("error"),
                    "rollback": rb,
                },
                self.event_log_path,
            )
            return ExecutionResult(
                ok=False,
                state="ROLLED_BACK",
                reason=f"HL_HEDGE_FAILED ({hl.get('error')}) -> spot unwound",
                leverage_used=eff_lev,
                leverage_clamped=clamped,
                volatility_tier=tier,
                spot_fill=spot,
                hl_fill=hl,
                rollback_fill=rb,
                history=history,
            )

        history.append("ACTIVE")
        append_event_log(
            {
                "event": "OPEN",
                "ticker": signal["ticker"],
                "symbol": signal["symbol"],
                "hlCoin": signal["hlCoin"],
                "sizeUsd": signal["sizeUsd"],
                "leverage": eff_lev,
                "clamped": clamped,
                "netEntryPct": signal["netEntryPct"],
                "totalEdgePct": signal.get("totalEdgePct"),
            },
            self.event_log_path,
        )
        return ExecutionResult(
            ok=True,
            state="ACTIVE",
            reason="PAIRED_HEDGE_OPEN",
            leverage_used=eff_lev,
            leverage_clamped=clamped,
            volatility_tier=tier,
            spot_fill=spot,
            hl_fill=hl,
            history=history,
        )
