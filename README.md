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
| `--verify-quotes` | off | Stage 1: price Spot/HL routes from **executable quotes** (per-chain fallback chain, see below) and **Hyperliquid `l2Book`** |
| `--rank-by` | `executable` | `executable`: quote **every** eligible route and rank by executable entry net. `dexscreener`: legacy, rank by DexScreener basis and quote only the top `--max-verify` |
| `--max-quotes` | `60` | Cap on routes sent for executable quotes in `--rank-by executable` (each route makes 1 call, up to 3 if fallbacks are needed) |
| `--max-verify` | `12` | Routes to quote in `--rank-by dexscreener` |
| `--quote-workers` | `8` | Concurrent quote threads (per-host throttling and backoff still apply) |
| `--sanity-band-pct` | `5` | Pre-filter: drop a route when its cheapest healthy pool's DexScreener price is more than this `%` from the HL mark |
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
| **Stage 1** | [`quotes.py`](./quotes.py) | Fetches **real executable DEX quotes** through a per-chain fallback chain (Jupiter Lite → Raydium → LI.FI on Solana; KyberSwap → Velora → LI.FI on Ethereum/Base/BSC, exact on-chain decimals from `tokens.json`) and walks **Hyperliquid `l2Book`** bids/asks for true VWAP fill prices. |
| **Stage 2** | [`signals.py`](./signals.py) + [`hl_info.py`](./hl_info.py) | Computes `Total Edge = Entry Net + Expected Funding − Exit Costs` with funding projected from a **trailing 7-day median** of hourly HL funding, gates entry on median APR `> --min-funding-apr`, classifies US open vs after-hours/weekend regimes, flags negative-funding traps (e.g. `SOXL`), and enforces volatility-tier leverage caps (`volatile ≤ 2x`, `standard ≤ 3x`, `bluechip ≤ 5x`). |
| **Stage 3** | [`executor.py`](./executor.py) | Two-legged `PRECHECK → SPOT_LEG → CONFIRM → HL_SHORT_LEG → ACTIVE` state machine with automatic **spot rollback** if leg 2 fails, daily loss limits, max position caps, and an explicit live-trading gate (`LIVE_TRADING_ENABLED=1` + custom wallet adapter required). |
| **Stage 4** | [`margin_guard.py`](./margin_guard.py) + [`paper_trader.py`](./paper_trader.py) | SQLite ledger tracking funding accrual, simulated isolated short liquidation price, `WARN` (`<25%`), `TOP_UP` from idle reserve (`<15%`), `AUTO_TRIM` fallback, liquidation handling, and auto-exit rules. |

```bash
# Quote every eligible Spot/HL route and rank by executable entry net
python3 scanner.py --verify-quotes --size 1000 --hold-days 3

# Legacy: rank by DexScreener basis, quote only the top 12
python3 scanner.py --verify-quotes --rank-by dexscreener --max-verify 12

# Run full Stages 1–4 paper-trading loop every 30s (dry-run, zero risk)
python3 scanner.py --paper --leverage 5 --min-net 0.15 --watch 30 --event-log events.jsonl

# Inspect portfolio, margin health, and closed trade win rate
python3 scanner.py --paper-report

# Run offline deterministic unit tests
python3 -m unittest discover -s tests -v
```

### Route Selection by Executable Quotes (`--rank-by executable`)

DexScreener mid-prices and gross spreads are not executable: in one live run all 5 routes the old DexScreener ranking sent to verification (AAPL, GOOGL, PLTR, MU, NVDA) had a negative entry net on real quotes (`-0.10%` to `-0.99%`). Routes are now chosen like this:

