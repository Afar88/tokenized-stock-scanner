"""Self-grading and gated, bounded auto-tuning for the HIP-4 paper market-maker (stdlib only).

Runs at the end of every paper run, after this run's marks are written:

  1. Markouts. Every fill gets a grade row; at +10 / +30 / +60 min after the print that filled it we look up
     the market's book mid (and model fair) from the closest run snapshot (the `marks` table) within a
     tolerance, falling back to the outcome coin's 1m candle close (a traded price) when no snapshot exists.
     A horizon is marked `missing` when neither is there. A horizon that lands after expiry, and the extra
     `settle` horizon, use the settlement value once the market has settled.
     markout = signed PnL per share vs the fill price from our side, in YES-price units:
       bid (bought YES at p):           ref - p
       ask (sold YES / bought NO at p): p - ref
  2. Calibration. For every market we priced (any row in `marks`) that has expired and settled: our last
     pre-expiry fair, the book mid in that same snapshot, and the outcome (1/0). Brier score and log loss
     are kept for model vs book, plus the fair the model would have given with only realized vol and only
     book-implied vol (that comparison drives the vol-blend tuning).
  3. Auto-tuning, per market type, OFF until its gate is met and bounded:
       width multiplier: needs >= learn_min_fills graded fills (30-min markout); +step when the average
         30-min markout is below -learn_width_bad_margin, -step when above +learn_width_good_margin;
         clamped to [learn_width_min, learn_width_max]; at most one change (of <= learn_width_step) per UTC day.
       realized/book vol blend weight: needs >= learn_min_settlements settled markets with both fairs;
         moves toward whichever single source had the better Brier (by more than learn_vol_brier_margin);
         clamped to [learn_vol_min, learn_vol_max]; at most one change (of <= learn_vol_step) per UTC day.
     `learning_enabled` is the master flag: off, the run uses width x1.0 and the configured vol weight
     (learned values stay stored but are not applied). Every change is written to `tuning_changes`, the
     event log and the reports with its reason.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

import mm_core as mc

YEAR = 365 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS fill_grades(fill_id INTEGER PRIMARY KEY, outcome INT, market_type TEXT, side TEXT, sign INT,
  fill_ms INTEGER, fill_px REAL, qty INT, mid_fill REAL, fair_fill REAL, expiry REAL, created_ts REAL);
CREATE TABLE IF NOT EXISTS markouts(fill_id INT, horizon TEXT, target_ts REAL, status TEXT, ref_px REAL, mid REAL, fair REAL,
  source TEXT, snap_ts REAL, markout REAL, markout_fair REAL, graded_ts REAL, PRIMARY KEY(fill_id, horizon));
CREATE TABLE IF NOT EXISTS market_outcomes(outcome INTEGER PRIMARY KEY, market_type TEXT, expiry REAL, status TEXT,
  yes_settle REAL, settle_px REAL, source TEXT, resolved_ts REAL);
CREATE TABLE IF NOT EXISTS calibration(outcome INTEGER PRIMARY KEY, market_type TEXT, expiry REAL, mark_ts REAL,
  hours_before REAL, fair REAL, book_mid REAL, fair_realized REAL, fair_implied REAL, yes_settle REAL,
  brier_model REAL, brier_book REAL, ll_model REAL, ll_book REAL, recorded_ts REAL, ab_group TEXT);
CREATE TABLE IF NOT EXISTS tuning_changes(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INT, ts REAL, day TEXT,
  market_type TEXT, param TEXT, old REAL, new REAL, n INT, metric REAL, reason TEXT);
"""

TYPE_LABELS = {"crypto_daily": "crypto daily", "crypto_binary": "crypto binary", "stock_index": "stock/index binary",
               "crypto_fox_vwap": "crypto daily (fox VWAP)"}
TYPES = list(TYPE_LABELS)


# ---------------------------------------------------------------- pure helpers
def market_type(spec: dict | None) -> str:
    if not spec:
        return "unknown"
    if spec.get("stock"):
        return "stock_index"
    if spec.get("settle") == "fox_vwap":
        return "crypto_fox_vwap"     # own type: own markouts, calibration and tuning gates
    return "crypto_daily" if spec.get("kind") == "Recurring" else "crypto_binary"


def side_sign(order_side: str) -> int:
    return 1 if order_side == "bid" else -1


