#!/usr/bin/env python3
"""
SQLite Paper-Trading Ledger & Automated Lifecycle Manager (Stages 1–4).

Zero external dependencies (stdlib sqlite3). Tracks:
  - Verified live signals (for backtesting hit rate & average edge)
  - Open & closed Spot + Hyperliquid Short virtual positions (1x–5x leverage)
  - Hourly Hyperliquid funding accrual
  - Stage 4 Margin Guard actions (WARN / TOP_UP from idle reserve / AUTO_TRIM / LIQUIDATE)
  - Structured local audit events (no Telegram required)
  - Per-token share multipliers seen on the last run (entry blocked on change)
  - Per-route state across runs (last gross spread, consecutive-signal count)

Schema changes are applied in place by `_migrate()` (ALTER TABLE ADD COLUMN /
CREATE TABLE IF NOT EXISTS only), so a ledger written by an older version keeps
working: old positions get multiplier 1.0, raw_qty = qty and the conservative
5% maintenance margin.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from executor import DualVenueExecutor, ExecutionLimits, PaperVenueAdapter
from hl_info import CONSERVATIVE_MAINT_MARGIN_RATE
from margin_guard import evaluate_short_margin
from carry import CarryConfig, carry_exit_reason, conservative
from signals import evaluate_exit_signal

SCHEMA_VERSION = 2  # migrations are additive and column-driven (v3 carry columns ride on the same pass)

# Columns added after the first released schema: (name, SQL type + default)
POSITION_COLUMNS_V2 = [
    ("raw_qty", "REAL"),
    ("multiplier", "REAL NOT NULL DEFAULT 1.0"),
    ("quote_source", "TEXT"),
    ("max_leverage", "REAL"),
    ("maint_margin_rate", f"REAL NOT NULL DEFAULT {CONSERVATIVE_MAINT_MARGIN_RATE}"),
    ("realized_partial_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("last_trim_at", "TEXT"),
    ("data_status", "TEXT NOT NULL DEFAULT 'OK'"),
    ("stale_since", "TEXT"),
    ("price_source", "TEXT NOT NULL DEFAULT 'mid'"),
    ("delever_reason", "TEXT"),
    # v3: funding-carry mode
    ("strategy", "TEXT NOT NULL DEFAULT 'gap'"),
    ("spot_pnl_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("perp_pnl_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("fees_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("rehedge_count", "INTEGER NOT NULL DEFAULT 0"),
]

SCHEMA_V2_TABLES = """
CREATE TABLE IF NOT EXISTS token_multipliers (
    address TEXT PRIMARY KEY,
    chain TEXT NOT NULL,
    symbol TEXT,
    multiplier REAL NOT NULL,
    source TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_state (
    route_key TEXT PRIMARY KEY,
    last_gross REAL,
    last_net REAL,
    consec INTEGER NOT NULL DEFAULT 0,
    last_seen TEXT NOT NULL
);
"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    ticker TEXT NOT NULL,
    symbol TEXT NOT NULL,
    chain TEXT NOT NULL,
    issuer TEXT NOT NULL,
    hl_coin TEXT NOT NULL,
    size_usd REAL NOT NULL,
    buy_px REAL NOT NULL,
    buy_source TEXT NOT NULL,
    hl_short_vwap REAL NOT NULL,
    gross_spread_pct REAL NOT NULL,
    net_entry_pct REAL NOT NULL,
    funding_apr_pct REAL NOT NULL,
    total_edge_pct REAL NOT NULL,
    regime TEXT NOT NULL,
    flags TEXT NOT NULL,
    action_taken TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    symbol TEXT NOT NULL,
    chain TEXT NOT NULL,
    issuer TEXT NOT NULL,
    address TEXT NOT NULL,
    decimals INTEGER NOT NULL,
    hl_coin TEXT NOT NULL,
    size_usd REAL NOT NULL,
    qty REAL NOT NULL,
    leverage REAL NOT NULL,
    volatility_tier TEXT NOT NULL,
    margin_usd REAL NOT NULL,
    buffer_usd REAL NOT NULL DEFAULT 0.0,
    entry_spot_px REAL NOT NULL,
    entry_hl_px REAL NOT NULL,
    entry_spread_pct REAL NOT NULL,
    entry_gas_usd REAL NOT NULL,
    entry_hl_fee_usd REAL NOT NULL,
    liq_price_est REAL NOT NULL,
    funding_accrued_usd REAL NOT NULL DEFAULT 0.0,
    last_spot_px REAL NOT NULL,
    last_hl_px REAL NOT NULL,
    last_funding_apr REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    margin_status TEXT NOT NULL DEFAULT 'HEALTHY',
    dist_to_liq_pct REAL NOT NULL DEFAULT 100.0,
    opened_at TEXT NOT NULL,
    last_updated_at TEXT NOT NULL,
    closed_at TEXT,
    exit_spot_px REAL,
    exit_hl_px REAL,
    realized_pnl_usd REAL,
    exit_reason TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN'
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    position_id INTEGER,
    ticker TEXT,
    event_type TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class PaperTrader:
    def __init__(
        self,
        db_path: str | Path = "paper_trades.db",
        initial_reserve_usd: float = 5_000.0,
        event_log_path: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.event_log_path = event_log_path
        self.conn.executescript(SCHEMA)
        self._migrate()
        self._init_meta("reserve_usd", str(float(initial_reserve_usd)))
        self._init_meta("initial_reserve_usd", str(float(initial_reserve_usd)))
        self.conn.commit()

    def _migrate(self) -> None:
        """Bring an older ledger up to SCHEMA_VERSION without losing rows."""
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(positions)").fetchall()}
        for name, decl in POSITION_COLUMNS_V2:
            if name not in have:
                self.conn.execute(f"ALTER TABLE positions ADD COLUMN {name} {decl}")
        self.conn.execute("UPDATE positions SET raw_qty = qty / multiplier WHERE raw_qty IS NULL AND multiplier > 0")
        self.conn.executescript(SCHEMA_V2_TABLES)
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )

    # ------------------------------------------------------------------ state
    def get_token_multiplier(self, address: str) -> float | None:
        row = self.conn.execute("SELECT multiplier FROM token_multipliers WHERE address = ?",
                                (address.lower(),)).fetchone()
        return float(row["multiplier"]) if row else None

    def record_token_multipliers(self, infos: dict[str, dict[str, Any]], now: datetime | None = None) -> dict[str, float]:
        """
        Store this run's multipliers and return {address: previous multiplier}
        for every token whose multiplier changed since the last stored run.
        """
        ts = (now or _utcnow()).isoformat()
        changed: dict[str, float] = {}
        for addr, info in infos.items():
            m = info.get("multiplier")
            if not m:
                continue
            prev = self.get_token_multiplier(addr)
            if prev is not None and abs(float(m) - prev) / prev > 1e-9:
                changed[addr.lower()] = prev
            self.conn.execute(
                "INSERT INTO token_multipliers (address, chain, symbol, multiplier, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(address) DO UPDATE SET "
                "multiplier = excluded.multiplier, source = excluded.source, updated_at = excluded.updated_at",
                (addr.lower(), info.get("chain") or "", info.get("symbol"), float(m), info.get("source"), ts),
            )
        self.conn.commit()
        return changed

    def get_route_state(self, route_key: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM route_state WHERE route_key = ?", (route_key,)).fetchone()
        if not row:
            return None
        return {"lastGross": row["last_gross"], "lastNet": row["last_net"], "consec": int(row["consec"]),
                "lastSeen": _parse_iso(row["last_seen"])}

    def set_route_state(self, route_key: str, gross: float | None, net: float | None, consec: int,
                        now: datetime | None = None) -> None:
        self.conn.execute(
            "INSERT INTO route_state (route_key, last_gross, last_net, consec, last_seen) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(route_key) DO UPDATE SET last_gross = excluded.last_gross, last_net = excluded.last_net, "
            "consec = excluded.consec, last_seen = excluded.last_seen",
            (route_key, gross, net, int(consec), (now or _utcnow()).isoformat()),
        )

    def close(self) -> None:
        self.conn.close()

    def _init_meta(self, key: str, default: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            (key, default),
        )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def get_reserve_usd(self) -> float:
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'reserve_usd'").fetchone()
        return float(row["value"]) if row else 0.0

    def set_reserve_usd(self, value: float) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('reserve_usd', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(round(max(0.0, value), 2)),),
        )

    def _log_event(
        self, event_type: str, detail: str, position_id: int | None = None, ticker: str | None = None
    ) -> None:
        self.conn.execute(
            "INSERT INTO events (ts, position_id, ticker, event_type, detail) VALUES (?, ?, ?, ?, ?)",
            (_utcnow().isoformat(), position_id, ticker, event_type, detail),
        )

    def list_open_positions(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_today_realized_pnl(self, now: datetime | None = None) -> float:
        today = (now or _utcnow()).date().isoformat()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(realized_pnl_usd), 0.0) AS pnl FROM positions "
            "WHERE status IN ('CLOSED', 'LIQUIDATED') AND closed_at LIKE ?",
            (f"{today}%",),
        ).fetchone()
        return float(row["pnl"]) if row else 0.0

    def log_signal(self, signal: dict[str, Any], action_taken: str) -> None:
        self.conn.execute(
            """
            INSERT INTO signals (
                ts, ticker, symbol, chain, issuer, hl_coin, size_usd,
                buy_px, buy_source, hl_short_vwap, gross_spread_pct, net_entry_pct,
                funding_apr_pct, total_edge_pct, regime, flags, action_taken
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _utcnow().isoformat(),
                signal["ticker"],
                signal["symbol"],
                signal["chain"],
                signal["issuer"],
                signal["hlCoin"],
                signal["sizeUsd"],
                float(signal.get("buyPx") or 0.0),
                str(signal.get("buySource") or signal.get("quoteSource") or "none"),
                float(signal.get("hlShortVwap") or 0.0),
                float(signal.get("grossSpreadPct") or 0.0),
                float(signal.get("netEntryPct") or 0.0),
                float(signal.get("fundingAprPct") or 0.0),
                float(signal.get("totalEdgePct", signal.get("netEntryPct")) or 0.0),
                signal.get("regime", "unknown"),
                json.dumps(signal.get("flags", [])),
                action_taken,
            ),
        )
        self.conn.commit()

    def try_open_signal(
        self,
        signal: dict[str, Any],
        limits: ExecutionLimits,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = (now or _utcnow()).isoformat()
        open_pos = self.list_open_positions()
        today_pnl = self.get_today_realized_pnl(now)

        executor = DualVenueExecutor(
            adapter=PaperVenueAdapter(),
            limits=limits,
            live_mode=False,
            event_log_path=self.event_log_path,
        )
        res = executor.execute_pair(signal, open_pos, today_pnl)
        self.log_signal(signal, res.state if res.ok else f"SKIP:{res.reason}")
        if not res.ok:
            return {"opened": False, "state": res.state, "reason": res.reason}

        size_usd = float(signal["sizeUsd"])
        strategy = str(signal.get("strategy") or "gap")
        margin_usd = round(size_usd / res.leverage_used, 2)
        mmr = float(signal.get("maintMarginRate") or CONSERVATIVE_MAINT_MARGIN_RATE)
        mult = float(signal.get("multiplier") or 1.0)
        share_qty = float(res.spot_fill["qty"])
        raw_qty = float(signal.get("rawQty") or (share_qty / mult))
        mh = evaluate_short_margin(
            entry_hl_px=float(res.hl_fill["fillPx"]),
            cur_hl_px=float(res.hl_fill["fillPx"]),
            notional_usd=size_usd,
            margin_usd=margin_usd,
            maint_margin_rate=mmr,
        )

        cur = self.conn.execute(
            """
            INSERT INTO positions (
                ticker, symbol, chain, issuer, address, decimals, hl_coin,
                size_usd, qty, leverage, volatility_tier, margin_usd, buffer_usd,
                entry_spot_px, entry_hl_px, entry_spread_pct, entry_gas_usd, entry_hl_fee_usd,
                liq_price_est, funding_accrued_usd, last_spot_px, last_hl_px,
                last_funding_apr, unrealized_pnl_usd, margin_status, dist_to_liq_pct,
                opened_at, last_updated_at, status,
                raw_qty, multiplier, quote_source, max_leverage, maint_margin_rate, price_source,
                strategy, fees_usd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN',
                      ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signal["ticker"],
                signal["symbol"],
                signal["chain"],
                signal["issuer"],
                signal["address"],
                int(signal.get("decimals", 18)),
                signal["hlCoin"],
                size_usd,
                share_qty,
                res.leverage_used,
                res.volatility_tier,
                margin_usd,
                float(res.spot_fill["fillPx"]),
                float(res.hl_fill["fillPx"]),
                float(signal["netEntryPct"]),
                float(signal["gasUsd"]),
                float(signal["hlFeeUsd"]),
                mh.liq_price_est,
                float(res.spot_fill["fillPx"]),
                float(res.hl_fill["fillPx"]),
                float(signal["fundingAprPct"]),
                # carry: both legs start at their fills, so the opening value is minus the entry fees
                (-(float(signal["gasUsd"]) + float(signal["hlFeeUsd"])) if strategy == "carry"
                 else float(signal["netEntryUsd"])),
                mh.status,
                mh.dist_to_liq_pct,
                ts,
                ts,
                raw_qty,
                mult,
                signal.get("quoteSource") or signal.get("buySource"),
                signal.get("maxLeverage"),
                mmr,
                "executable" if signal.get("executable") else "mid",
                strategy,
                round(float(signal["gasUsd"]) + float(signal["hlFeeUsd"]), 6),
            ),
        )
        pos_id = cur.lastrowid
        if strategy == "carry" and self.get_meta("carry_started_at") is None:
            self.set_meta("carry_started_at", ts)
        clamp_note = " (clamped by volatility tier)" if res.leverage_clamped else ""
        carry_note = ""
        if strategy == "carry":
            carry_note = (f" | carry F7 {float(signal.get('carryF7') or 0):+.2f}% APR, score "
                          f"{float(signal.get('carryScoreApr') or 0):+.2f}%")
        self._log_event(
            "OPEN",
            f"Opened ${size_usd:.0f} {signal['symbol']} + {res.leverage_used:.1f}x short {signal['hlCoin']}{clamp_note} "
            f"| entry net {signal['netEntryPct']:+.3f}% | liq est ${mh.liq_price_est:.2f} ({mh.dist_to_liq_pct:.1f}% away)"
            f"{carry_note}",
            position_id=pos_id,
            ticker=signal["ticker"],
        )
        self.conn.commit()
        return {"opened": True, "positionId": pos_id, "leverage": res.leverage_used, "liqPriceEst": mh.liq_price_est,
                "maintMarginRate": mmr, "multiplier": mult}

    # ------------------------------------------------------------------ MTM
    def _close_row(self, pid: int, fields: dict[str, Any]) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE positions SET {cols} WHERE id=?", (*fields.values(), pid))

    def update_open_positions(
        self,
        spot_prices: dict[str, float],
        hl_data: dict[str, dict[str, Any]],
        now: datetime | None = None,
        exit_dex_fee_pct: float = 0.05,
        hl_exit_fee_pct: float = 0.09,
        exec_quotes: dict[int, dict[str, Any] | None] | None = None,
        market_history: Any = None,
        risk_caps: Callable[[dict[str, Any]], tuple[float | None, str | None]] | None = None,
        trim_cooldown_hours: float = 4.0,
        converge_noise_pct: float = 0.10,
        carry_cfg: CarryConfig | None = None,
        force_exits: dict[int, str] | None = None,
        only_ids: set[int] | None = None,
        current_multipliers: dict[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Mark-to-market every open position, accrue HL funding, run the Stage 4
        Margin Guard and the session/earnings leverage caps, and close positions
        hitting exit rules.

        Pricing
          exec_quotes={position_id: quote_position_exit(...) or None} (scanner
          default): the spot leg is valued at the executable SELL quote for the
          raw tokens held and the short at the HL ask VWAP for the cover, so PnL,
          TAKE_PROFIT and CONVERGED are all on prices that could be traded.
          exec_quotes=None (legacy): DexScreener-style mids in `spot_prices`
          plus the HL mark, with flat exit fees.

        Stale data
          If either leg has no fresh price this run, the position is marked
          STALE: no exits, trims or funding accrual, and last_updated_at is not
          moved. Liquidation is still checked when the HL mark is known.
          With `market_history`, every update checks the HL candle HIGH since
          the last update against the liquidation price (catches spikes that
          reverted between runs) and accrues the funding actually paid
          (fundingHistory) instead of rate x hours.

        `risk_caps(position) -> (max_leverage | None, reason)` lowers effective
        leverage (notional / collateral) with reserve top-ups, else trims
        (weekend/holiday) or closes (earnings de-risk).

        Strategy
          Positions opened in carry mode (strategy='carry') have no take-profit,
          CONVERGED or MAX_HOLD exit: they close on carry.carry_exit_reason
          (3-day funding below the exit level, or a sharp 24h flip), on a forced
          exit (`force_exits={id: reason}`, used for rotations) or on the risk
          rules. Gap positions keep signals.evaluate_exit_signal.
          `only_ids` limits the pass to those positions (rotation closes).

        Multiplier change
          `current_multipliers={address: m}`: when a held token's multiplier
          moved, the short is re-hedged to raw_qty x m (the delta is traded at
          the HL mark and charged the taker fee) instead of closing.
        """
        ts_now = now or _utcnow()
        now_ms = int(ts_now.timestamp() * 1000)
        actions: list[dict[str, Any]] = []
        reserve = self.get_reserve_usd()
        exec_mode = exec_quotes is not None

        for pos in self.list_open_positions():
            pid = pos["id"]
            if only_ids is not None and pid not in only_ids:
                continue
            ticker = pos["ticker"]
            hl_key = pos["hl_coin"]
            hl_info = hl_data.get(hl_key) or hl_data.get(ticker)
            mark_px = float(hl_info["markPx"]) if hl_info and float(hl_info.get("markPx") or 0) > 0 else None
            mmr = float(pos.get("maint_margin_rate") or CONSERVATIVE_MAINT_MARGIN_RATE)
            mult = float(pos.get("multiplier") or 1.0)

            eq = exec_quotes.get(pid) if exec_mode else None
            if exec_mode:
                spot_ok = bool(eq and float(eq.get("spotSellUsd") or 0) > 0)
                hl_ok = mark_px is not None and bool(eq and float(eq.get("hlCoverPx") or 0) > 0)
            else:
                spot_ok = float(spot_prices.get(pos["address"].lower()) or 0) > 0
                hl_ok = mark_px is not None
            fresh = spot_ok and hl_ok

            funding_apr = float(hl_info["fundingAprPct"]) if hl_info and hl_info.get("fundingAprPct") is not None \
                else float(pos["last_funding_apr"])
            # Exit decisions use the conservative (lower) of the 24h median and 24h trimmed mean
            exit_funding_apr = funding_apr
            if hl_info and hl_info.get("fundingApr24hMedianPct") is not None:
                exit_funding_apr = float(hl_info["fundingApr24hMedianPct"])
                if hl_info.get("fundingApr24hTrimmedMeanPct") is not None:
                    exit_funding_apr = min(exit_funding_apr, float(hl_info["fundingApr24hTrimmedMeanPct"]))
            pos_hl_exit_fee_pct = hl_exit_fee_pct
            if hl_info and hl_info.get("hlTakerBps") is not None:
                pos_hl_exit_fee_pct = float(hl_info["hlTakerBps"]) / 100.0

            last_dt = _parse_iso(pos["last_updated_at"])
            opened_dt = _parse_iso(pos["opened_at"])
            start_ms = int(last_dt.timestamp() * 1000)
            elapsed_hr = max(0.0, (ts_now - last_dt).total_seconds() / 3600.0)
            hours_held = max(0.0, (ts_now - opened_dt).total_seconds() / 3600.0)

            buffer_usd = float(pos["buffer_usd"])
            size_usd = float(pos["size_usd"])
            qty = float(pos["qty"])
            raw_qty = float(pos.get("raw_qty") or (qty / mult))
            qty_at_quote = qty
            margin_usd = float(pos["margin_usd"])
            entry_gas = float(pos["entry_gas_usd"])
            entry_hl_fee = float(pos["entry_hl_fee_usd"])
            realized_partial = float(pos.get("realized_partial_usd") or 0.0)
            new_funding = float(pos["funding_accrued_usd"])
            funding_source = None
            strategy = str(pos.get("strategy") or "gap")
            rehedge_count = int(pos.get("rehedge_count") or 0)
            entry_hl_px = float(pos["entry_hl_px"])

            # ---- multiplier change: re-hedge the short to raw_qty x new multiplier
            new_mult = (current_multipliers or {}).get(str(pos["address"]).lower())
            if new_mult and mark_px is not None and mult > 0 and abs(float(new_mult) - mult) / mult > 1e-9:
                new_qty = raw_qty * float(new_mult)
                delta = new_qty - qty
                fee_usd = abs(delta) * mark_px * pos_hl_exit_fee_pct / 100.0
                if delta > 0:   # sell more perp at the mark: blend the entry price
                    entry_hl_px = (qty * entry_hl_px + delta * mark_px) / new_qty
                else:           # buy back part of the short: book that slice
                    realized_partial += (entry_hl_px - mark_px) * (-delta)
                realized_partial -= fee_usd
                self._log_event("REHEDGE", f"Multiplier {mult:.8f} -> {float(new_mult):.8f}: short {qty:.6f} -> "
                                f"{new_qty:.6f} shares ({delta:+.6f} at ${mark_px:.4f}, fee ${fee_usd:.4f})", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "REHEDGE", "deltaQty": round(delta, 8),
                                "multiplier": float(new_mult)})
                qty = new_qty
                qty_at_quote = qty   # the exit quote sells the same raw tokens
                mult = float(new_mult)
                rehedge_count += 1
                pos["entry_hl_px"] = entry_hl_px

            # ---- funding (fresh data only)
            if fresh:
                ref_px = float(hl_info.get("oraclePx") or 0) or mark_px
                rates = market_history.funding_rates(hl_key, start_ms, now_ms) if market_history is not None else None
                if rates is not None:
                    new_funding += qty * ref_px * sum(rates)
                    funding_source = "fundingHistory"
                else:
                    hr = None
                    if hl_info.get("fundingApr24hMedianPct") is not None:
                        hr = float(hl_info["fundingApr24hMedianPct"]) / 100.0 / (24.0 * 365.0)
                    elif hl_info.get("fundingHr") is not None:
                        hr = float(hl_info["fundingHr"])
                    else:
                        hr = funding_apr / 100.0 / (24.0 * 365.0)
                    new_funding += qty * mark_px * hr * elapsed_hr
                    funding_source = "rate_x_hours"

            # ---- liquidation: candle high since the last update, then the current mark
            liq_prev = float(pos["liq_price_est"] or 0.0)
            max_hi = market_history.max_high(hl_key, start_ms, now_ms) if (market_history is not None and elapsed_hr > 0) else None
            candle_liq = bool(max_hi is not None and liq_prev > 0 and max_hi >= liq_prev)
            mh = None
            if mark_px is not None:
                mh = evaluate_short_margin(
                    entry_hl_px=float(pos["entry_hl_px"]), cur_hl_px=mark_px, notional_usd=size_usd,
                    margin_usd=margin_usd, buffer_usd=buffer_usd, funding_accrued_usd=new_funding,
                    reserve_available_usd=reserve, maint_margin_rate=mmr,
                )
            if candle_liq or (mh is not None and mh.action == "LIQUIDATE"):
                liq_px = liq_prev if candle_liq else mh.liq_price_est
                if eq and spot_ok:
                    spot_exit_px = float(eq["spotSellPx"])
                    spot_pnl = float(eq["spotSellUsd"]) - size_usd - float(eq.get("spotGasUsd") or 0.0)
                else:
                    spot_exit_px = float(spot_prices.get(pos["address"].lower()) or pos["last_spot_px"])
                    spot_pnl = (spot_exit_px - float(pos["entry_spot_px"])) * qty
                perp_pnl = -(margin_usd + buffer_usd + new_funding)
                realized = spot_pnl + perp_pnl - entry_gas - entry_hl_fee + realized_partial
                self._close_row(pid, {
                    "last_spot_px": spot_exit_px, "last_hl_px": mark_px or float(pos["last_hl_px"]),
                    "last_funding_apr": funding_apr, "funding_accrued_usd": round(new_funding, 4),
                    "margin_status": "LIQUIDATED", "dist_to_liq_pct": 0.0 if candle_liq else mh.dist_to_liq_pct,
                    "last_updated_at": ts_now.isoformat(), "closed_at": ts_now.isoformat(),
                    "exit_spot_px": spot_exit_px, "exit_hl_px": liq_px, "realized_pnl_usd": round(realized, 2),
                    "exit_reason": "SHORT_LIQUIDATED_INTRA_GAP" if candle_liq else "SHORT_LIQUIDATED",
                    "status": "LIQUIDATED", "data_status": "OK" if fresh else "STALE",
                })
                note = f" (candle high ${max_hi:.2f} since last check)" if candle_liq else ""
                self._log_event("LIQUIDATION", f"Short liquidated at est ${liq_px:.2f}{note}; net PnL ${realized:+.2f}", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "LIQUIDATED", "pnlUsd": round(realized, 2)})
                continue

            # ---- stale: freeze exits, trims and funding; keep last_updated_at
            if not fresh:
                missing = ("spot" if not spot_ok else "") + ("+" if not spot_ok and not hl_ok else "") + ("hl" if not hl_ok else "")
                if pos.get("data_status") != "STALE":
                    self._close_row(pid, {"data_status": "STALE", "stale_since": ts_now.isoformat()})
                    self._log_event("STALE", f"No fresh {missing} price; exits and funding frozen until data returns", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "STALE", "missing": missing})
                continue
            if pos.get("data_status") == "STALE":
                self._log_event("RESUME", f"Data back after gap since {pos.get('stale_since')}; funding from {funding_source}", pid, ticker)

            # ---- slice helper (AUTO_TRIM / de-lever trims): books the slice's realized PnL
            def _book_slice(f: float) -> float:
                nonlocal qty, raw_qty, size_usd, entry_gas, entry_hl_fee, realized_partial
                if eq:
                    q_scale = qty / qty_at_quote if qty_at_quote > 0 else 1.0
                    cover = float(eq["hlCoverPx"])
                    spot_slice = f * (float(eq["spotSellUsd"]) * q_scale - size_usd)
                    perp_slice = (float(pos["entry_hl_px"]) - cover) * qty * f
                    exit_costs = qty * f * cover * pos_hl_exit_fee_pct / 100.0 + float(eq.get("spotGasUsd") or 0.0)
                else:
                    cur_spot = float(spot_prices.get(pos["address"].lower()))
                    spot_slice = (cur_spot - float(pos["entry_spot_px"])) * qty * f
                    perp_slice = (float(pos["entry_hl_px"]) - mark_px) * qty * f
                    exit_costs = size_usd * f * (exit_dex_fee_pct + pos_hl_exit_fee_pct) / 100.0 + entry_gas
                slice_pnl = spot_slice + perp_slice - exit_costs - f * (entry_gas + entry_hl_fee)
                qty *= (1.0 - f)
                raw_qty *= (1.0 - f)
                size_usd *= (1.0 - f)
                entry_gas *= (1.0 - f)
                entry_hl_fee *= (1.0 - f)
                realized_partial += slice_pnl
                return slice_pnl

            def _remargin() -> Any:
                return evaluate_short_margin(
                    entry_hl_px=float(pos["entry_hl_px"]), cur_hl_px=mark_px, notional_usd=size_usd,
                    margin_usd=margin_usd, buffer_usd=buffer_usd, funding_accrued_usd=new_funding,
                    reserve_available_usd=reserve, maint_margin_rate=mmr,
                )

            last_trim_at = pos.get("last_trim_at")
            if mh.action == "TOP_UP" and mh.top_up_usd > 0:
                buffer_usd += mh.top_up_usd
                reserve -= mh.top_up_usd
                self.set_reserve_usd(reserve)
                self._log_event("AUTO_REBALANCE", f"Topped up ${mh.top_up_usd:.2f} from reserve (new reserve ${reserve:.2f})", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "TOP_UP", "usd": mh.top_up_usd})
                mh = _remargin()
            elif mh.action == "AUTO_TRIM":
                in_cooldown = bool(last_trim_at and (ts_now - _parse_iso(last_trim_at)).total_seconds()
                                   < trim_cooldown_hours * 3600.0)
                if in_cooldown:
                    self._log_event("AUTO_TRIM_COOLDOWN", f"Still CRITICAL (liq {mh.dist_to_liq_pct:.1f}% away); "
                                    f"last trim {last_trim_at[:16]}, cooldown {trim_cooldown_hours:g}h", pid, ticker)
                else:
                    trim_f = mh.trim_fraction
                    before = mh.liq_price_est
                    slice_pnl = _book_slice(trim_f)
                    last_trim_at = ts_now.isoformat()
                    mh = _remargin()
                    self._log_event("AUTO_TRIM", f"Insufficient reserve; trimmed {trim_f*100:.0f}% of both legs, full collateral "
                                    f"kept on the rest (liq ${before:.2f} -> ${mh.liq_price_est:.2f}); slice PnL ${slice_pnl:+.2f}",
                                    pid, ticker)
                    actions.append({"positionId": pid, "ticker": ticker, "action": "AUTO_TRIM", "fraction": trim_f,
                                    "slicePnlUsd": round(slice_pnl, 2)})
            elif mh.action == "WARN":
                self._log_event("MARGIN_WARN", f"Short liq distance {mh.dist_to_liq_pct:.1f}% (est liq ${mh.liq_price_est:.2f})", pid, ticker)

            # ---- session / earnings leverage caps
            force_close_reason = None
            delever_reason = pos.get("delever_reason")
            cap, cap_reason = risk_caps(pos) if risk_caps else (None, None)
            collateral = margin_usd + buffer_usd
            if cap is not None and collateral > 0 and size_usd / collateral > cap + 1e-9:
                need = size_usd / cap - collateral
                if reserve >= need:
                    buffer_usd += need
                    reserve -= need
                    self.set_reserve_usd(reserve)
                    self._log_event("DELEVER", f"{cap_reason}: added ${need:.2f} collateral from reserve -> "
                                    f"{size_usd / (margin_usd + buffer_usd):.2f}x (cap {cap:g}x)", pid, ticker)
                    actions.append({"positionId": pid, "ticker": ticker, "action": "DELEVER_TOPUP", "usd": round(need, 2),
                                    "reason": cap_reason})
                elif cap_reason == "EARNINGS_DERISK":
                    force_close_reason = f"EARNINGS_DERISK (reserve ${reserve:.2f} < ${need:.2f} needed for {cap:g}x)"
                else:
                    buffer_usd += reserve
                    used = reserve
                    reserve = 0.0
                    self.set_reserve_usd(reserve)
                    f = max(0.0, min(1.0, 1.0 - (margin_usd + buffer_usd) * cap / size_usd))
                    slice_pnl = _book_slice(f) if f > 0 else 0.0
                    self._log_event("DELEVER", f"{cap_reason}: used ${used:.2f} reserve and trimmed {f*100:.1f}% "
                                    f"to reach {cap:g}x; slice PnL ${slice_pnl:+.2f}", pid, ticker)
                    actions.append({"positionId": pid, "ticker": ticker, "action": "DELEVER_TRIM", "fraction": round(f, 4),
                                    "reason": cap_reason})
                delever_reason = cap_reason
                mh = _remargin()

            # ---- mark-to-market on executable (or legacy mid) prices
            if eq:
                q_scale = qty / qty_at_quote if qty_at_quote > 0 else 1.0
                cover = float(eq["hlCoverPx"])
                cur_spot_px = float(eq["spotSellPx"])
                cur_hl_px = cover
                spot_pnl = float(eq["spotSellUsd"]) * q_scale - size_usd
                perp_pnl = (float(pos["entry_hl_px"]) - cover) * qty
                est_exit_costs = qty * cover * pos_hl_exit_fee_pct / 100.0 + float(eq.get("spotGasUsd") or 0.0)
                price_source = "executable"
            else:
                cur_spot_px = float(spot_prices.get(pos["address"].lower()))
                cur_hl_px = mark_px
                spot_pnl = (cur_spot_px - float(pos["entry_spot_px"])) * qty
                perp_pnl = (float(pos["entry_hl_px"]) - cur_hl_px) * qty
                est_exit_costs = (size_usd * (exit_dex_fee_pct + pos_hl_exit_fee_pct) / 100.0) + entry_gas
                price_source = "mid"
            entry_costs = entry_gas + entry_hl_fee
            net_pnl = spot_pnl + perp_pnl + new_funding - entry_costs - est_exit_costs
            net_pnl_pct = (net_pnl / size_usd * 100.0) if size_usd > 0 else 0.0

            if not force_close_reason and force_exits and pid in force_exits:
                force_close_reason = force_exits[pid]
            if force_close_reason:
                should_exit, exit_reason = True, force_close_reason
            elif strategy == "carry":
                ccfg = carry_cfg or CarryConfig()
                f3 = conservative(hl_info.get("fundingApr3dMedianPct"), hl_info.get("fundingApr3dTrimmedMeanPct"))
                f24 = conservative(hl_info.get("fundingApr24hMedianPct"), hl_info.get("fundingApr24hTrimmedMeanPct"))
                reason = carry_exit_reason(f3, f24, hours_held, ccfg)
                should_exit, exit_reason = reason is not None, reason
            else:
                should_exit, exit_reason = evaluate_exit_signal(
                    entry_spot_px=float(pos["entry_spot_px"]),
                    entry_hl_px=float(pos["entry_hl_px"]),
                    cur_spot_px=cur_spot_px,
                    cur_hl_px=cur_hl_px,
                    funding_apr_pct=exit_funding_apr,
                    hours_held=hours_held,
                    est_roundtrip_pnl_pct=net_pnl_pct,
                    converge_noise_pct=converge_noise_pct,
                )

            common = {
                "size_usd": round(size_usd, 2), "qty": round(qty, 8), "raw_qty": round(raw_qty, 10),
                "margin_usd": round(margin_usd, 2), "buffer_usd": round(buffer_usd, 2),
                "entry_gas_usd": round(entry_gas, 6), "entry_hl_fee_usd": round(entry_hl_fee, 6),
                "realized_partial_usd": round(realized_partial, 4), "last_trim_at": last_trim_at,
                "last_spot_px": cur_spot_px, "last_hl_px": mark_px, "last_funding_apr": funding_apr,
                "funding_accrued_usd": round(new_funding, 4), "liq_price_est": mh.liq_price_est,
                "margin_status": mh.status, "dist_to_liq_pct": mh.dist_to_liq_pct,
                "last_updated_at": ts_now.isoformat(), "data_status": "OK", "stale_since": None,
                "price_source": price_source, "delever_reason": delever_reason,
                "spot_pnl_usd": round(spot_pnl, 4), "perp_pnl_usd": round(perp_pnl, 4),
                "fees_usd": round(entry_costs + est_exit_costs, 6),
                "entry_hl_px": entry_hl_px, "multiplier": mult, "rehedge_count": rehedge_count,
            }
            if should_exit:
                realized = net_pnl + realized_partial
                reserve += buffer_usd  # reserve top-ups come back when the position closes
                self.set_reserve_usd(reserve)
                self._close_row(pid, {
                    **common, "unrealized_pnl_usd": 0.0, "closed_at": ts_now.isoformat(),
                    "exit_spot_px": cur_spot_px, "exit_hl_px": cur_hl_px, "realized_pnl_usd": round(realized, 2),
                    "exit_reason": exit_reason, "status": "CLOSED",
                })
                ret = f"; ${buffer_usd:.2f} buffer back to reserve" if buffer_usd > 0 else ""
                self._log_event("CLOSE", f"{exit_reason} | realized PnL ${realized:+.2f} ({net_pnl_pct:+.2f}%, {price_source}){ret}",
                                pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "CLOSED", "reason": exit_reason,
                                "pnlUsd": round(realized, 2)})
            else:
                self._close_row(pid, {**common, "unrealized_pnl_usd": round(net_pnl, 2)})

        self.conn.commit()
        return actions

    def carry_report(self, now: datetime | None = None) -> dict[str, Any]:
        """
        Funding-carry book: per position and in total
          funding earned, fees (HL taker fees + gas; DEX swap fees and price
          impact are inside the executable spot prices), spot PnL, short PnL,
          net (incl. trims and re-hedge slices) and APR.
        Position APR is on that position's capital (spot + margin + buffer).
        Total APR is on total capital = spot budget (meta carry_budget_usd)
        + initial reserve + margin posted on open carry positions, over the days
        since the first carry entry.
        """
        ts_now = now or _utcnow()
        rows = [dict(r) for r in self.conn.execute(
            "SELECT * FROM positions WHERE strategy = 'carry' ORDER BY id ASC").fetchall()]
        per: list[dict[str, Any]] = []
        tot = {"fundingUsd": 0.0, "feesUsd": 0.0, "spotPnlUsd": 0.0, "perpPnlUsd": 0.0, "otherUsd": 0.0, "netUsd": 0.0}
        for r in rows:
            is_open = r["status"] == "OPEN"
            funding = float(r["funding_accrued_usd"] or 0.0)
            fees = float(r.get("fees_usd") or 0.0)
            spot = float(r.get("spot_pnl_usd") or 0.0)
            perp = float(r.get("perp_pnl_usd") or 0.0)
            partial = float(r.get("realized_partial_usd") or 0.0)
            if is_open:
                net = float(r["unrealized_pnl_usd"] or 0.0) + partial
            else:
                net = float(r["realized_pnl_usd"] or 0.0)
            other = net - (funding + spot + perp - fees)   # trims, re-hedges, liquidation adjustments
            end = ts_now if is_open else _parse_iso(r["closed_at"])
            days = max(0.0, (end - _parse_iso(r["opened_at"])).total_seconds() / 86400.0)
            capital = float(r["size_usd"]) + float(r["margin_usd"]) + float(r["buffer_usd"])
            apr = (net / capital / days * 365.0 * 100.0) if capital > 0 and days >= 1.0 / 24.0 else None
            per.append({
                "id": r["id"], "symbol": r["symbol"], "hlCoin": r["hl_coin"], "status": r["status"],
                "sizeUsd": round(float(r["size_usd"]), 2), "leverage": float(r["leverage"]),
                "capitalUsd": round(capital, 2), "days": round(days, 2),
                "fundingUsd": round(funding, 2), "feesUsd": round(fees, 2), "spotPnlUsd": round(spot, 2),
                "perpPnlUsd": round(perp, 2), "otherUsd": round(other, 2), "netUsd": round(net, 2),
                "aprPct": round(apr, 2) if apr is not None else None, "lastFundingAprPct": r["last_funding_apr"],
                "exitReason": r.get("exit_reason"), "openedAt": r["opened_at"], "closedAt": r.get("closed_at"),
            })
            for k, v in (("fundingUsd", funding), ("feesUsd", fees), ("spotPnlUsd", spot), ("perpPnlUsd", perp),
                         ("otherUsd", other), ("netUsd", net)):
                tot[k] += v
        budget = float(self.get_meta("carry_budget_usd", "0") or 0.0)
        init_res = float(self.get_meta("initial_reserve_usd", "0") or 0.0)
        open_margin = sum(float(r["margin_usd"]) for r in rows if r["status"] == "OPEN")
        total_capital = budget + init_res + open_margin
        started = self.get_meta("carry_started_at")
        days = (ts_now - _parse_iso(started)).total_seconds() / 86400.0 if started else 0.0
        apr = (tot["netUsd"] / total_capital / days * 365.0 * 100.0) if total_capital > 0 and days >= 1.0 / 24.0 else None
        open_notional = sum(float(r["size_usd"]) for r in rows if r["status"] == "OPEN")
        return {
            "positions": per,
            "openCount": sum(1 for r in rows if r["status"] == "OPEN"),
            "closedCount": sum(1 for r in rows if r["status"] != "OPEN"),
            "rotations": sum(1 for r in rows if str(r.get("exit_reason") or "").startswith("ROTATE")),
            "totals": {k: round(v, 2) for k, v in tot.items()},
            "spotBudgetUsd": round(budget, 2), "initialReserveUsd": round(init_res, 2),
            "openMarginUsd": round(open_margin, 2), "totalCapitalUsd": round(total_capital, 2),
            "openNotionalUsd": round(open_notional, 2),
            "startedAt": started, "days": round(days, 2),
            "aprOnCapitalPct": round(apr, 2) if apr is not None else None,
        }

    def get_report(self) -> dict[str, Any]:
        open_pos = self.list_open_positions()
        closed_rows = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM positions WHERE status IN ('CLOSED', 'LIQUIDATED') ORDER BY closed_at DESC LIMIT 20"
            ).fetchall()
        ]
        sig_count = self.conn.execute("SELECT COUNT(*) AS c FROM signals").fetchone()["c"]
        stats = self.conn.execute(
            """
            SELECT
              COUNT(*) AS trades,
              SUM(CASE WHEN realized_pnl_usd > 0 THEN 1 ELSE 0 END) AS wins,
              SUM(CASE WHEN status = 'LIQUIDATED' THEN 1 ELSE 0 END) AS liqs,
              COALESCE(SUM(realized_pnl_usd), 0.0) AS total_realized,
              COALESCE(SUM(funding_accrued_usd), 0.0) AS total_funding
            FROM positions WHERE status IN ('CLOSED', 'LIQUIDATED')
            """
        ).fetchone()
        recent_events = [
            dict(r)
            for r in self.conn.execute(
                "SELECT ts, ticker, event_type, detail FROM events ORDER BY id DESC LIMIT 12"
            ).fetchall()
        ]
        trades = int(stats["trades"] or 0)
        wins = int(stats["wins"] or 0)
        return {
            "dbPath": str(self.db_path),
            "reserveUsd": round(self.get_reserve_usd(), 2),
            "signalsLogged": int(sig_count),
            "openPositions": open_pos,
            "recentClosed": closed_rows,
            "closedTrades": trades,
            "winRatePct": round((wins / trades * 100.0), 1) if trades else 0.0,
            "liquidations": int(stats["liqs"] or 0),
            "totalRealizedPnlUsd": round(float(stats["total_realized"] or 0.0), 2),
            "totalUnrealizedPnlUsd": round(sum(float(p["unrealized_pnl_usd"]) for p in open_pos), 2),
            "totalFundingAccruedUsd": round(float(stats["total_funding"] or 0.0), 2),
            "realizedPartialOpenUsd": round(sum(float(p.get("realized_partial_usd") or 0.0) for p in open_pos), 2),
            "stalePositions": sum(1 for p in open_pos if p.get("data_status") == "STALE"),
            "recentEvents": recent_events,
            "carry": self.carry_report(),
        }


def print_paper_report(report: dict[str, Any]) -> None:
    print("\n=== Paper-Trading Portfolio & Margin Guard Report ===")
    print(f"DB         : {report['dbPath']} | Signals logged: {report['signalsLogged']}")
    print(
        f"Reserve    : ${report['reserveUsd']:,.2f} | Realized PnL: ${report['totalRealizedPnlUsd']:+,.2f} "
        f"| Unrealized: ${report['totalUnrealizedPnlUsd']:+,.2f} | Funding: ${report['totalFundingAccruedUsd']:+,.2f}"
    )
    print(
        f"Track Rec  : {report['closedTrades']} closed trades | Win rate: {report['winRatePct']:.1f}% "
        f"| Liquidations: {report['liquidations']}"
    )

    op = report["openPositions"]
    if op:
        print(f"\n--- Open Hedged Positions ({len(op)}) ---")
        print(f"{'ID':<4} {'Pair':<16} {'Size':>8} {'Lev':>5} {'Margin+Buf':>11} {'Liq Est':>9} {'Dist':>7} {'Status':<10} {'uPnL':>9}")
        for p in op:
            pair = f"{p['symbol']}/{p['hl_coin'].split(':')[-1]}"
            col = p["margin_usd"] + p["buffer_usd"]
            print(
                f"#{p['id']:<3} {pair:<16} ${p['size_usd']:>7,.0f} {p['leverage']:>4.1f}x "
                f"${col:>10,.0f} ${p['liq_price_est']:>8,.2f} {p['dist_to_liq_pct']:>6.1f}% "
                f"{p['margin_status']:<10} ${p['unrealized_pnl_usd']:>+8.2f}"
            )
    else:
        print("\n--- Open Hedged Positions: none ---")

    ev = report["recentEvents"]
    if ev:
        print("\n--- Recent Audit Events ---")
        for e in ev[:8]:
            print(f"  [{e['event_type']:<14}] {e['ticker'] or '-':<6} {e['detail']}")
    print()