1. **Cheap pre-filter (no quote calls).** A `(ticker, token)` route is eligible when the ticker has a live HL xyz perp, the token has at least one pool passing `--min-liq` / `--min-vol` / `--min-side`, and that pool's DexScreener price is within `--sanity-band-pct` of the HL mark.
2. **Quote every eligible route** (up to `--max-quotes`) on a thread pool (`--quote-workers`), with an 8 s timeout per call, a minimum spacing per host, and exponential backoff (2 s → 30 s) after HTTP 429/5xx. A host in backoff is skipped right away, so the next fallback source answers instead.
3. **Entry net from executable prices:** `(HL l2Book short VWAP − executable buy price) / buy price − per-market HL taker fee − gas`. DEX fees and price impact are already inside the executable price. Each HL book is fetched once per coin per scan.
4. **Rank by executable entry net** (then Total Edge). DexScreener only orders routes when the cap bites. Each route records `quoteSource`, `executable`, `fallbackUsed` and `quoteAttempts`; the scan records totals in `quoteStats`.

### Quote Sources and Fallback Order

Every source is free and keyless. Each was checked with a live buy quote for `NVDAx` (Solana), `NVDAon` (Ethereum), `NVDAB` (BSC) and `NVDAc` (Base) on Dec 28, 2026. Sources are tried in order; the first one that returns a quote wins.

| Chain | 1st (primary) | 2nd | 3rd |
| :--- | :--- | :--- | :--- |
| Solana | Jupiter Lite `lite-api.jup.ag/swap/v1/quote` | Raydium `transaction-v1.raydium.io/compute/swap-base-in` | LI.FI `li.quest/v1/quote` |
| Ethereum / Base / BSC | KyberSwap `aggregator-api.kyberswap.com/{chain}/api/v1/routes` | Velora (ParaSwap) `api.paraswap.io/prices` | LI.FI `li.quest/v1/quote` |

- LI.FI's quote already includes its fixed 0.25% fee, so it is the most conservative last resort. It is keyless but tightly rate limited, so it is throttled to 1 request per second.
- Gas comes from the source when it reports one (KyberSwap `gasUsd`, Velora `gasCostUSD`, LI.FI `gasCosts`); otherwise the chain default is used and the quote is marked `gasEstimated`.

Checked and **not** wired:

| Source | Why |
| :--- | :--- |
| Jupiter `api.jup.ag/swap/v1/quote` (no key) | Answered without a key in testing, but Jupiter documents it as the keyed endpoint and it runs on the same routing as Lite, so it would fail together with the primary. |
| Jupiter `quote-api.jup.ag/v6` | Deprecated by Jupiter, and the connection was refused from the test host. |
| OpenOcean v3/v4 (`open-api.openocean.finance`) | HTTP 403 (Cloudflare challenge) from the test host for every User-Agent tried. The undocumented legacy `ethapi.openocean.finance/v2` answered, but it has no USD gas figure and no stability promise. |
| Odos `api.odos.xyz/sor/quote/v2` and `v3` | HTTP 530 (Cloudflare tunnel error) on every call during testing. |
| 0x `api.0x.org` | HTTP 401: needs an API key. |
| 1inch `api.1inch.dev` | HTTP 401: needs an API key. |
| OKX DEX aggregator | HTTP 401: needs `OK-ACCESS-KEY` signed headers. |

### The Non-Executable Rule

If every executable source fails for a token, the route is priced from the DexScreener mid only so it still shows up in the report. It is marked `quoteSource="dexscreener_estimate"`, `executable=false`, `skipReason="NON_EXECUTABLE_QUOTE"`. The executor refuses any route with `executable=false` or `quoteSource="dexscreener_estimate"`, even if its `skipReason` is cleared, so **no paper or live entry can ever open on a non-executable route**.

**HL book fallback:** if `l2Book` fails or comes back one-sided, it is retried once. If it still fails the route gets `skipReason="HL_L2BOOK_UNAVAILABLE"` (or `HL_L2BOOK_THIN` if the book cannot fill 95% of the size) and is never entered.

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

## Paper trading (automatic)

A GitHub Actions workflow, [`.github/workflows/paper-trade.yml`](./.github/workflows/paper-trade.yml), runs the paper trader on its own. It is **paper only**: no keys, no secrets, and live trading stays disabled (the runner never sets `LIVE_TRADING_ENABLED`, and strips it if present).