def markout(sign: int, fill_px: float, ref: float | None) -> float | None:
    """Signed PnL per share vs the fill price, from our side (YES-price units)."""
    return None if ref is None else sign * (ref - fill_px)


def brier(p: float, y: float) -> float:
    return (p - y) ** 2


def log_loss(p: float, y: float, eps: float = 1e-3) -> float:
    p = min(max(p, eps), 1 - eps)
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def tolerance_s(h_min: int, cfg: dict) -> float:
    tol = (cfg.get("markout_tolerance_min") or {})
    return 60.0 * float(tol.get(str(h_min), tol.get(h_min, max(5, h_min / 2))))


def pick_snapshot(snaps: list[tuple], t: float, tol: float, now: float):
    """snaps: (ts, mid, fair). Returns ('pending', None) until the horizon can be judged, then ('ok', snap)
    with the snapshot closest to t within tol, or ('none', None). Judged once a snapshot at/after t (within
    tol) exists, or once now >= t + tol."""
    near = [s for s in snaps if s[1] is not None and abs(s[0] - t) <= tol + 1e-9]
    after = any(s[0] >= t for s in near)
    if not after and now < t + tol:
        return "pending", None
    if not near:
        return "none", None
    return "ok", min(near, key=lambda s: (abs(s[0] - t), -s[0]))


