# Tokenized Stock Arbitrage & Hyperliquid Basis Scanner

A zero-dependency scanner for comparing **1:1 backed tokenized stocks** across major blockchains against **US reference stock prices** and **Hyperliquid HIP-3 (`xyz`) perpetuals**—modeling fees, liquidity-adjusted slippage, and gas costs so you can tell real gaps from fee traps.

## Coverage

| Layer | Venue / Issuer | Chain | Ticker Pattern |
| :--- | :--- | :--- | :--- |
| Spot Tokenized Stock | **xStocks** | Solana | `NVDAx`, `TSLAx`, `AAPLx`, `SPYx`, `QQQx`… |
| Spot Tokenized Stock | **Ondo** | Ethereum | `NVDAon`, `TSLAon`, `AAPLon`, `SPYon`, `QQQon`… |
| Spot Tokenized Stock | **bStocks** | BSC | `NVDAB`, `TSLAB`, `AAPLB`, `SPYB`, `QQQB`… |
| Spot Tokenized Stock | **Coinbase** | Base | `NVDAc`, `TSLAc`, `AAPLc`, `MSFTc`, `GOOGLc`… |
| Perpetual Futures | **Hyperliquid (`xyz`)** | Hyperliquid | `xyz:NVDA`, `xyz:TSLA`, `xyz:AAPL`, `xyz:SP500`, `xyz:XYZ100`… |
| US Reference | **Yahoo Finance** | — | 29 stocks &amp; ETFs (see below) |

All DEX pools are matched strictly by **verified contract address** in [`tokens.json`](./tokens.json) to prevent lookalike/fake tokens from polluting scans.

### Tracked Tickers (29)
- **Big Tech &amp; AI:** `NVDA`, `TSLA`, `AAPL`, `MSFT`, `GOOGL`, `AMZN`, `META`, `PLTR`, `AMD`, `AVGO`, `MU`, `INTC`, `ORCL`, `TSM`, `BABA`, `MRVL`, `NFLX`
- **Crypto &amp; Fintech:** `COIN`, `MSTR`, `HOOD`, `CRCL`
- **ETFs &amp; Commodities:** `SPY`, `QQQ`, `SOXL`, `GLD`, `SLV`
- **Consumer &amp; Healthcare:** `LLY`, `KO`, `MCD`

*(Note: `GLD` and `SLV` intentionally omit Hyperliquid perps because share ETF prices differ from spot per-ounce `xyz:GOLD`/`xyz:SILVER` contract prices.)*

## What It Detects

1. **Same-Issuer Arbitrage (`SAME-ISSUER`)**: Same token contract priced differently across pools/DEXs (actually transferable / executable on the same contract).
2. **Spot vs. Hyperliquid Perp Basis (`SPOT/HL PERP`)**: Buy a discounted spot token and open a matching 1x short on the Hyperliquid `xyz` perp (displays live funding APR so you know whether shorts get paid or pay).
3. **Cross-Issuer Dislocation (`CROSS-ISSUER*`)**: Price gap between *different* issuers (e.g., `NVDAon` on Ethereum vs. `NVDAx` on Solana). Clearly flagged as **non-transferable** because different issuers' tokens are separate smart contracts.

### Pool Health Filtering
One-sided or stale DEX pools often report inflated TVL with near-zero liquidity on the quote side. By default, the scanner enforces:
- Minimum total liquidity: `$25,000`
- Minimum depth on **each** side (base & quote): `$5,000`
- Minimum 24h volume: `$500`
- Price sanity band: within `±20%` of the US stock reference price

## Quick Start (CLI)

Requires only **Python 3.10+** (standard library only—no `pip install`).

```bash
# Run a single live scan ($1,000 trade size, 5 bps DEX fee per leg)
python3 scanner.py

# Filter specific tickers, custom size & fee tier, re-scan every 30s
python3 scanner.py --ticker NVDA TSLA GOOGL --size 5000 --fee-bps 10 --watch 30

# Export raw JSON snapshot
python3 scanner.py --json --out snapshot.json
```

### Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--ticker` | all 29 | Filter to specific stock tickers (e.g. `NVDA TSLA`) |
| `--size` | `1000` | Trade size in USD for slippage & gas math |
| `--fee-bps` | `5` | DEX swap fee per leg in basis points (`5` = `0.05%`) |
| `--min-liq` | `25000` | Minimum total pool liquidity (USD) |
| `--min-vol` | `500` | Minimum 24h pool volume (USD) |
| `--min-side` | `5000` | Minimum depth on **each** side of the pool (USD) |
| `--verify-quotes` | off | Stage 1: verify top Spot/HL routes with **Jupiter Lite**, **KyberSwap**, and **Hyperliquid `l2Book`** |
| `--max-verify` | `12` | Maximum candidate Spot/HL routes to verify with live aggregator quotes |
| `--hold-days` | `3` | Stage 2: target holding horizon (days) for funding-carry Total Edge scoring |
| `--funding-lookback-days` | `7` | Trailing window (days) of hourly HL `fundingHistory` used for the **median** funding projection |
| `--min-funding-apr` | `0.0` | Entry gate: only enter when the trailing-median funding APR `%` is **strictly greater** than this |
| `--hl-taker-bps` | auto | Force one HL taker fee (bps) on every xyz market. Default: per market from the HL API (`9` standard, `0.9` growth mode) |
| `--paper` | off | Stages 1–4: run full paper-trading cycle (implies `--verify-quotes`, dry-run only) |
| `--paper-report` | off | Print SQLite paper-trading portfolio, margin health, and closed trade stats |
| `--leverage` | `1.0` | Target HL short leverage (`1.0–5.0`, clamped by per-ticker volatility tier) |
| `--reserve-usd` | `5000` | Initial idle USDC reserve for Stage 4 Margin Guard auto-top-up |
| `--min-net` | `0.15` | Minimum verified net entry `%` required to open a paper position |
| `--db` | `paper_trades.db` | SQLite paper-trading database path (gitignored) |
| `--event-log` | none | Optional local JSONL audit trail (no external alert service required) |
| `--json` | off | Print full JSON snapshot to stdout |
| `--out` | none | Write JSON snapshot to a file |
| `--watch` | `0` | Re-scan every `N` seconds (`0` = run once) |

## Stages 1–4 Automation Engine (No External Keys, Dry-Run Default)

| Stage | Module | What It Does |
| :--- | :--- | :--- |
| **Stage 1** | [`quotes.py`](./quotes.py) | Fetches **real executable DEX quotes** (Jupiter Lite on Solana, KyberSwap on Ethereum/Base/BSC with exact on-chain decimals verified in `tokens.json`) and walks **Hyperliquid `l2Book`** bids/asks for true VWAP fill prices. |
| **Stage 2** | [`signals.py`](./signals.py) + [`hl_info.py`](./hl_info.py) | Computes `Total Edge = Entry Net + Expected Funding − Exit Costs` with funding projected from a **trailing 7-day median** of hourly HL funding, gates entry on median APR `> --min-funding-apr`, classifies US open vs after-hours/weekend regimes, flags negative-funding traps (e.g. `SOXL`), and enforces volatility-tier leverage caps (`volatile ≤ 2x`, `standard ≤ 3x`, `bluechip ≤ 5x`). |
| **Stage 3** | [`executor.py`](./executor.py) | Two-legged `PRECHECK → SPOT_LEG → CONFIRM → HL_SHORT_LEG → ACTIVE` state machine with automatic **spot rollback** if leg 2 fails, daily loss limits, max position caps, and an explicit live-trading gate (`LIVE_TRADING_ENABLED=1` + custom wallet adapter required). |
| **Stage 4** | [`margin_guard.py`](./margin_guard.py) + [`paper_trader.py`](./paper_trader.py) | SQLite ledger tracking funding accrual, simulated isolated short liquidation price, `WARN` (`<25%`), `TOP_UP` from idle reserve (`<15%`), `AUTO_TRIM` fallback, liquidation handling, and auto-exit rules. |

