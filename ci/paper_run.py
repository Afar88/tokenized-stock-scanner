#!/usr/bin/env python3
"""One unattended paper-trading cycle for GitHub Actions (stdlib only).

Runs `scanner.py --paper` once against the SQLite ledger in --data-dir
(scan -> executable quotes -> mark-to-market / funding / margin guard / exits
-> paper entries), prunes the ledger and event log so they stay small, and
writes markdown reports:

  <data-dir>/reports/latest.md       full summary of the last run
  <data-dir>/reports/YYYY-MM-DD.md   one table row per run (UTC day)

A failed scan (API outage, timeout, crash) never fails the job: the error is
written into the reports and the script exits 0, so the next scheduled run
just tries again. Live trading is never enabled here.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

SKIPPED_SIGNAL_RETENTION_HOURS = 24   # SKIP rows in `signals` older than this are deleted
MAX_REJECTED_EVENT_LINES = 1500       # cap on routine REJECTED lines kept in events.jsonl
SCAN_TIMEOUT_S = 540                  # job timeout is 12 min; leave room to save data


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_usd(x: float | None) -> str:
    return "n/a" if x is None else f"${x:+,.2f}"


def _fmt_pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.3f}%"


def run_scanner(data: Path, snap_path: Path, extra: list[str]) -> tuple[bool, str, float]:
    env = dict(os.environ)
    env.pop("LIVE_TRADING_ENABLED", None)  # paper only, always
    cmd = [
        sys.executable, str(REPO / "scanner.py"), "--paper",
        "--db", str(data / "paper_trades.db"),
        "--event-log", str(data / "events.jsonl"),
        "--out", str(snap_path),
        *extra,
    ]
    print("+", " ".join(cmd), flush=True)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=str(REPO), env=env, capture_output=True, text=True, timeout=SCAN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, f"scanner timed out after {SCAN_TIMEOUT_S}s", time.monotonic() - t0
    dt = time.monotonic() - t0
    sys.stdout.write(proc.stdout[-20000:])
    if proc.stderr:
        sys.stderr.write(proc.stderr[-20000:])
    if proc.returncode != 0:
        tail = [ln for ln in proc.stderr.strip().splitlines() if ln.strip()]
        msg = tail[-1] if tail else f"exit code {proc.returncode}"
        return False, f"scanner exited {proc.returncode}: {msg[:300]}", dt
    if not snap_path.exists():
        return False, "scanner finished but wrote no snapshot", dt
    return True, "", dt


def prune_db(db: Path) -> None:
    if not db.exists():
        return
    cutoff = (_now() - timedelta(hours=SKIPPED_SIGNAL_RETENTION_HOURS)).isoformat()
    con = sqlite3.connect(str(db))
    try:
        # Routine skips are pruned; hedge rollbacks (SKIP:HL_HEDGE_FAILED) are kept for review
        con.execute("DELETE FROM signals WHERE action_taken LIKE 'SKIP%' "
                    "AND action_taken NOT LIKE 'SKIP:HL_HEDGE_FAILED%' AND ts < ?", (cutoff,))
        con.commit()
        con.execute("VACUUM")
    except sqlite3.Error as exc:
        print(f"warning: prune failed: {exc}", file=sys.stderr)
    finally:
        con.close()


def prune_event_log(path: Path) -> None:
    if not path.exists():
        return
    lines = path.read_text(encoding="utf-8").splitlines()
    rejected_idx = [i for i, ln in enumerate(lines) if '"event": "REJECTED"' in ln]
    drop = set(rejected_idx[:-MAX_REJECTED_EVENT_LINES]) if len(rejected_idx) > MAX_REJECTED_EVENT_LINES else set()
    if drop:
        kept = [ln for i, ln in enumerate(lines) if i not in drop]
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")


def ledger_summary(db: Path, run_start: datetime) -> dict:
    from paper_trader import PaperTrader

    pt = PaperTrader(db_path=db)
    try:
        rep = pt.get_report()
        start = run_start.isoformat()
        rep["openedThisRun"] = [dict(r) for r in pt.conn.execute(
            "SELECT id, symbol, hl_coin, size_usd, leverage, entry_spread_pct FROM positions WHERE opened_at >= ?", (start,))]
        rep["closedThisRun"] = [dict(r) for r in pt.conn.execute(
            "SELECT id, symbol, hl_coin, realized_pnl_usd, exit_reason, status FROM positions WHERE closed_at >= ?", (start,))]
        has_maker = pt.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maker_positions'").fetchone() is not None
        if has_maker:
            from maker import MakerBook

            mb = MakerBook(pt.conn)
            cap = float(mb.meta("maker_capital_usd") or 0) or 7500.0
            rep["maker"] = mb.report(_now(), cap)
            rep["maker"]["openedThisRun"] = pt.conn.execute(
                "SELECT COUNT(*) FROM maker_positions WHERE opened_at >= ?", (start,)).fetchone()[0]
            rep["maker"]["closedThisRun"] = pt.conn.execute(
                "SELECT COUNT(*) FROM maker_positions WHERE closed_at >= ?", (start,)).fetchone()[0]
    finally:
        pt.close()
    return rep


def scan_summary(snap: dict) -> dict:
    verified = snap.get("verifiedQuotes") or []
    qs = snap.get("quoteStats") or {}
    execs = [r for r in verified if r.get("executable") and r.get("netEntryPct") is not None]
    execs.sort(key=lambda r: float(r["netEntryPct"]), reverse=True)
    best = execs[0] if execs else None
    return {
        "quoted": qs.get("quoted", len(verified)),
        "eligible": qs.get("eligible"),
        "executable": qs.get("executable", len(execs)),
        "nonExecutable": qs.get("nonExecutable"),
        "hlBookFailures": qs.get("hlBookFailures"),
        "sourcesByChain": qs.get("sourcesByChain") or {},
        "fallbacks": len(qs.get("fallbacks") or []),
        "passedGates": sum(1 for r in verified if not r.get("skipReason")),
        "best": best,
        "top": execs[:5],
        "regime": (best or {}).get("regime"),
        "hlMarkets": len(snap.get("hyperliquid") or {}),
        "pools": sum(len(t.get("pools") or []) for t in (snap.get("tickers") or {}).values()),
        "excludedReasons": qs.get("excludedReasons") or {},
        "riskStats": snap.get("riskStats") or {},
        "entryStats": snap.get("entryStats") or {},
        "session": snap.get("session") or {},
        "multipliers": snap.get("multipliers") or {},
        "multiplierChanges": snap.get("multiplierChanges") or {},
        "positionActions": snap.get("positionActions") or [],
        "carryPlan": snap.get("carryPlan"),
        "carryTop": sorted((r for r in verified if r.get("carryScoreApr") is not None),
                           key=lambda r: float(r["carryScoreApr"]), reverse=True)[:8],
        "makerPlan": snap.get("makerPlan"),
        "strategy": ("maker" if snap.get("makerPlan") is not None
                     else "carry" if snap.get("carryPlan") is not None else "gap"),
    }


DAILY_COLUMNS = ["Time (UTC)", "Status", "Mode", "Routes quoted", "Best executable net", "Best route", "Opened", "Closed",
                 "Open positions", "Funding", "Fees", "Spot PnL", "Short PnL", "Net PnL", "APR on capital",
                 "Unrealized PnL", "Realized PnL", "Note"]
DAILY_ALIGN = [":---", ":---", ":---", "---:", "---:", ":---", "---:", "---:", "---:", "---:", "---:", "---:", "---:",
               "---:", "---:", "---:", "---:", ":---"]


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def ensure_daily_file(daily: Path, day: str) -> None:
    """Create the day's run table, or convert an older one (different columns) in place, keeping every row."""
    header = "| " + " | ".join(DAILY_COLUMNS) + " |"
    sep = "| " + " | ".join(DAILY_ALIGN) + " |"
    title = f"# Paper trading runs, {day} (UTC)\n\n"
    if not daily.exists():
        daily.write_text(title + header + "\n" + sep + "\n", encoding="utf-8")
        return
    lines = daily.read_text(encoding="utf-8").splitlines()
    if header in lines and sum(1 for ln in lines if ln.startswith("| Time")) == 1:
        return
    rows: list[str] = []
    cols: list[str] | None = None
    for i, ln in enumerate(lines):
        st = ln.strip()
        if not st.startswith("|"):
            continue
        c = _cells(st)
        if c and c[0].lower().startswith("time"):
            cols = c
            continue
        if c and set(c[0]) <= set(":- ") and c[0]:
            continue
        if cols:
            m = {cols[j]: (c[j] if j < len(c) else "") for j in range(len(cols))}
            rows.append("| " + " | ".join(m.get(k, "gap" if k == "Mode" else "n/a") for k in DAILY_COLUMNS) + " |")
    rows = list(dict.fromkeys(rows))
    daily.write_text(title + header + "\n" + sep + "\n" + "".join(r + "\n" for r in rows), encoding="utf-8")