def pick_candle(candles: list[dict], t: float, tol: float):
    """Closest 1m candle with at least one trade within tol of t -> (close, candle start s) or None."""
    best = None
    for c in candles or []:
        try:
            n = int(c.get("n", 1))
            st = int(c["t"]) / 1000.0
            px = float(c["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if n <= 0:
            continue                      # a no-trade candle just repeats an old price
        mid_t = st + 30
        if abs(mid_t - t) > tol + 1e-9:
            continue
        if best is None or abs(mid_t - t) < abs(best[1] + 30 - t):
            best = (px, st)
    return best


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def width_decision(cur: float, avg30: float | None, n: int, cfg: dict):
    """(new_multiplier, reason). reason None = no change."""
    if avg30 is None or n < cfg["learn_min_fills"]:
        return cur, None
    step = cfg["learn_width_step"]
    lo, hi = cfg["learn_width_min"], cfg["learn_width_max"]
    if avg30 < -cfg["learn_width_bad_margin"]:
        new = clamp(round(cur + step, 6), lo, hi)
        why = (f"avg 30-min markout {avg30*100:+.2f}c/share over {n} fills is below "
               f"-{cfg['learn_width_bad_margin']*100:g}c: widen")
    elif avg30 > cfg["learn_width_good_margin"]:
        new = clamp(round(cur - step, 6), lo, hi)
        why = (f"avg 30-min markout {avg30*100:+.2f}c/share over {n} fills is above "
               f"+{cfg['learn_width_good_margin']*100:g}c: tighten")
    else:
        return cur, None
    if abs(new - cur) < 1e-9:
        return cur, None                  # already at the bound
    return new, why


def vol_decision(cur: float, b_real: float | None, b_imp: float | None, n: int, cfg: dict):
    if b_real is None or b_imp is None or n < cfg["learn_min_settlements"]:
        return cur, None
    step, m = cfg["learn_vol_step"], cfg["learn_vol_brier_margin"]
    lo, hi = cfg["learn_vol_min"], cfg["learn_vol_max"]
    if b_real < b_imp - m:
        new = clamp(round(cur + step, 6), lo, hi)
        why = f"realized-vol fair Brier {b_real:.4f} beats book-implied {b_imp:.4f} over {n} settlements: more realized"
    elif b_imp < b_real - m:
        new = clamp(round(cur - step, 6), lo, hi)
        why = f"book-implied fair Brier {b_imp:.4f} beats realized-vol {b_real:.4f} over {n} settlements: more book-implied"
    else:
        return cur, None
    if abs(new - cur) < 1e-9:
        return cur, None
    return new, why


def default_vol_w(cfg: dict) -> float:
    return clamp(cfg["vol_realized_weight"], cfg["learn_vol_min"], cfg["learn_vol_max"])


def learned(state: dict | None, cfg: dict, mtype: str) -> dict:
    """Parameters this run uses for a market type: width_mult and vol_w, plus active (learning on)."""
    st = state or {}
    if not cfg.get("learning_enabled", True):
        return dict(width_mult=1.0, vol_w=cfg["vol_realized_weight"], active=False)
    wm = (st.get("width_mult") or {}).get(mtype, 1.0)
    vw = (st.get("vol_w") or {}).get(mtype, default_vol_w(cfg))
    return dict(width_mult=clamp(wm, cfg["learn_width_min"], cfg["learn_width_max"]),
                vol_w=clamp(vw, cfg["learn_vol_min"], cfg["learn_vol_max"]), active=True)


# ---------------------------------------------------------------- the grading pass
def ensure_schema(db):
    db.executescript(SCHEMA)
    # v5: calibration rows record the trend-tilt A/B group of the snapshot they were scored from (migrated in place)
    if "ab_group" not in _cols(db, "calibration"):
        db.execute("ALTER TABLE calibration ADD COLUMN ab_group TEXT")


def _cols(db, table):
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _spec(db, oid):
    r = db.execute("SELECT spec FROM markets WHERE outcome=?", (oid,)).fetchone()
    return json.loads(r[0]) if r else None


def grade(L, feed, cfg, now, run_id, ev, outs=None, settle_fn=None):
    """One grading + tuning pass. Mutates the ledger (no commit). Returns a short summary dict."""
    db = L.db
    ensure_schema(db)
    hz = [int(h) for h in cfg.get("markout_horizons_min", [10, 30, 60])]
    out = dict(new_fills=0, graded=0, missing=0, resolved=0, calibrated=0, changes=[])

    # specs for markets we priced but never worked (still listed) so they can be calibrated
    if outs:
        for (oid,) in db.execute("SELECT DISTINCT outcome FROM marks WHERE outcome NOT IN (SELECT outcome FROM markets)").fetchall():
            o = outs.get(oid)
            sp = mc.market_spec(o) if o else None
            if sp:
                L.remember_market(sp, mc.fee_mult(o, cfg), o.get("description", ""), now)

    # ---- 1. grade rows for fills that do not have one (includes every fill already in an older ledger)
    for fid, oid, side, px, qty, tms in db.execute(
            "SELECT id, outcome, side, px, qty, trade_time FROM fills WHERE id NOT IN (SELECT fill_id FROM fill_grades)").fetchall():
        sp = _spec(db, oid)
        t = int(tms) / 1000.0
        m = db.execute("SELECT mid, fair FROM marks WHERE outcome=? AND mid IS NOT NULL AND ABS(ts-?)<=600 "
                       "ORDER BY ABS(ts-?) LIMIT 1", (oid, t, t)).fetchone()
        db.execute("INSERT INTO fill_grades VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (fid, oid, market_type(sp), side, side_sign(side), int(tms), px, qty, m[0] if m else None,
                    m[1] if m else None, sp["expiry"] if sp else None, now))
        for h in hz:
            db.execute("INSERT OR IGNORE INTO markouts(fill_id, horizon, target_ts, status) VALUES (?,?,?,'pending')",
                       (fid, f"{h}m", t + 60 * h))
        db.execute("INSERT OR IGNORE INTO markouts(fill_id, horizon, target_ts, status) VALUES (?,?,?,'pending')",
                   (fid, "settle", sp["expiry"] if sp else None))
        out["new_fills"] += 1

    # ---- 2. resolve settlement values for markets we filled in or priced
    resolved = {r[0]: r for r in db.execute("SELECT outcome, status, yes_settle FROM market_outcomes")}
    lookups = 0
    todo = sorted({r[0] for r in db.execute("SELECT outcome FROM fill_grades UNION SELECT DISTINCT outcome FROM marks")})
    for oid in todo:
        if oid in resolved and resolved[oid][1] in ("ok", "unavailable"):
            continue
        sp = _spec(db, oid)
        if not sp or now < sp["expiry"] + cfg.get("settle_delay_sec", 120):
            continue
        st = db.execute("SELECT yes_settle, settle_px, source FROM settlements WHERE outcome=? ORDER BY id DESC LIMIT 1", (oid,)).fetchone()
        y = px = src = None
        if st:
            y, px, src = st
        elif lookups < cfg.get("settle_lookup_max_per_run", 6):
            lookups += 1
            try:
                y, px, src = (settle_fn or (lambda f, s, n: (None, None, None)))(feed, sp, now)
            except Exception as e:  # pragma: no cover - network hiccup
                y, src = None, f"lookup error {e}"
        if y is not None:
            db.execute("INSERT OR REPLACE INTO market_outcomes VALUES (?,?,?,?,?,?,?,?)",
                       (oid, market_type(sp), sp["expiry"], "ok", y, px, src, now))
            resolved[oid] = (oid, "ok", y)
            out["resolved"] += 1
        elif now > sp["expiry"] + cfg.get("settle_giveup_hours", 48) * 3600:
            db.execute("INSERT OR REPLACE INTO market_outcomes VALUES (?,?,?,?,?,?,?,?)",
                       (oid, market_type(sp), sp["expiry"], "unavailable", None, None, "no settle price found", now))
            resolved[oid] = (oid, "unavailable", None)

    # ---- 3. fill pending markouts
    bad_coins = set()
    rows = db.execute("SELECT m.fill_id, m.horizon, m.target_ts, g.outcome, g.sign, g.fill_px, g.expiry "
                      "FROM markouts m JOIN fill_grades g ON g.fill_id=m.fill_id WHERE m.status='pending'").fetchall()
    for fid, horizon, t, oid, sign, fpx, exp in rows:
        res = resolved.get(oid)
        settle_h = horizon == "settle" or (exp is not None and t is not None and t >= exp)
        if settle_h:
            if res and res[1] == "ok":
                src = "settlement" if horizon == "settle" else "settlement (horizon after expiry)"
                db.execute("UPDATE markouts SET status='ok', ref_px=?, source=?, markout=?, graded_ts=? WHERE fill_id=? AND horizon=?",
                           (res[2], src, markout(sign, fpx, res[2]), now, fid, horizon))
                out["graded"] += 1
            elif (res and res[1] == "unavailable") or exp is None:
                db.execute("UPDATE markouts SET status='missing', source=?, graded_ts=? WHERE fill_id=? AND horizon=?",
                           ("no settlement value" if exp is not None else "market spec unknown", now, fid, horizon))
                out["missing"] += 1
            continue
        if now < t:
            continue
        h = int(horizon[:-1])
        tol = tolerance_s(h, cfg)
        snaps = db.execute("SELECT ts, mid, fair FROM marks WHERE outcome=? AND ts BETWEEN ? AND ?",
                           (oid, t - tol, t + tol)).fetchall()
        state, snap = pick_snapshot(snaps, t, tol, now)
        if state == "pending":
            continue
        if state == "ok":
            mo = markout(sign, fpx, snap[1])
            mf = markout(sign, fpx, snap[2]) if snap[2] is not None else None
            db.execute("UPDATE markouts SET status='ok', ref_px=?, mid=?, fair=?, source='run snapshot', snap_ts=?, markout=?, "
                       "markout_fair=?, graded_ts=? WHERE fill_id=? AND horizon=?",
                       (snap[1], snap[1], snap[2], snap[0], mo, mf, now, fid, horizon))
            out["graded"] += 1
            continue
        coin = f"#{oid}0"
        c = None
        if coin not in bad_coins and feed is not None:
            cs = feed.candles(coin, "1m", int((t - tol - 60) * 1000), int((t + tol) * 1000))
            if not cs:
                bad_coins.add(coin)
            c = pick_candle(cs, t, tol)
        if c:
            db.execute("UPDATE markouts SET status='ok', ref_px=?, source='1m candle close (trade price)', snap_ts=?, markout=?, "
                       "graded_ts=? WHERE fill_id=? AND horizon=?", (c[0], c[1], markout(sign, fpx, c[0]), now, fid, horizon))
            out["graded"] += 1
        else:
            db.execute("UPDATE markouts SET status='missing', source='no run snapshot or traded candle within tolerance', "
                       "graded_ts=? WHERE fill_id=? AND horizon=?", (now, fid, horizon))
            out["missing"] += 1

    # ---- 4. calibration rows for settled markets we priced
    eps = cfg.get("calib_logloss_eps", 1e-3)
    for oid, y in [(k, v[2]) for k, v in resolved.items() if v[1] == "ok"]:
        if db.execute("SELECT 1 FROM calibration WHERE outcome=?", (oid,)).fetchone():
            continue
        sp = _spec(db, oid)
        if not sp:
            continue
        gcol = "ab_group" if "ab_group" in _cols(db, "marks") else "NULL"   # NULL: priced before the A/B test
        m = db.execute(f"SELECT ts, S, sigma_realized, sigma_implied, fair, mid, {gcol} FROM marks WHERE outcome=? AND ts<? "
                       "AND fair IS NOT NULL ORDER BY (mid IS NOT NULL) DESC, ts DESC LIMIT 1", (oid, sp["expiry"])).fetchone()
        if not m:
            continue
        ts, S, sr, si, fair, mid, grp = m
        T = mc.effective_T(sp, ts)
        fr = mc.p_above(S, sp["strike"], sr, T) if (S and sr) else None
        fi = mc.p_above(S, sp["strike"], si, T) if (S and si) else None
        db.execute("INSERT INTO calibration(outcome, market_type, expiry, mark_ts, hours_before, fair, book_mid, fair_realized, "
                   "fair_implied, yes_settle, brier_model, brier_book, ll_model, ll_book, recorded_ts, ab_group) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (oid, market_type(sp), sp["expiry"], ts, (sp["expiry"] - ts) / 3600, fair, mid, fr, fi, y,
                    brier(fair, y), brier(mid, y) if mid is not None else None,
                    log_loss(fair, y, eps), log_loss(mid, y, eps) if mid is not None else None, now, grp))
        out["calibrated"] += 1

    # ---- 5. tuning (gated, bounded, one step per parameter per type per UTC day)
    if cfg.get("learning_enabled", True):
        out["changes"] = tune(L, cfg, now, run_id, ev)
    return out


