#!/usr/bin/env python3
"""
SQLite Paper-Trading Ledger & Automated Lifecycle Manager (Stages 1–4).

Zero external dependencies (stdlib sqlite3). Tracks:
  - Verified live signals (for backtesting hit rate & average edge)
  - Open & closed Spot + Hyperliquid Short virtual positions (1x–5x leverage)
  - Hourly Hyperliquid funding accrual
  - Stage 4 Margin Guard actions (WARN / TOP_UP from idle reserve / AUTO_TRIM / LIQUIDATE)
  - Structured local audit events (no Telegram required)
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from executor import DualVenueExecutor, ExecutionLimits, PaperVenueAdapter
from margin_guard import evaluate_short_margin
from signals import evaluate_exit_signal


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
        self._init_meta("reserve_usd", str(float(initial_reserve_usd)))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _init_meta(self, key: str, default: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            (key, default),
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
        margin_usd = round(size_usd / res.leverage_used, 2)
        mh = evaluate_short_margin(
            entry_hl_px=float(res.hl_fill["fillPx"]),
            cur_hl_px=float(res.hl_fill["fillPx"]),
            notional_usd=size_usd,
            margin_usd=margin_usd,
        )

        cur = self.conn.execute(
            """
            INSERT INTO positions (
                ticker, symbol, chain, issuer, address, decimals, hl_coin,
                size_usd, qty, leverage, volatility_tier, margin_usd, buffer_usd,
                entry_spot_px, entry_hl_px, entry_spread_pct, entry_gas_usd, entry_hl_fee_usd,
                liq_price_est, funding_accrued_usd, last_spot_px, last_hl_px,
                last_funding_apr, unrealized_pnl_usd, margin_status, dist_to_liq_pct,
                opened_at, last_updated_at, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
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
                float(res.spot_fill["qty"]),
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
                float(signal["netEntryUsd"]),
                mh.status,
                mh.dist_to_liq_pct,
                ts,
                ts,
            ),
        )
        pos_id = cur.lastrowid
        clamp_note = " (clamped by volatility tier)" if res.leverage_clamped else ""
        self._log_event(
            "OPEN",
            f"Opened ${size_usd:.0f} {signal['symbol']} + {res.leverage_used:.1f}x short {signal['hlCoin']}{clamp_note} "
            f"| entry net {signal['netEntryPct']:+.3f}% | liq est ${mh.liq_price_est:.2f} ({mh.dist_to_liq_pct:.1f}% away)",
            position_id=pos_id,
            ticker=signal["ticker"],
        )
        self.conn.commit()
        return {"opened": True, "positionId": pos_id, "leverage": res.leverage_used, "liqPriceEst": mh.liq_price_est}

    def update_open_positions(
        self,
        spot_prices: dict[str, float],
        hl_data: dict[str, dict[str, Any]],
        now: datetime | None = None,
        exit_dex_fee_pct: float = 0.05,
        hl_exit_fee_pct: float = 0.09,
    ) -> list[dict[str, Any]]:
        """
        Mark-to-market every open position, accrue hourly HL funding, run the
        Stage 4 Margin Guard, and close positions hitting exit rules.
        """
        ts_now = now or _utcnow()
        actions: list[dict[str, Any]] = []
        reserve = self.get_reserve_usd()

        for pos in self.list_open_positions():
            pid = pos["id"]
            ticker = pos["ticker"]
            hl_key = pos["hl_coin"]
            hl_info = hl_data.get(hl_key) or hl_data.get(ticker)
            cur_hl_px = float(hl_info["markPx"]) if hl_info else float(pos["last_hl_px"])
            funding_apr = float(hl_info["fundingAprPct"]) if hl_info else float(pos["last_funding_apr"])
            funding_hr = float(hl_info["fundingHr"]) if hl_info else (funding_apr / 100.0 / (24.0 * 365.0))
            cur_spot_px = float(spot_prices.get(pos["address"].lower()) or pos["last_spot_px"])
            # Exit decisions use the trailing 24h median when available (noise-robust)
            exit_funding_apr = funding_apr
            if hl_info and hl_info.get("fundingApr24hMedianPct") is not None:
                exit_funding_apr = float(hl_info["fundingApr24hMedianPct"])
            # Per-market HL taker fee (growth-mode aware) when the scan supplied it
            pos_hl_exit_fee_pct = hl_exit_fee_pct
            if hl_info and hl_info.get("hlTakerBps") is not None:
                pos_hl_exit_fee_pct = float(hl_info["hlTakerBps"]) / 100.0

            last_dt = _parse_iso(pos["last_updated_at"])
            opened_dt = _parse_iso(pos["opened_at"])
            elapsed_hr = max(0.0, (ts_now - last_dt).total_seconds() / 3600.0)
            hours_held = max(0.0, (ts_now - opened_dt).total_seconds() / 3600.0)

            # Funding paid to shorts when funding_hr > 0
            cur_notional = cur_hl_px * float(pos["qty"])
            funding_delta = cur_notional * funding_hr * elapsed_hr
            new_funding = float(pos["funding_accrued_usd"]) + funding_delta

            # Stage 4 Margin Guard
            buffer_usd = float(pos["buffer_usd"])
            size_usd = float(pos["size_usd"])
            qty = float(pos["qty"])
            margin_usd = float(pos["margin_usd"])

            mh = evaluate_short_margin(
                entry_hl_px=float(pos["entry_hl_px"]),
                cur_hl_px=cur_hl_px,
                notional_usd=size_usd,
                margin_usd=margin_usd,
                buffer_usd=buffer_usd,
                funding_accrued_usd=new_funding,
                reserve_available_usd=reserve,
            )

            if mh.action == "LIQUIDATE":
                spot_pnl = (cur_spot_px - float(pos["entry_spot_px"])) * qty
                perp_pnl = -(margin_usd + buffer_usd + new_funding)
                realized = spot_pnl + perp_pnl - float(pos["entry_gas_usd"]) - float(pos["entry_hl_fee_usd"])
                self.conn.execute(
                    """
                    UPDATE positions SET
                      last_spot_px=?, last_hl_px=?, last_funding_apr=?, funding_accrued_usd=?,
                      liq_price_est=?, margin_status='LIQUIDATED', dist_to_liq_pct=?,
                      last_updated_at=?, closed_at=?, exit_spot_px=?, exit_hl_px=?,
                      realized_pnl_usd=?, exit_reason='SHORT_LIQUIDATED', status='LIQUIDATED'
                    WHERE id=?
                    """,
                    (
                        cur_spot_px, cur_hl_px, funding_apr, round(new_funding, 4),
                        mh.liq_price_est, mh.dist_to_liq_pct,
                        ts_now.isoformat(), ts_now.isoformat(), cur_spot_px, mh.liq_price_est,
                        round(realized, 2), pid,
                    ),
                )
                self._log_event("LIQUIDATION", f"Short liquidated at est ${mh.liq_price_est:.2f}; net PnL ${realized:+.2f}", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "LIQUIDATED", "pnlUsd": round(realized, 2)})
                continue

            if mh.action == "TOP_UP" and mh.top_up_usd > 0:
                buffer_usd += mh.top_up_usd
                reserve -= mh.top_up_usd
                self.set_reserve_usd(reserve)
                self._log_event("AUTO_REBALANCE", f"Topped up ${mh.top_up_usd:.2f} from reserve (new reserve ${reserve:.2f})", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "TOP_UP", "usd": mh.top_up_usd})
                mh = evaluate_short_margin(
                    entry_hl_px=float(pos["entry_hl_px"]), cur_hl_px=cur_hl_px,
                    notional_usd=size_usd, margin_usd=margin_usd, buffer_usd=buffer_usd,
                    funding_accrued_usd=new_funding, reserve_available_usd=reserve,
                )
            elif mh.action == "AUTO_TRIM":
                trim_f = mh.trim_fraction
                qty *= (1.0 - trim_f)
                size_usd *= (1.0 - trim_f)
                margin_usd *= (1.0 - trim_f)
                buffer_usd *= (1.0 - trim_f)
                self._log_event("AUTO_TRIM", f"Insufficient reserve; auto-trimmed {trim_f*100:.0f}% of both legs to de-risk", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "AUTO_TRIM", "fraction": trim_f})
                mh = evaluate_short_margin(
                    entry_hl_px=float(pos["entry_hl_px"]), cur_hl_px=cur_hl_px,
                    notional_usd=size_usd, margin_usd=margin_usd, buffer_usd=buffer_usd,
                    funding_accrued_usd=new_funding, reserve_available_usd=reserve,
                )
            elif mh.action == "WARN":
                self._log_event("MARGIN_WARN", f"Short liq distance {mh.dist_to_liq_pct:.1f}% (est liq ${mh.liq_price_est:.2f})", pid, ticker)

            # Mark-to-market combined Spot + Short PnL
            spot_pnl = (cur_spot_px - float(pos["entry_spot_px"])) * qty
            perp_pnl = (float(pos["entry_hl_px"]) - cur_hl_px) * qty
            entry_costs = float(pos["entry_gas_usd"]) + float(pos["entry_hl_fee_usd"])
            est_exit_costs = (size_usd * (exit_dex_fee_pct + pos_hl_exit_fee_pct) / 100.0) + float(pos["entry_gas_usd"])
            net_pnl = spot_pnl + perp_pnl + new_funding - entry_costs - est_exit_costs
            net_pnl_pct = (net_pnl / size_usd * 100.0) if size_usd > 0 else 0.0

            should_exit, exit_reason = evaluate_exit_signal(
                entry_spot_px=float(pos["entry_spot_px"]),
                entry_hl_px=float(pos["entry_hl_px"]),
                cur_spot_px=cur_spot_px,
                cur_hl_px=cur_hl_px,
                funding_apr_pct=exit_funding_apr,
                hours_held=hours_held,
                est_roundtrip_pnl_pct=net_pnl_pct,
            )

            if should_exit:
                self.conn.execute(
                    """
                    UPDATE positions SET
                      size_usd=?, qty=?, margin_usd=?, buffer_usd=?,
                      last_spot_px=?, last_hl_px=?, last_funding_apr=?, funding_accrued_usd=?,
                      liq_price_est=?, margin_status=?, dist_to_liq_pct=?,
                      unrealized_pnl_usd=0.0, last_updated_at=?, closed_at=?,
                      exit_spot_px=?, exit_hl_px=?, realized_pnl_usd=?,
                      exit_reason=?, status='CLOSED'
                    WHERE id=?
                    """,
                    (
                        round(size_usd, 2), round(qty, 8), round(margin_usd, 2), round(buffer_usd, 2),
                        cur_spot_px, cur_hl_px, funding_apr, round(new_funding, 4),
                        mh.liq_price_est, mh.status, mh.dist_to_liq_pct,
                        ts_now.isoformat(), ts_now.isoformat(),
                        cur_spot_px, cur_hl_px, round(net_pnl, 2),
                        exit_reason, pid,
                    ),
                )
                self._log_event("CLOSE", f"{exit_reason} | realized PnL ${net_pnl:+.2f} ({net_pnl_pct:+.2f}%)", pid, ticker)
                actions.append({"positionId": pid, "ticker": ticker, "action": "CLOSED", "reason": exit_reason, "pnlUsd": round(net_pnl, 2)})
            else:
                self.conn.execute(
                    """
                    UPDATE positions SET
                      size_usd=?, qty=?, margin_usd=?, buffer_usd=?,
                      last_spot_px=?, last_hl_px=?, last_funding_apr=?, funding_accrued_usd=?,
                      liq_price_est=?, margin_status=?, dist_to_liq_pct=?,
                      unrealized_pnl_usd=?, last_updated_at=?
                    WHERE id=?
                    """,
                    (
                        round(size_usd, 2), round(qty, 8), round(margin_usd, 2), round(buffer_usd, 2),
                        cur_spot_px, cur_hl_px, funding_apr, round(new_funding, 4),
                        mh.liq_price_est, mh.status, mh.dist_to_liq_pct,
                        round(net_pnl, 2), ts_now.isoformat(), pid,
                    ),
                )

        self.conn.commit()
        return actions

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
            "recentEvents": recent_events,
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
