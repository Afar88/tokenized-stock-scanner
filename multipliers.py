#!/usr/bin/env python3
"""
Per-token share multipliers (shares per raw token), read keyless and on-chain.

Every issuer in tokens.json keeps raw token balances fixed and raises a
multiplier when dividends are reinvested or the stock splits. One raw token is
`multiplier` shares, so:

    price per share   = raw token price / multiplier
    shares held (hedge size) = raw token qty * multiplier

Readers (stdlib only, public RPCs, no keys):

  xStocks  (Solana, Token-2022 `scaledUiAmountConfig` extension)
      getMultipleAccounts(jsonParsed) -> multiplier, newMultiplier,
      newMultiplierEffectiveTimestamp. Once the effective timestamp has passed
      the new multiplier is the live one.
  bStocks  (BSC)      uiMultiplier() (1e18-scaled); pendingMultiplier() is read
                      as (newMultiplier, effectiveTimestamp) when both are set.
  Coinbase (Base B20) uiMultiplier() (1e18-scaled).
  Ondo     (Ethereum / BSC) Ondo's SyntheticSharesOracle getSValue(token)
      -> (sValue 1e18-scaled, paused). Verified 2026-12-28: the Ethereum oracle
      (0x9bc39db6...) answers TSLAon, SPYon and QQQon; the BSC oracle
      (0xf4fd8a1b...) answers MCDon. Ondo Ethereum tokens the oracle does not
      hold revert, and Ondo's own REST API needs a key, so those tokens fall
      back to a `multiplier` value in tokens.json when one is set (flagged
      MULTIPLIER_FALLBACK) and are otherwise UNKNOWN, which blocks entry.

Every reader goes through an injectable `rpc` callable so tests run offline.
"""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Callable

SOLANA_RPCS = ["https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com"]
EVM_RPCS = {
    "ethereum": ["https://ethereum-rpc.publicnode.com", "https://1rpc.io/eth"],
    "bsc": ["https://bsc-rpc.publicnode.com", "https://bsc-dataseed.bnbchain.org"],
    "base": ["https://base-rpc.publicnode.com", "https://mainnet.base.org"],
}

# Function selectors (first 4 bytes of keccak256 of the signature)
SEL_UI_MULTIPLIER = "a60bf13d"        # uiMultiplier()
SEL_PENDING_MULTIPLIER = "6fe968a3"   # pendingMultiplier()
SEL_GET_SVALUE = "0a562827"           # getSValue(address)

ONDO_ORACLES = {
    "ethereum": "0x9bc39db6fbb44b91a48b8d5a6c208b82b1741be6",
    "bsc": "0xf4fd8a1b412633e10527454137a29db7aa35f15e",
}

SRC_SOLANA = "solana_scaledUiAmount"
SRC_EVM_UI = "evm_uiMultiplier"
SRC_ONDO = "ondo_sValue_oracle"
SRC_FALLBACK = "tokens_json_fallback"

# A multiplier is "changed" when it moves by more than this (relative)
CHANGE_EPSILON = 1e-9

RpcFn = Callable[[str, Any], Any]  # (url, payload) -> decoded JSON response


def http_rpc(url: str, payload: Any, timeout: int = 12) -> Any:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _first_ok(urls: list[str], payload: Any, rpc: RpcFn) -> Any:
    last: Exception | None = None
    for url in urls:
        try:
            res = rpc(url, payload)
            if res is not None:
                return res
        except Exception as e:  # noqa: BLE001 - try the next public RPC
            last = e
    if last:
        raise last
    return None


def _word(hexdata: str, i: int) -> int:
    h = hexdata[2:] if hexdata.startswith("0x") else hexdata
    chunk = h[64 * i: 64 * (i + 1)]
    return int(chunk, 16) if len(chunk) == 64 else 0


# --------------------------------------------------------------------------- #
# Solana
# --------------------------------------------------------------------------- #
def parse_scaled_ui_config(account: dict[str, Any] | None, now_s: float) -> dict[str, Any] | None:
    """Effective multiplier + pending change from a jsonParsed Token-2022 mint."""
    if not account:
        return None
    info = (((account.get("data") or {}).get("parsed") or {}).get("info")) or {}
    for ext in info.get("extensions") or []:
        if ext.get("extension") != "scaledUiAmountConfig":
            continue
        st = ext.get("state") or {}
        try:
            cur = float(st.get("multiplier"))
            new = float(st.get("newMultiplier") or cur)
            eff_ts = int(st.get("newMultiplierEffectiveTimestamp") or 0)
        except (TypeError, ValueError):
            return None
        if eff_ts and now_s >= eff_ts:
            live, pending = new, None
        else:
            live = cur
            pending = {"multiplier": new, "effectiveTs": eff_ts} if (eff_ts and abs(new - cur) > CHANGE_EPSILON) else None
        return {"multiplier": live, "pending": pending, "decimals": info.get("decimals")}
    # Token-2022 mint without the extension, or a classic SPL mint: 1 token = 1 share
    if info:
        return {"multiplier": 1.0, "pending": None, "decimals": info.get("decimals"), "noExtension": True}
    return None


def read_solana_multipliers(addresses: list[str], now_s: float, rpc: RpcFn = http_rpc) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(addresses), 100):
        chunk = addresses[i:i + 100]
        payload = {"jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
                   "params": [chunk, {"encoding": "jsonParsed"}]}
        try:
            res = _first_ok(SOLANA_RPCS, payload, rpc) or {}
        except Exception:
            continue
        for addr, acct in zip(chunk, ((res.get("result") or {}).get("value")) or []):
            parsed = parse_scaled_ui_config(acct, now_s)
            if parsed:
                out[addr.lower()] = {**parsed, "source": SRC_SOLANA}
    return out