def type_stats(db, cfg, mtype):
    """Gate inputs for one market type: (n_fills, avg30, n_settle, brier_realized, brier_implied)."""
    win = int(cfg.get("learn_window_fills", 200))
    rows = db.execute("SELECT m.markout, g.qty FROM markouts m JOIN fill_grades g ON g.fill_id=m.fill_id "
                      "WHERE g.market_type=? AND m.horizon='30m' AND m.status='ok' ORDER BY g.fill_ms DESC LIMIT ?",
                      (mtype, win)).fetchall()
    n = len(rows)
    q = sum(r[1] for r in rows)
    avg30 = sum(r[0] * r[1] for r in rows) / q if q else None
    sw = int(cfg.get("learn_window_settlements", 100))
    cal = db.execute("SELECT fair_realized, fair_implied, yes_settle FROM calibration WHERE market_type=? AND fair_realized IS NOT NULL "
                     "AND fair_implied IS NOT NULL ORDER BY expiry DESC LIMIT ?", (mtype, sw)).fetchall()
    ns = len(cal)
    br = sum(brier(r[0], r[2]) for r in cal) / ns if ns else None
    bi = sum(brier(r[1], r[2]) for r in cal) / ns if ns else None
    return n, avg30, ns, br, bi


def tune(L, cfg, now, run_id, ev):
    db = L.db
    st = L.get("learning", {}) or {}
    st.setdefault("width_mult", {}); st.setdefault("vol_w", {}); st.setdefault("last_change", {})
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    changes = []
    for mtype in TYPES:
        n, avg30, ns, br, bi = type_stats(db, cfg, mtype)
        for param, cur, (new, why), metric, cnt in (
                ("width_mult", st["width_mult"].get(mtype, 1.0),
                 width_decision(st["width_mult"].get(mtype, 1.0), avg30, n, cfg), avg30, n),
                ("vol_w", st["vol_w"].get(mtype, default_vol_w(cfg)),
                 vol_decision(st["vol_w"].get(mtype, default_vol_w(cfg)), br, bi, ns, cfg),
                 (br - bi) if (br is not None and bi is not None) else None, ns)):
            if why is None:
                continue
            key = f"{param}:{mtype}"
            if st["last_change"].get(key) == day:
                continue                  # one step per day
            st[param][mtype] = new
            st["last_change"][key] = day
            db.execute("INSERT INTO tuning_changes(run_id, ts, day, market_type, param, old, new, n, metric, reason) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?)", (run_id, now, day, mtype, param, cur, new, cnt, metric, why))
            ev("tuning_change", market_type=mtype, param=param, old=cur, new=new, n=cnt, reason=why)
            changes.append(dict(market_type=mtype, param=param, old=cur, new=new, reason=why))
    L.put("learning", st)
    return changes


