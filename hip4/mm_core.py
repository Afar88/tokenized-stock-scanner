"""Pure logic for the HIP-4 paper market-maker (stdlib only, no network).

Everything here is deterministic and unit-tested with fake data:
fair value, quote width, market selection, paper fills, expiry cutoffs,
inventory limits, settlement and the drawdown pause.

Price convention: every price is the YES price of the outcome (0..1).
A "bid" buys YES at p. An "ask" sells YES at p, which (on HIP-4's merged
book) is the same as buying NO at 1 - p when we hold no YES.
"""
from __future__ import annotations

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
    "min_order_usd": 10.0,          # HIP-4 minimum order notional; sizes are whole shares
    "max_resting_orders": 2,
    "max_exposure_usd": 20.0,       # cost basis + new order notional, per market
    "max_markets": 1,               # one market at a time to start
    "crypto_priority": ["SOL", "ETH", "BTC"],
    "crypto_max_hours": 36.0,       # a crypto binaryPrice counts as "daily" if it expires within this
    "include_stocks": True,         # single-price stock/index binaries on xyz perps
    "mid_min": 0.12,
    "mid_max": 0.88,
    "min_hours_to_expiry": 6.0,     # at entry (a market we already hold is kept)
    "min_vol24_usd": 500.0,         # 24h notional, YES coin + NO coin (as the research measured it)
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
    "fill_size_frac": 0.5,          # a print through our price fills at most half its size
    "stale_sec": 120,               # books / mark older than 2 min => cancel all quotes this run
    "settle_delay_sec": 120,        # wait this long after expiry before settling
    "allow_topup": True,            # see README: a partial fill below the $10 min may be topped up to a lot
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
    s = float(s) if s is not None else 0.0
    return max(1.0, 2 * s)   # protocol "Recurring" markets: no scale -> 1x; deployer scale 1.0 -> 2x


def market_spec(o: dict) -> dict | None:
    """Describe a single-price "above K at T" market, or None if it is not one we trade.

    Returns dict(outcome, kind, underlying, strike, expiry, daily, stock, venue) or None plus a reason
    via market_skip_reason()."""
    return _spec(o)[0]


def market_skip_reason(o: dict) -> str | None:
    return _spec(o)[1]


def _spec(o: dict):
    n = o.get("name", "")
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
        if "vwap" in desc or "average" in desc or o.get("venue") == "fox":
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
    return dict(outcome=o["outcome"], kind=n, underlying=und, strike=K, expiry=exp, daily=daily,
                stock=stock, venue=o.get("venue", "protocol"), coin=f"#{o['outcome']}0"), None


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
                 cfg: dict = DEFAULT_CONFIG) -> tuple[float | None, float | None]:
    """bid = fair - w, ask = fair + w; never cross the book, never more than max_improve inside it."""
    t = cfg["tick"]
    bid, ask = _floor_tick(fair - w, t), _ceil_tick(fair + w, t)
    if best_ask is not None:
        bid = min(bid, best_ask - t)          # a bid at/above the best ask would cross
    if best_bid is not None:
        bid = min(bid, best_bid + cfg["max_improve"])
        ask_floor = best_bid + t
        ask = max(ask, ask_floor)             # an ask at/below the best bid would cross
    if best_ask is not None:
        ask = max(ask, best_ask - cfg["max_improve"])
    bid = round(bid, 6) if bid is not None and t <= bid < 1 else None
    ask = round(ask, 6) if ask is not None and 0 < ask <= 1 - t else None
    if bid is not None and ask is not None and bid >= ask:
        return None, None
    return bid, ask


def shares_for(px_side: float, cfg: dict = DEFAULT_CONFIG) -> int:
    """Whole shares for the minimum order at this side's price."""
    return int(math.ceil(cfg["min_order_usd"] / px_side - 1e-9))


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
    if not held and (spec["expiry"] - now) / 3600 < cfg["min_hours_to_expiry"]:
        return f"under {cfg['min_hours_to_expiry']:g}h to expiry"
    if not held and vol24 < cfg["min_vol24_usd"]:
        return f"24h volume ${vol24:,.0f} < ${cfg['min_vol24_usd']:,.0f}"
    if not book or book.get("bid") is None or book.get("ask") is None:
        return "one-sided or empty book"
    mid = (book["bid"] + book["ask"]) / 2
    if not held and not (cfg["mid_min"] <= mid <= cfg["mid_max"]):
        return f"mid {mid*100:.1f}c outside {cfg['mid_min']*100:.0f}-{cfg['mid_max']*100:.0f}c"
    return None


def desired_orders(spec: dict, pos: dict, fair: float, w: float, book: dict, cash: float,
                   cfg: dict = DEFAULT_CONFIG) -> tuple[list[dict], list[str]]:
    """Orders we want resting for this market. Returns (orders, notes).

    Flat: a YES bid and a YES ask (= NO bid), each at the $10 minimum.
    Holding: only the reducing side for the whole position; if that is below the $10 minimum and
    allow_topup, a same-side minimum order to complete a closable lot (within max_exposure_usd)."""
    notes = []
    bid, ask = quote_prices(fair, w, book.get("bid"), book.get("ask"), cfg)
    out = []
    if pos["qty"] == 0:
        need = 0.0
        if bid is not None:
            q = shares_for(bid, cfg)
            out.append(dict(side="bid", px=bid, qty=q, purpose="open"))
            need += q * bid
        if ask is not None:
            q = shares_for(1 - ask, cfg)
            out.append(dict(side="ask", px=ask, qty=q, purpose="open"))
            need += q * (1 - ask)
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
        if red_px is None:
            notes.append("reducing quote would cross the book")
        else:
            sell_px = red_px if pos["side"] == "YES" else 1 - red_px
            if pos["qty"] * sell_px >= cfg["min_order_usd"] - 1e-9:
                out.append(dict(side=red_side, px=red_px, qty=pos["qty"], purpose="reduce"))
            else:
                notes.append(f"reducing order ${pos['qty']*sell_px:.2f} below ${cfg['min_order_usd']:g} minimum")
                add_side = "bid" if pos["side"] == "YES" else "ask"
                add_px = bid if add_side == "bid" else ask
                if cfg.get("allow_topup") and add_px is not None:
                    px_side = add_px if add_side == "bid" else 1 - add_px
                    q = shares_for(px_side, cfg)
                    if exposure(pos) + q * px_side <= cfg["max_exposure_usd"] + 1e-9 and q * px_side <= cash + 1e-9:
                        out.append(dict(side=add_side, px=add_px, qty=q, purpose="topup"))
                    else:
                        notes.append("top-up would break the exposure cap; holding")
    return out[: cfg["max_resting_orders"]], notes