**What runs, every 15 minutes** (`cron: */15 * * * *`, plus a manual button):

1. Restore the SQLite ledger (`paper_trades.db`) and the JSONL audit log (`events.jsonl`) from the `paper-data` branch. On the very first run the branch does not exist, so a fresh ledger starts with the default $5,000 reserve.
2. Run one cycle of [`ci/paper_run.py`](./ci/paper_run.py), which calls `scanner.py --paper --db … --event-log …` with the defaults (`--rank-by executable`, `--max-quotes 60`, `--min-net 0.15`, 1x leverage, $1,000 size). That single pass quotes every eligible route, marks open positions to market (funding accrual, Margin Guard top-up / trim, exits), then opens new paper positions that clear the gates.
3. Write `reports/latest.md` (the last run in full: routes quoted, best executable entry net, top routes, open positions, PnL, recent ledger events) and append one row to `reports/YYYY-MM-DD.md` (UTC day: time, status, routes quoted, best executable net, entries opened, open positions, paper PnL).
4. Save everything back to `paper-data`.

Runs never overlap (`concurrency: paper-trade`) and each is capped at 12 minutes. A scan that fails (an API outage, a timeout, a crash) does **not** fail the workflow: the run is logged as `ERROR` or `NO_DATA` with the reason in both reports, and the next run tries again.

**Where the results live:** the [`paper-data`](https://github.com/Afar88/tokenized-stock-scanner/tree/paper-data) branch, starting with [`reports/latest.md`](https://github.com/Afar88/tokenized-stock-scanner/blob/paper-data/reports/latest.md). Download `paper_trades.db` from that branch and run `python3 scanner.py --paper-report --db paper_trades.db` for the full ledger view.

**Permanent log:** every hour the reports are copied to [Afar88/tokenized-stock-paper-log](https://github.com/Afar88/tokenized-stock-paper-log) (see its `SUMMARY.md`), so the history is kept even though `paper-data` only holds the latest state.

- `paper-data` is a **snapshot, not a history**: each run replaces the branch with one fresh commit, so the repo does not grow by a new database copy every 15 minutes. The per-run history is the daily report files.
- To keep the database small, skipped signals (routes that did not qualify) are kept for 24 hours; opened trades, positions and ledger events are kept forever. Routine `REJECTED` lines in `events.jsonl` are capped at the latest 1,500. Raw scan snapshots are not stored.
- If someone else updates `paper-data` while a run is in flight, the run does not overwrite it: it keeps the newer data, adds its report row marked "ledger not saved (push conflict)", and retries the push.

**Run it now:** Actions tab → **Paper trade** → **Run workflow** (branch `main`). Or with the CLI: `gh workflow run paper-trade.yml`.

**Stop it:** Actions tab → **Paper trade** → `…` → **Disable workflow** (or `gh workflow disable paper-trade.yml`). Enable it again the same way. The ledger on `paper-data` is kept; delete that branch to start over from a fresh ledger.

**Things to know:**

- GitHub runs schedules on a best-effort basis: runs can start late (often 5–30 minutes at busy times, especially near the top of the hour) or be skipped. Expect fewer than 96 runs a day.
- GitHub disables scheduled workflows in a public repo after **60 days without repository activity**. GitHub does not say whether bot pushes to a non-default branch like `paper-data` count, so do not rely on them. Instead, once every 30 days a run calls the "enable workflow" API on itself (a no-op when it is already enabled, no commits made), which is the common way to keep a schedule alive. If GitHub still disables it, re-enable it from the Actions tab.
- The quote APIs (KyberSwap, Jupiter Lite, Velora, LI.FI, DexScreener, Hyperliquid) are called from GitHub's shared runner IPs, which can be rate limited or blocked more often than a home connection. The fallback chain handles some of this; a run where nothing could be quoted shows up as `NO_DATA`.
- During an outage, open positions keep their last known prices and funding rate until data comes back.
- Scheduled runs use GitHub Actions minutes; public repositories run on standard GitHub-hosted runners for free.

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