def _apr_txt(v: float | None) -> str:
    return "n/a" if v is None else f"{v:+.2f}%"


def route_label(r: dict) -> str:
    return f"{r.get('symbol')} ({r.get('chain')}) vs {r.get('hlCoin')} via {r.get('quoteSource')}"


def write_reports(data: Path, run_start: datetime, ok: bool, err: str, dur: float,
                  scan: dict | None, led: dict | None, min_net: float, event: str) -> str:
    rdir = data / "reports"
    rdir.mkdir(parents=True, exist_ok=True)
    ts = run_start.strftime("%Y-%m-%d %H:%M UTC")
    status = "OK" if ok else "ERROR"
    if ok and scan and not scan["quoted"]:
        status = "NO_DATA"
        err = (f"no routes quoted: {scan['hlMarkets']} HL markets and {scan['pools']} DEX pools came back "
               f"(excluded: {scan['excludedReasons'] or 'none'}); likely a DexScreener/Hyperliquid outage or block")
    best = (scan or {}).get("best")
    n_open = len(led["openPositions"]) if led else None
    opened = len(led["openedThisRun"]) if led else 0
    closed = len(led["closedThisRun"]) if led else 0
    upnl = led["totalUnrealizedPnlUsd"] if led else None
    rpnl = led["totalRealizedPnlUsd"] if led else None
    mode = (scan or {}).get("strategy") or ("carry" if (led or {}).get("carry", {}).get("positions") else "gap")
    car = (led or {}).get("carry") if led else None

    L: list[str] = []
    L.append("# Paper trading: latest run\n")
    L.append(f"- **Run:** {ts} ({event}), status **{status}**, scan took {dur:.0f}s")
    if status != "OK":
        L.append(f"- **Error:** `{err}`. No new entries were taken from this run; the next scheduled run retries.")
    L.append(f"- **Mode:** paper only (dry run), strategy **{mode}**"
             + {"carry": " (hold spot + short perp, collect funding)",
                "maker": " (limit orders on the HL perp around fair value, token hedge once filled)"}.get(mode, " (discount-gap entries)")
             + ". Live trading is disabled.")
    if scan:
        L.append(f"- **Routes quoted:** {scan['quoted']} of {scan['eligible']} eligible; executable {scan['executable']}, "
                 f"non-executable {scan['nonExecutable']}, HL book failures {scan['hlBookFailures']}, fallbacks used {scan['fallbacks']}")
        if best:
            L.append(f"- **Best executable entry net:** {_fmt_pct(best['netEntryPct'])} on {route_label(best)} "
                     f"(total edge {_fmt_pct(best.get('totalEdgePct'))}); "
                     + (f"entry threshold is {min_net:+.2f}%" if mode == "gap" else
                        "carry mode enters on funding (see Carry book), not on this gap" if mode == "carry" else
                        "maker mode takes liquidity only above its take threshold (see Maker book)"))
        L.append(f"- **Market regime:** {scan['regime'] or 'n/a'}")
        ses = scan.get("session") or {}
        if ses:
            bits = [f"trade.xyz session `{ses.get('session')}`"]
            if ses.get("restrictReason"):
                bits.append(f"leverage capped ({ses['restrictReason']})")
            if ses.get("internalReason"):
                bits.append(f"no new entries ({ses['internalReason']})")
            if not ses.get("calendarOk", True):
                bits.append("holiday calendar unavailable (entries blocked)")
            L.append("- **Session:** " + ", ".join(bits))
        rs = scan.get("riskStats") or {}
        if rs:
            rb = ", ".join(f"{k} {v}" for k, v in (rs.get("ruleBlocks") or {}).items()) or "none"
            L.append(f"- **Risk rules (routes blocked, any reason):** {rb}; awaiting 2nd-run confirmation: {rs.get('awaitingConfirmation', 0)}")
        es = scan.get("entryStats") or {}
        if es.get("executorRejects"):
            L.append("- **Executor rejects:** " + ", ".join(f"{k} {v}" for k, v in es["executorRejects"].items()))
        mults = scan.get("multipliers") or {}
        if mults:
            unknown = sorted(v["symbol"] for v in mults.values() if v.get("multiplier") is None)
            fb = sorted(v["symbol"] for v in mults.values() if "MULTIPLIER_FALLBACK" in (v.get("flags") or []))
            L.append(f"- **Share multipliers:** {sum(1 for v in mults.values() if v.get('multiplier'))}/{len(mults)} read"
                     f"{'; unknown (entry blocked): ' + ', '.join(unknown) if unknown else ''}"
                     f"{'; tokens.json fallback: ' + ', '.join(fb) if fb else ''}"
                     f"{'; changed since last run: ' + str(len(scan['multiplierChanges'])) if scan.get('multiplierChanges') else ''}")
    if led:
        L.append(f"- **Entries opened this run:** {opened}; positions closed this run: {closed}")
        L.append(f"- **Open positions:** {n_open}; unrealized PnL {_fmt_usd(upnl)}; realized PnL {_fmt_usd(rpnl)} "
                 f"over {led['closedTrades']} closed trades (win rate {led['winRatePct']:.1f}%, liquidations {led['liquidations']})")
        L.append(f"- **Idle reserve:** ${led['reserveUsd']:,.2f}; funding accrued on closed trades {_fmt_usd(led['totalFundingAccruedUsd'])}")

    mk = (led or {}).get("maker") if led else None
    if mk and (mk.get("roundTrips") or mk.get("openCount") or mk.get("asksPosted") or mode == "maker"):
        t = mk["totals"]
        apr = mk.get("aprOnCapitalPct")
        L.append("\n## Maker book\n")
        L.append(f"- **Total:** short PnL {_fmt_usd(t['perp'])}, token PnL {_fmt_usd(t['token'])}, fees {_fmt_usd(-t['fees'])}, "
                 f"gas {_fmt_usd(-t['gas'])}, funding {_fmt_usd(t['funding'])}, realized **{_fmt_usd(t['net'])}**; open "
                 f"inventory {_fmt_usd(mk['unrealizedUsd'])} (at fair and the latest token quote, before exit costs); "
                 f"**net {_fmt_usd(mk['totalNetUsd'])}**; APR on capital "
                 f"**{(f'{apr:+.2f}%' if apr is not None else 'n/a (under 1h of history)')}**")
        L.append(f"- **Round trips:** {mk['roundTrips']} (avg net "
                 f"{(_fmt_usd(mk['avgNetPerTripUsd']) + ' / ' + _fmt_pct(mk['avgNetPerTripPct'])) if mk['roundTrips'] else 'n/a'}); "
                 f"asks filled {mk['asksFilled']}/{mk['asksPosted']}, closing bids filled {mk['bidsFilled']}/{mk['bidsPosted']}, "
                 f"taker entries {mk['takerEntries']}")
        L.append(f"- **Adverse selection** (fair at hedge vs our ask, + = price kept rising): "
                 f"{_fmt_pct(mk['adverseSelectionPct'])}; **hedge lag** (token price paid vs when the ask was posted): "
                 f"{_fmt_pct(mk['hedgeLagPct'])}")
        L.append(f"- **Capital:** ${mk['capitalUsd']:,.0f} (max notional + short margin); open {mk['openCount']} "
                 f"(${mk['openNotionalUsd']:,.0f} notional), {mk['days']:.2f} days since the first maker run")
        mp = (scan or {}).get("makerPlan") or {}
        if mp:
            L.append(f"- **This run:** quoting {mp.get('quoting', 'n/a')}; offset {mp.get('offsetPct')}%; delta "
                     f"{_fmt_usd(mp.get('deltaUsd'))}; filled {', '.join(mp.get('filled') or []) or 'none'}; hedged "
                     f"{', '.join(mp.get('hedged') or []) or 'none'}; closed {', '.join(mp.get('closed') or []) or 'none'}; "
                     f"taken {', '.join(mp.get('taken') or []) or 'none'}"
                     + (f"; **kill switch: {mp['kill']}**" if mp.get("kill") else ""))
            if mp.get("posted"):
                L.append("- **Quotes resting until the next run:** " + ", ".join(mp["posted"][:12]))
            if mp.get("blocks"):
                L.append("- **Why markets were not quoted:** " + ", ".join(f"{k} {v}" for k, v in sorted(mp["blocks"].items())))
        L.append("- Paper fills: a quote fills only if HL 1m candles traded through it by a tick before the next run; "
                 "the token hedge is priced at the next run's executable quote. A real maker bot re-quotes within seconds.")
        if mk.get("positions"):
            L.append("")
            L.append("| ID | Pair | Kind | Status | Short px | Shares | Token px | Cover px | Funding | Fees+gas | Net | Exit |")
            L.append("| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
            for p in sorted(mk["positions"], key=lambda x: (x["status"] == "CLOSED", -x["id"]))[:25]:
                fg = float(p.get("short_fee_usd") or 0) + float(p.get("cover_fee_usd") or 0) + \
                    float(p.get("hedge_gas_usd") or 0) + float(p.get("sell_gas_usd") or 0)
                hpx = f"{float(p['hedge_px']):,.4f}" if p.get("hedge_px") else "n/a"
                cpx = f"{float(p['cover_px']):,.4f}" if p.get("cover_px") else "n/a"
                net = _fmt_usd(p.get("realized_pnl_usd")) if p["status"] == "CLOSED" else "open"
                L.append(f"| #{p['id']} | {p['symbol']} / {p['hl_coin']} | {p['entry_kind']} | {p['status']} | "
                         f"{float(p['short_px']):,.4f} | {float(p['short_qty']):.4f} | {hpx} | {cpx} | "
                         f"{_fmt_usd(p.get('funding_usd'))} | {_fmt_usd(-fg)} | {net} | {p.get('exit_reason') or ''} |")

    if car and (car.get("positions") or mode == "carry"):
        t = car["totals"]
        apr = car.get("aprOnCapitalPct")
        L.append("\n## Carry book\n")
        L.append(f"- **Total:** funding {_fmt_usd(t['fundingUsd'])}, fees {_fmt_usd(-t['feesUsd'])}, spot PnL "
                 f"{_fmt_usd(t['spotPnlUsd'])}, short PnL {_fmt_usd(t['perpPnlUsd'])}"
                 f"{', trims/re-hedges ' + _fmt_usd(t['otherUsd']) if abs(t['otherUsd']) >= 0.05 else ''}, "
                 f"**net {_fmt_usd(t['netUsd'])}**; APR on total capital "
                 f"**{(f'{apr:+.2f}%' if apr is not None else 'n/a (under 1h of history)')}**")
        L.append(f"- **Total capital:** ${car['totalCapitalUsd']:,.2f} = spot budget ${car['spotBudgetUsd']:,.2f} + initial "
                 f"reserve ${car['initialReserveUsd']:,.2f} + margin on open shorts ${car['openMarginUsd']:,.2f}; open "
                 f"notional ${car['openNotionalUsd']:,.2f}; {car['openCount']} open, {car['closedCount']} closed, "
                 f"{car['rotations']} rotations, {car['days']:.2f} days since the first carry entry")
        L.append("- Fees = HL taker fees + gas (DEX swap fees and price impact are inside the executable spot prices). "
                 "Open positions are valued at executable exit quotes.")
        cp = (scan or {}).get("carryPlan") or {}
        if cp:
            rot = cp.get("rotation")
            L.append(f"- **This run:** {cp.get('candidates', 0)} pairs passed every gate; opened "
                     f"{', '.join(cp.get('opened') or []) or 'none'}"
                     f"{'; rotated #' + str(rot['closeId']) + ' -> ' + rot['to'] if rot else ''}; slot ${cp.get('slotUsd', 0):,.0f} "
                     f"x {cp.get('slots')}")
            if cp.get("skipReasons"):
                L.append("- **Why pairs were skipped:** " + ", ".join(f"{k} {v}" for k, v in cp["skipReasons"].items()))
        if car.get("positions"):
            L.append("")
            L.append("| ID | Pair | Status | Size | Lev | Capital | Days | Funding | Fees | Spot PnL | Short PnL | Net | APR | Exit |")
            L.append("| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
            for p in sorted(car["positions"], key=lambda x: (x["status"] != "OPEN", -x["id"]))[:25]:
                L.append(f"| #{p['id']} | {p['symbol']} / {p['hlCoin']} | {p['status']} | ${p['sizeUsd']:,.0f} | {p['leverage']:.1f}x | "
                         f"${p['capitalUsd']:,.0f} | {p['days']:.2f} | {_fmt_usd(p['fundingUsd'])} | {_fmt_usd(-p['feesUsd'])} | "
                         f"{_fmt_usd(p['spotPnlUsd'])} | {_fmt_usd(p['perpPnlUsd'])} | {_fmt_usd(p['netUsd'])} | "
                         f"{_apr_txt(p['aprPct'])} | {p.get('exitReason') or ''} |")

    if scan and scan.get("carryTop"):
        L.append("\n## Top carry pairs (by expected carry)\n")
        L.append("| Route | F7 APR | F3 APR | F24 APR | Entry net | Round trip | Payback | Score (APR) | Gate |")
        L.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
        f = lambda v, d=2: "n/a" if v is None else f"{float(v):+.{d}f}%"
        for r in scan["carryTop"]:
            gate = r.get("skipReason") or "pass"
            pb = r.get("carryPaybackDays")
            L.append(f"| {route_label(r)} | {f(r.get('carryF7'))} | {f(r.get('carryF3'))} | {f(r.get('carryF24'))} | "
                     f"{_fmt_pct(r.get('netEntryPct'))} | {float(r.get('carryRtPct') or 0):.3f}% | "
                     f"{(f'{pb:.1f}d' if pb is not None else 'n/a')} | {f(r.get('carryScoreApr'))} | {gate} |")

    if scan and scan["top"]:
        L.append("\n## Top executable routes (by entry net)\n")
        L.append("| Route | Multiplier | Buy px / share | HL short VWAP | Entry net | Funding APR (7d, conservative) | Total edge | Gate |")
        L.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
        for r in scan["top"]:
            gate = r.get("skipReason") or "pass"
            if r.get("riskBlocks") and len(r["riskBlocks"]) > 1:
                gate += " (+" + ", ".join(r["riskBlocks"][1:]) + ")"
            L.append(f"| {route_label(r)} | {float(r.get('multiplier') or 1):.5f} | ${float(r.get('buyPx') or 0):,.4f} | "
                     f"${float(r.get('hlShortVwap') or 0):,.4f} | "
                     f"{_fmt_pct(r.get('netEntryPct'))} | {float(r.get('fundingAprPct') or 0):+.2f}% | {_fmt_pct(r.get('totalEdgePct'))} | {gate} |")

    if led and led["openPositions"]:
        L.append("\n## Open paper positions\n")
        L.append("| ID | Pair | Size | Lev | Liq est | Dist to liq | Margin | Funding accrued | uPnL | Opened |")
        L.append("| :--- | :--- | ---: | ---: | ---: | ---: | :--- | ---: | ---: | :--- |")
        for p in led["openPositions"]:
            L.append(f"| #{p['id']} | {p['symbol']} / {p['hl_coin']} | ${p['size_usd']:,.0f} | {p['leverage']:.1f}x | "
                     f"${p['liq_price_est']:,.2f} | {p['dist_to_liq_pct']:.1f}% | {p['margin_status']} | "
                     f"{_fmt_usd(p['funding_accrued_usd'])} | {_fmt_usd(p['unrealized_pnl_usd'])} | {p['opened_at'][:16]} |")

    if led and led["recentEvents"]:
        L.append("\n## Recent ledger events\n")
        for e in led["recentEvents"][:8]:
            L.append(f"- `{e['ts'][:16]}` {e['event_type']} {e['ticker'] or ''}: {e['detail']}")

    L.append("\nPer-run history for the day is in `reports/YYYY-MM-DD.md` (UTC). Not financial advice.")
    (rdir / "latest.md").write_text("\n".join(L) + "\n", encoding="utf-8")

    daily = rdir / f"{run_start.strftime('%Y-%m-%d')}.md"
    ensure_daily_file(daily, run_start.strftime('%Y-%m-%d'))
    note = err.replace("|", "/")[:160] if status != "OK" else event
    ct = (car or {}).get("totals") or {}
    apr = (car or {}).get("aprOnCapitalPct")
    if mode == "maker" and mk:
        mt = mk["totals"]
        car = car or {"totals": {}}
        ct = {"fundingUsd": mt["funding"], "feesUsd": mt["fees"] + mt["gas"], "spotPnlUsd": mt["token"],
              "perpPnlUsd": mt["perp"], "netUsd": mk["totalNetUsd"]}
        apr = mk.get("aprOnCapitalPct")
        opened = int(mk.get("openedThisRun") or 0) + opened
        closed = int(mk.get("closedThisRun") or 0) + closed
        n_open = (n_open or 0) + int(mk.get("openCount") or 0)
    vals = [
        run_start.strftime('%H:%M'), status, mode, str(scan['quoted']) if scan else 'n/a',
        _fmt_pct(best['netEntryPct']) if best else 'n/a', best['symbol'] + ' ' + best['hlCoin'] if best else 'n/a',
        str(opened) if led else 'n/a', str(closed) if led else 'n/a', str(n_open) if led else 'n/a',
        _fmt_usd(ct.get("fundingUsd")) if car else 'n/a', _fmt_usd(-ct["feesUsd"]) if car else 'n/a',
        _fmt_usd(ct.get("spotPnlUsd")) if car else 'n/a', _fmt_usd(ct.get("perpPnlUsd")) if car else 'n/a',
        _fmt_usd(ct.get("netUsd")) if car else 'n/a', (f"{apr:+.2f}%" if apr is not None else 'n/a'),
        _fmt_usd(upnl), _fmt_usd(rpnl), note,
    ]
    row = "| " + " | ".join(vals) + " |"
    with daily.open("a", encoding="utf-8") as fh:
        fh.write(row + "\n")
    return row


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", default="paper-data")
    ap.add_argument("--min-net", type=float, default=0.15)
    ap.add_argument("--row-out", default="", help="Also write the daily report row to this file (used on push conflicts)")
    args, extra = ap.parse_known_args()

    if os.environ.get("LIVE_TRADING_ENABLED"):
        print("LIVE_TRADING_ENABLED is set in the environment; it is removed for this paper run.", file=sys.stderr)

    data = Path(args.data_dir).resolve()
    data.mkdir(parents=True, exist_ok=True)
    snap_path = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "paper_snapshot.json"
    snap_path.unlink(missing_ok=True)
    run_start = _now()
    event = os.environ.get("GITHUB_EVENT_NAME", "manual")

    ok, err, dur = False, "", 0.0
    scan = led = None
    try:
        ok, err, dur = run_scanner(data, snap_path, ["--min-net", str(args.min_net), *extra])
        if ok:
            scan = scan_summary(json.loads(snap_path.read_text(encoding="utf-8")))
    except Exception as exc:  # never fail the workflow on a scan problem
        ok, err = False, f"{type(exc).__name__}: {exc}"[:300]
    try:
        prune_db(data / "paper_trades.db")
        prune_event_log(data / "events.jsonl")
        led = ledger_summary(data / "paper_trades.db", run_start)
    except Exception as exc:
        err = (err + "; " if err else "") + f"ledger read failed: {type(exc).__name__}: {exc}"[:200]
        ok = False
    row = write_reports(data, run_start, ok, err, dur, scan, led, args.min_net, event)
    if args.row_out:
        Path(args.row_out).write_text(row + "\n", encoding="utf-8")
    print(f"\nreport row: {row}")
    snap_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