```bash
# Verify top Spot/HL routes with real aggregator quotes + HL l2Book
python3 scanner.py --verify-quotes --size 1000 --hold-days 3

# Run full Stages 1–4 paper-trading loop every 30s (dry-run, zero risk)
python3 scanner.py --paper --leverage 5 --min-net 0.15 --watch 30 --event-log events.jsonl

# Inspect portfolio, margin health, and closed trade win rate
python3 scanner.py --paper-report

# Run offline deterministic unit tests
python3 -m unittest discover -s tests -v
```

### Cost Model

| Item | Value used | Source |
| :--- | :--- | :--- |
| HL taker, standard HIP-3 xyz market (tier 0) | **9.0 bps** (`0.090%`) = 2× core `0.045%` | HL fee docs, `deployerFeeScale = 1.0` |
| HL maker, standard (tier 0, reference only) | `3.0 bps` (`0.030%`) | HL fee docs |
| HL taker, market in **growth mode** | **0.9 bps** (`0.009%`) | HL fee docs: growth mode cuts all-in fees by 90% |
| HL fee if per-market data is missing | **9.0 bps** (conservative) | fallback |
| DEX exit fee estimate | `0.05%` + gas | `signals.py` |

- **Growth mode is auto-detected per asset.** `metaAndAssetCtxs` (and `meta`) with `{"dex": "xyz"}` return `growthMode: "enabled"` and `deployerFeeScale` for each asset. The fee is `4.5 bps × (1 + scale)` (`× 2·scale` above 1), then `× 0.1` in growth mode. On Dec 28, 2026, 24 of the 25 tracked xyz perps reported growth mode (`0.9 bps`); `xyz:MSTR` did not (`9 bps`). The same fee is used on entry (`scanner.py`/`quotes.py`) and exit (`signals.py`, `paper_trader.py`). Use `--hl-taker-bps 9` to price every market at the standard rate.
- **Funding is projected from a median, not the latest print.** Hourly xyz funding is very noisy (seen from about `-1100%` to `+1050%` APR over three weeks, median about `+5.5%`). Expected carry uses the median of the last `--funding-lookback-days` of `fundingHistory` (`rate × 24 × 365`), fetched once per coin per run. The latest reading is kept as `fundingAprLatestPct` for display only. If history is unavailable the projection is `0` and the route is flagged `FUNDING_HISTORY_UNAVAILABLE` and skipped.
- **Auto-exit on a funding flip** uses the **last 24h median** (`fundingApr24hMedianPct`, still `≤ -25%` APR), so one spike cannot force an exit. Funding *accrual* in the paper ledger still uses the live hourly rate.

### Real-World Catch from Live Quote Verification
During US market hours on Dec 28, 2026, raw DexScreener mid-prices showed phantom positive spreads on `MUon` (`$731.62`), `NVDAon` (`$139.65`), and `GOOGLx` (`$288.16`). Stage 1 executable verification immediately caught that real buy quotes were **$746.29** (KyberSwap `MUon`), **$141.65** (KyberSwap `NVDAon`), and **$290.06** (Jupiter `GOOGLx`)—all *losses* vs Hyperliquid `l2Book` shorts—so the paper trader logged them and refused to open a single losing trade.

## Interactive Dashboard (`index.html`)

Open [`index.html`](./index.html) directly in any browser (or serve it via GitHub Pages). It includes:
- Preloaded snapshot from **Dec 28, 2026** (29 stocks/ETFs, 160+ healthy two-sided pools)
- Live **Refresh Live** button querying DexScreener & Hyperliquid directly from the browser
- Interactive trade size, DEX fee (`1–100 bps`), liquidity, and volume controls
- Visual **Price Map** chart comparing US reference price, Hyperliquid mark price, and every healthy pool across chains
- **Hyperliquid Perps** and **All Pools** explorer tables

## Important Caveats

- **Cross-issuer tokens cannot be bridged to each other.** Do not send `NVDAB` (BSC) to a Solana `NVDAx` address.
- **Check exact pool fee tiers.** Some V3 pools (including Ethereum `communityV3`) charge `0.30%–1.00%` swap fees per leg. Use `--verify-quotes` or adjust `--fee-bps` before trusting a spread.
- **Live execution is strictly gated off by default.** No private keys are stored or read by this repo, and no external alert service (e.g., Telegram) is configured.
- This project is for research and educational purposes—**not financial advice**.