# --------------------------------------------------------------------------- #
# EVM (batched eth_call per chain)
# --------------------------------------------------------------------------- #
def _eth_call_batch(chain: str, calls: list[tuple[str, str]], rpc: RpcFn) -> list[str | None]:
    """calls = [(to, data_hex_without_0x)] -> result hex per call (None on revert/error)."""
    if not calls:
        return []
    payload = [
        {"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": to, "data": "0x" + data}, "latest"]}
        for i, (to, data) in enumerate(calls)
    ]
    try:
        res = _first_ok(EVM_RPCS.get(chain, []), payload, rpc)
    except Exception:
        return [None] * len(calls)
    by_id: dict[int, str | None] = {}
    for r in res if isinstance(res, list) else []:
        val = r.get("result")
        by_id[int(r.get("id", -1))] = val if (isinstance(val, str) and len(val) > 2) else None
    return [by_id.get(i) for i in range(len(calls))]


def read_evm_multipliers(tokens: list[dict[str, Any]], now_s: float, rpc: RpcFn = http_rpc) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    by_chain: dict[str, list[dict[str, Any]]] = {}
    for t in tokens:
        by_chain.setdefault(t["chain"], []).append(t)
    for chain, toks in by_chain.items():
        calls: list[tuple[str, str]] = []
        plan: list[tuple[dict[str, Any], str]] = []
        for t in toks:
            addr = t["address"]
            if t["issuer"] == "Ondo":
                oracle = ONDO_ORACLES.get(chain)
                if oracle:
                    calls.append((oracle, SEL_GET_SVALUE + addr[2:].lower().rjust(64, "0")))
                    plan.append((t, "ondo"))
            else:
                calls.append((addr, SEL_UI_MULTIPLIER))
                plan.append((t, "ui"))
                if t["issuer"] == "bStocks":
                    calls.append((addr, SEL_PENDING_MULTIPLIER))
                    plan.append((t, "pending"))
        results = _eth_call_batch(chain, calls, rpc)
        for (t, kind), res in zip(plan, results):
            key = t["address"].lower()
            if res is None:
                continue
            if kind == "ondo":
                sval = _word(res, 0) / 1e18
                if sval > 0:
                    out[key] = {"multiplier": sval, "pending": None, "paused": bool(_word(res, 1)), "source": SRC_ONDO}
            elif kind == "ui":
                m = _word(res, 0) / 1e18
                if m > 0:
                    out[key] = {"multiplier": m, "pending": None, "source": SRC_EVM_UI}
            elif kind == "pending" and key in out:
                new_m, eff = _word(res, 0) / 1e18, _word(res, 1)
                if new_m > 0 and eff > 0 and abs(new_m - out[key]["multiplier"]) > CHANGE_EPSILON:
                    if now_s >= eff:
                        out[key]["multiplier"] = new_m
                    else:
                        out[key]["pending"] = {"multiplier": new_m, "effectiveTs": eff}
    return out


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def read_multipliers(
    tokens: list[dict[str, Any]],
    now_s: float | None = None,
    rpc: RpcFn = http_rpc,
) -> dict[str, dict[str, Any]]:
    """
    Multiplier info per token address (lowercase):
      {"multiplier": float|None, "source": str|None, "pending": {...}|None,
       "paused": bool, "flags": [..]}
    Order: on-chain reader -> tokens.json `multiplier` (flag MULTIPLIER_FALLBACK)
    -> unknown (multiplier None, flag MULTIPLIER_UNKNOWN; entry is blocked).
    """
    now = float(now_s if now_s is not None else time.time())
    sol = [t["address"] for t in tokens if t["chain"] == "solana"]
    evm = [t for t in tokens if t["chain"] in EVM_RPCS]
    read: dict[str, dict[str, Any]] = {}
    try:
        read.update(read_solana_multipliers(sol, now, rpc))
    except Exception:
        pass
    try:
        read.update(read_evm_multipliers(evm, now, rpc))
    except Exception:
        pass

    out: dict[str, dict[str, Any]] = {}
    for t in tokens:
        key = t["address"].lower()
        r = read.get(key)
        flags: list[str] = []
        if r and r.get("multiplier"):
            info = {"multiplier": float(r["multiplier"]), "source": r["source"],
                    "pending": r.get("pending"), "paused": bool(r.get("paused"))}
            if info["paused"]:
                flags.append("MULTIPLIER_PAUSED")
        elif t.get("multiplier"):
            info = {"multiplier": float(t["multiplier"]), "source": SRC_FALLBACK,
                    "pending": None, "paused": False, "asOf": t.get("multiplierAsOf")}
            flags.append("MULTIPLIER_FALLBACK")
        else:
            info = {"multiplier": None, "source": None, "pending": None, "paused": False}
            flags.append("MULTIPLIER_UNKNOWN")
        info.update({"symbol": t.get("symbol"), "chain": t["chain"], "issuer": t.get("issuer"), "flags": flags})
        out[key] = info
    return out


def multiplier_changed(prev: float | None, cur: float | None) -> bool:
    if prev is None or cur is None or prev <= 0:
        return False
    return abs(cur - prev) / prev > CHANGE_EPSILON


def pending_change_near(info: dict[str, Any] | None, now_s: float,
                        before_h: float = 24.0, after_h: float = 1.0) -> bool:
    """True when a pending multiplier change takes effect within [now - after_h, now + before_h]."""
    p = (info or {}).get("pending") or {}
    ts = p.get("effectiveTs")
    if not ts:
        return False
    return (now_s - after_h * 3600.0) <= float(ts) <= (now_s + before_h * 3600.0)