# ---------------------------------------------------------------- report section
def _c(x):
    return "n/a" if x is None else f"{x*100:+.2f}c"


def section(db, cfg, state=None, day=None) -> list[str]:
    """Markdown lines for the "Self-grading" section (all-time to date; `day` adds that day's tuning changes)."""
    try:
        ensure_schema(db)
    except Exception:  # pragma: no cover
        return []
    lines = ["", "## Self-grading", ""]
    nf = db.execute("SELECT COUNT(*), COALESCE(SUM(qty),0) FROM fill_grades").fetchone()
    cnt = dict(db.execute("SELECT status, COUNT(*) FROM markouts WHERE horizon!='settle' GROUP BY status").fetchall())
    graded = db.execute("SELECT COUNT(DISTINCT fill_id) FROM markouts WHERE horizon!='settle' AND status='ok'").fetchone()[0]
    lines.append(f"- **Fills graded:** {graded} of {nf[0]} fills ({nf[1]} shares) have at least one timed markout; "
                 f"timed horizons ok {cnt.get('ok', 0)}, pending {cnt.get('pending', 0)}, missing {cnt.get('missing', 0)}. "
                 "Markout = PnL per share vs our fill price, from our side, against the later book mid (share-weighted).")
    rows = db.execute("SELECT g.market_type, g.side, m.horizon, SUM(m.markout*g.qty)/SUM(g.qty), COUNT(*) FROM markouts m "
                      "JOIN fill_grades g ON g.fill_id=m.fill_id WHERE m.status='ok' GROUP BY g.market_type, g.side, m.horizon").fetchall()
    if rows:
        agg = {}
        for mt, side, h, avg, n in rows:
            agg.setdefault((mt, side), {})[h] = (avg, n)
        tot = db.execute("SELECT m.horizon, SUM(m.markout*g.qty)/SUM(g.qty), COUNT(*) FROM markouts m JOIN fill_grades g "
                         "ON g.fill_id=m.fill_id WHERE m.status='ok' GROUP BY m.horizon").fetchall()
        agg[("all", "all")] = {h: (a, n) for h, a, n in tot}
        hs = [f"{int(h)}m" for h in cfg.get("markout_horizons_min", [10, 30, 60])] + ["settle"]
        lines += ["", "| Market type | Side | " + " | ".join(f"+{h}" if h != "settle" else "At settlement" for h in hs) + " |",
                  "| :--- | :--- | " + " | ".join("---:" for _ in hs) + " |"]
        for (mt, side), d in sorted(agg.items(), key=lambda kv: (kv[0][0] == "all", kv[0])):
            cells = [f"{_c(d[h][0])} (n={d[h][1]})" if h in d else "n/a" for h in hs]
            lab = "**all**" if mt == "all" else TYPE_LABELS.get(mt, mt)
            sd = "" if side == "all" else ("bid (bought YES)" if side == "bid" else "ask (sold YES / bought NO)")
            lines.append(f"| {lab} | {sd} | " + " | ".join(cells) + " |")
    cal = db.execute("SELECT market_type, COUNT(*), AVG(brier_model), AVG(brier_book), AVG(ll_model), AVG(ll_book), "
                     "SUM(brier_book IS NOT NULL), AVG(hours_before) FROM calibration GROUP BY market_type").fetchall()
    pend = db.execute("SELECT COUNT(DISTINCT outcome) FROM marks WHERE outcome NOT IN (SELECT outcome FROM calibration)").fetchone()[0]
    if cal:
        tot = db.execute("SELECT COUNT(*), AVG(brier_model), AVG(brier_book), AVG(ll_model), AVG(ll_book), SUM(brier_book IS NOT NULL) "
                         "FROM calibration").fetchone()
        lines += ["", f"- **Calibration:** {tot[0]} settled markets scored (model fair and book mid from our last snapshot "
                      f"before expiry); {pend} priced markets not settled/scored yet. Lower is better.", "",
                  "| Market type | Settled | Model Brier | Book Brier | Model log loss | Book log loss | Avg hours before expiry |",
                  "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        f = lambda x: "n/a" if x is None else f"{x:.4f}"
        for mt, n, bm, bb, lm, lb, nb, hb in cal:
            lines.append(f"| {TYPE_LABELS.get(mt, mt)} | {n} | {f(bm)} | {f(bb)} | {f(lm)} | {f(lb)} | {hb:.1f} |")
        lines.append(f"| **all** | {tot[0]} | {f(tot[1])} | {f(tot[2])} | {f(tot[3])} | {f(tot[4])} | |")
    else:
        lines.append(f"- **Calibration:** no settled market scored yet ({pend} priced markets waiting for expiry/settlement).")
    lines += ab_section(db, cfg)
    # learning status
    st = state or {}
    on = cfg.get("learning_enabled", True)
    lines += ["", f"- **Auto-tuning:** {'on, gated' if on else 'OFF (learning_enabled = false): defaults in use'}. "
                  f"Width needs {cfg['learn_min_fills']} graded fills per type (range {cfg['learn_width_min']:g}-{cfg['learn_width_max']:g}, "
                  f"<= {cfg['learn_width_step']:g}/day); vol blend needs {cfg['learn_min_settlements']} settlements per type "
                  f"(range {cfg['learn_vol_min']:g}-{cfg['learn_vol_max']:g}, <= {cfg['learn_vol_step']:g}/day).", "",
              "| Market type | Width x | Realized-vol weight | Graded fills (gate) | Avg +30m markout | Settlements (gate) |",
              "| :--- | ---: | ---: | ---: | ---: | ---: |"]
    for mt in TYPES:
        n, avg30, ns, _, _ = type_stats(db, cfg, mt)
        lp = learned(st, cfg, mt)
        lines.append(f"| {TYPE_LABELS[mt]} | {lp['width_mult']:.2f} | {lp['vol_w']:.2f} | {n}/{cfg['learn_min_fills']} | "
                     f"{_c(avg30)} | {ns}/{cfg['learn_min_settlements']} |")
    q = "SELECT ts, market_type, param, old, new, reason FROM tuning_changes"
    args = ()
    if day:
        q += " WHERE day=?"; args = (day,)
    ch = db.execute(q + " ORDER BY id DESC LIMIT 10", args).fetchall()
    if ch:
        lines += ["", "Tuning changes" + (f" on {day}" if day else " (latest 10)") + ":"]
        for ts, mt, p, o, n, why in ch:
            lines.append(f"- {datetime.fromtimestamp(ts, timezone.utc):%m-%d %H:%M} UTC {TYPE_LABELS.get(mt, mt)} {p} "
                         f"{o:g} -> {n:g}: {why}")
    else:
        lines += ["", "Tuning changes: none" + (f" on {day}." if day else " yet.")]
    return lines


def ab_section(db, cfg) -> list[str]:
    """Trend-tilt A/B comparison: group A (control) vs group B (fair tilted by the perp's recent move).
    Fills and +30m markouts come from fills.ab_group, Brier from calibration.ab_group. Rows recorded before the
    test (no group) are left out. Tuning ignores the group; this table is for reading only."""
    if "ab_group" not in _cols(db, "fills"):
        return []
    on = cfg.get("trend_tilt_enabled", True)
    lines = ["", f"- **Trend-tilt A/B test:** {'on' if on else 'OFF (trend_tilt_enabled = false)'}. Group B moves S by "
                 f"{cfg.get('trend_beta', 0.5):g} x the perp's last {cfg.get('trend_window_min', 30):g}-min return "
                 f"(fair change capped at {cfg.get('trend_tilt_cap', 0.03)*100:g}c); group A gets no tilt. Groups are fixed "
                 "per market by a hash of the outcome id; fills and markets from before the test are not counted.", "",
             "| Group | Fills (shares) | Avg +30m markout | Settled markets | Model Brier | Book Brier |",
             "| :--- | ---: | ---: | ---: | ---: | ---: |"]
    f = lambda x: "n/a" if x is None else f"{x:.4f}"
    for g, lab in (("A", "A control"), ("B", "B trend tilt")):
        nf, sh = db.execute("SELECT COUNT(*), COALESCE(SUM(qty),0) FROM fills WHERE ab_group=?", (g,)).fetchone()
        mo, nm = db.execute("SELECT SUM(m.markout*g.qty)/SUM(g.qty), COUNT(*) FROM markouts m JOIN fill_grades g ON g.fill_id=m.fill_id "
                            "JOIN fills x ON x.id=m.fill_id WHERE x.ab_group=? AND m.horizon='30m' AND m.status='ok'", (g,)).fetchone()
        nc, bm, bb = db.execute("SELECT COUNT(*), AVG(brier_model), AVG(brier_book) FROM calibration WHERE ab_group=?", (g,)).fetchone()
        lines.append(f"| {lab} | {nf} ({sh}) | {_c(mo)} (n={nm}) | {nc} | {f(bm)} | {f(bb)} |")
    return lines
