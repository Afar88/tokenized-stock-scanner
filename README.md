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
| `--json` | off | Print full JSON snapshot to stdout |
| `--out` | none | Write JSON snapshot to a file |
| `--watch` | `0` | Re-scan every `N` seconds (`0` = run once) |

## Interactive Dashboard (`index.html`)

Open [`index.html`](./index.html) directly in any browser (or serve it via GitHub Pages). It includes:
- Preloaded snapshot from **Dec 28, 2026** (29 stocks/ETFs, 160+ healthy two-sided pools)
- Live **Refresh Live** button querying DexScreener & Hyperliquid directly from the browser
- Interactive trade size, DEX fee (`1–100 bps`), liquidity, and volume controls
- Visual **Price Map** chart comparing US reference price, Hyperliquid mark price, and every healthy pool across chains
- **Hyperliquid Perps** and **All Pools** explorer tables

## Important Caveats

- **Cross-issuer tokens cannot be bridged to each other.** Do not send `NVDAB` (BSC) to a Solana `NVDAx` address.
- **Check exact pool fee tiers.** Some V3 pools (including Ethereum `communityV3`) charge `0.30%–1.00%` swap fees per leg. Adjust `--fee-bps` or the dashboard slider before trusting a spread.
- **Slippage is an estimate.** CLMM/DLMM pools can have tighter or steeper slippage depending on active tick concentration. Always verify the live quote in an aggregator before swapping.
- This project is for research and educational purposes—**not financial advice**.
