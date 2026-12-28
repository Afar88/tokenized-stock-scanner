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
| `--funding-lookback-days` | `7` | Trailing window (days) of hourly HL `fundingHistory` for the funding projection (the **lower** of the median and the 10% trimmed mean) |
| `--min-funding-apr` | `0.0` | Entry gate: only enter when the projected funding APR `%` is **strictly greater** than this |
| `--hl-taker-bps` | auto | Force one HL taker fee (bps) on every xyz market. Default: per market from the HL API (`9` standard, `0.9` growth mode) |
| `--paper` | off | Stages 1–4: run full paper-trading cycle (implies `--verify-quotes`, dry-run only) |
| `--paper-report` | off | Print SQLite paper-trading portfolio, margin health, and closed trade stats |
| `--leverage` | `1.0` | Target HL short leverage (`1.0–5.0`), clamped by the tier caps, the session cap and the discovery-bound gate. The paper workflow passes `3` |
| `--leverage-caps` | `interim` | `interim`: volatile 1x / standard 2x / bluechip 3x. `tier`: the long-run caps 2x / 3x / 5x |
| `--no-multipliers` | off | Skip reading share multipliers (1 raw token = 1 share). Not recommended |
| `--no-earnings-rule` | off | Disable the earnings blackout and pre-report de-risk |
| `--earnings-unknown` | `block` | When every earnings source fails for a stock: `block` entry or `allow` (flag only) |
| `--earnings-pre-hours` / `--earnings-pre-hours-unconfirmed` / `--earnings-post-hours` | `48` / `72` / `24` | Entry blackout around a report |
| `--earnings-derisk-hours` | `6` | Cut open positions to ≤1x (or close) this many hours before a report |
| `--no-regime-rule` | off | Disable the weekend/holiday leverage cap and the internal-pricing entry block |
| `--weekend-max-leverage` / `--weekend-max-leverage-bluechip` | `1.0` / `1.5` | Leverage cap in the weekend/holiday window (the second for 20x-max bluechips) |
| `--no-vol-filter` | off | Disable the volatility/news filter and the consecutive-run confirmation |
| `--confirm-runs` | `2` | Consecutive runs a route must signal before entry |
| `--max-spread-jump` | `0.30` | Skip if the gross spread moved more than this many points since the last run |
| `--max-mark-oracle-gap` | `0.5` | Skip if `abs(mark − oracle)` is above this `%` |
| `--no-exdiv-rule` | off | Disable the ex-dividend / multiplier-change guard |
| `--max-pool-share-pct` | `2` | Max open notional per token as `%` of its healthy-pool liquidity (`0` disables) |
| `--converge-noise-pct` | `0.10` | `CONVERGED` exit needs an executable round-trip PnL of at least this `%` |
| `--trim-cooldown-hours` | `4` | Minimum hours between two `AUTO_TRIM`s of one position |
| `--reserve-usd` | `5000` | Initial idle USDC reserve for Stage 4 Margin Guard auto-top-up |
| `--min-net` | `0.15` | Minimum verified net entry `%` required to open a paper position |
| `--strategy` | `maker` | Paper strategy: `maker` (limit orders on the HL perp around fair value, token hedge once filled; see **Maker mode**), `carry` (hold spot + short perp, collect funding; see **Funding-carry mode**) or `gap` (the original discount-gap entries with TP / CONVERGED exits) |
| `--maker-offset` | `0.20` | Maker: quote distance from fair value in % (backtest pick, see **Maker mode**) |
| `--maker-take-net` | `0.35` | Maker: take liquidity (both legs at once) when the executable gap nets at least this % |
| `--maker-size-usd` / `--maker-max-markets` / `--maker-max-total-usd` | `1000` / `5` / `5000` | Maker: notional per market, markets with a position or resting ask, total open notional + resting asks |
| `--maker-max-delta-usd` | `3000` | Maker kill switch: no new asks while unhedged delta plus resting asks would exceed this |
| `--maker-quote-ttl-min` / `--maker-max-hold-hours` | `20` / `120` | Maker: longest a paper quote is assumed to rest; a hedged pair whose closing bid never fills is closed as a taker after this long |
| `--carry-budget-usd` / `--carry-slots` | `5000` / `5` | Carry: total spot budget split equally over the slots (one pair per HL perp); each slot is quoted and sized at budget / slots, capped by `--max-pool-share-pct` of the pool |
| `--carry-entry-apr` / `--carry-exit-apr` / `--carry-flip-apr` | `5` / `1` / `-25` | Carry: enter when 7d and 3d funding are both ≥ 5% APR; exit when 3d funding < 1% or 24h funding ≤ −25% |
| `--carry-max-adverse` / `--carry-payback-days` / `--carry-hold-days` | `0.25` / `7` / `30` | Carry: spot may cost up to 0.25% more than the perp's per-share bid; the round trip must be paid back by funding within 7 days; costs are amortised over a 30-day hold in the score |
| `--carry-rotate-margin` / `--carry-min-hold-rotate-hours` | `2` / `72` | Carry: rotate the weakest held pair when a candidate beats it by ≥ 2 APR points after switch costs and the held pair is ≥ 72h old |
| `--db` | `paper_trades.db` | SQLite paper-trading database path (gitignored) |
| `--event-log` | none | Optional local JSONL audit trail (no external alert service required) |
| `--json` | off | Print full JSON snapshot to stdout |
| `--out` | none | Write JSON snapshot to a file |
| `--watch` | `0` | Re-scan every `N` seconds (`0` = run once) |

## Stages 1–4 Automation Engine (No External Keys, Dry-Run Default)

| Stage | Module | What It Does |
| :--- | :--- | :--- |
| **Stage 1** | [`quotes.py`](./quotes.py) | Fetches **real executable DEX quotes** through a per-chain fallback chain (Jupiter Lite → Raydium → LI.FI on Solana; KyberSwap → Velora → LI.FI on Ethereum/Base/BSC, exact on-chain decimals from `tokens.json`) and walks **Hyperliquid `l2Book`** bids/asks for true VWAP fill prices. |
| **Stage 2** | [`signals.py`](./signals.py) + [`hl_info.py`](./hl_info.py) | Computes `Total Edge = Entry Net + Expected Funding − Exit Costs` with funding projected from the **lower of the trailing 7-day median and 10% trimmed mean** of hourly HL funding (mean and trimmed mean are reported too), gates entry on that APR `> --min-funding-apr`, classifies sessions with holidays and early closes, flags negative-funding traps (e.g. `SOXL`), and defines volatility-tier leverage caps (long-run `2x / 3x / 5x`; the paper flow uses the interim `1x / 2x / 3x`). |
| **Rules** | [`risk_rules.py`](./risk_rules.py) + [`multipliers.py`](./multipliers.py) | Share multipliers per token, earnings blackout, weekend/holiday regime, volatility/news filter, ex-dividend guard (see **Risk rules** below). |
| **Stage 3** | [`executor.py`](./executor.py) | Two-legged `PRECHECK → SPOT_LEG → CONFIRM → HL_SHORT_LEG → ACTIVE` state machine with automatic **spot rollback** if leg 2 fails, daily loss limits, max position caps, one open position per route, a pool-depth cap, session leverage caps, the discovery-bound liquidation gate, and an explicit live-trading gate (`LIVE_TRADING_ENABLED=1` + custom wallet adapter required). |
| **Stage 4** | [`margin_guard.py`](./margin_guard.py) + [`paper_trader.py`](./paper_trader.py) | SQLite ledger tracking funding accrual (actual `fundingHistory` between runs), simulated isolated short liquidation price with the **per-asset maintenance margin** (`0.5 / maxLeverage`), candle-high liquidation checks between runs, `WARN` (`<25%`), `TOP_UP` from idle reserve (`<15%`), `AUTO_TRIM` fallback (keeps the collateral, books the slice, 4h cooldown), stale-data freeze, and auto-exit rules on **executable** exit prices. |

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
- **Funding is projected conservatively, not from the latest print.** Hourly xyz funding is very noisy (seen from about `-1100%` to `+1050%` APR over three weeks, median about `+5.5%`, which is just the interest-rate floor). The last `--funding-lookback-days` of `fundingHistory` give the median (`fundingAprMedianPct`), the plain mean (`fundingAprMeanPct`) and the 10% trimmed mean (`fundingAprTrimmedMeanPct`); the projection `fundingAprPct` is the **lower** of the median and the trimmed mean (`fundingProjectionBasis` says which). The latest reading is kept as `fundingAprLatestPct` for display only. If history is unavailable the projection is `0` and the route is flagged `FUNDING_HISTORY_UNAVAILABLE` and skipped.
- **Auto-exit on a funding flip** uses the lower of the **last 24h median and 24h trimmed mean** (still `≤ -25%` APR), so one spike cannot force an exit.
- **Funding accrual in the paper ledger** sums the hourly `fundingHistory` rates actually paid since the last update × position size × oracle price. Only if that call fails does it fall back to the 24h median × hours.

### Share multipliers (per-share pricing)

Every issuer keeps raw balances fixed and raises a **multiplier** (shares per raw token) when dividends are reinvested or the stock splits. Aggregators price raw tokens; the perp is per share. The scanner reads the multiplier for every token once per run and uses

- `buyPx = raw quote price / multiplier` (per share), `qty = raw qty × multiplier` (the hedge size in shares),
- the same conversion for the DexScreener sanity band and for exit quotes.

| Issuer | How it is read (keyless) |
| :--- | :--- |
| xStocks (Solana) | Token-2022 `scaledUiAmountConfig` via `getMultipleAccounts` (`newMultiplier` once its effective timestamp has passed) |
| bStocks (BSC) | `uiMultiplier()`; `pendingMultiplier()` read as (new multiplier, effective time) |
| Coinbase (Base) | `uiMultiplier()` |
| Ondo | Ondo `SyntheticSharesOracle.getSValue(token)`: Ethereum oracle `0x9bc39db6…` holds TSLAon/SPYon/QQQon, BSC oracle `0xf4fd8a1b…` holds MCDon |

Ondo Ethereum tokens the oracle does not hold (on Dec 28, 2026: NVDAon, AAPLon, MSFTon, GOOGLon, METAon, PLTRon, MUon, INTCon, CRCLon, SLVon, MRVLon) cannot be read keyless (Ondo's REST API needs a key). They use a `multiplier` field in `tokens.json` if one is set (flagged `MULTIPLIER_FALLBACK`); none is set, so they are **unknown** and blocked with `MULTIPLIER_UNKNOWN`. A multiplier that **changed since the last run** blocks entry for that run (`MULTIPLIER_CHANGED`), and so does a pending change within the next 24h (`MULTIPLIER_CHANGE_PENDING`).

Example (Dec 28, 2026): `MSFTx` 1.00726, `AVGOx` 1.00746, `AAPLx` 1.00380, `NVDAx` 1.00282, `KOx` 1.0265. Before this fix the scanner read these tokens as ~0.3–1% "expensive" vs the perp and under-hedged by `multiplier − 1`.

### Exit pricing and the margin model

- **Open positions are marked at executable prices**: the spot leg at an executable **sell** quote for the raw tokens held (the aggregator it was bought through first, then the fallbacks, so sell-side price impact is charged), the short at the HL `l2Book` **ask** VWAP for the cover. PnL, `TAKE_PROFIT` and `CONVERGED` all use these. `CONVERGED` also needs the executable round trip to be ≥ `--converge-noise-pct`, so mid-vs-mark noise cannot close a position at a loss.
- **Stale data**: if either leg cannot be priced in a run, the position is `STALE`: no exits, trims or funding accrual, and `last_updated_at` is not moved. When data returns, funding is the `fundingHistory` actually paid over the gap, and liquidation is checked against the HL candle **high** since the last update (1m candles, 5m beyond 3 days), which also catches spikes that reverted between runs.
- **Maintenance margin** = half the initial margin at the asset's max leverage (`meta`, `dex=xyz`): 2.5% for 20x names, 5% for 10x names, 5% if unknown. NVDA at 3x: liquidation +27.0% (the old fixed 2.5% said +30.1%).
- **AUTO_TRIM** cuts the notional by 50% but keeps the full collateral on the rest (that is what moves the liquidation price), books the trimmed slice's PnL with exit costs, and does not trim again within `--trim-cooldown-hours`.
- **Reserve**: collateral added from the reserve (top-ups, de-levering) goes back to the reserve when the position closes.

## Risk rules

Each rule is on by default and has a flag (see the table above). Every executable route is evaluated; `riskBlocks` lists all rules that block it and `skipReason` the first. The paper report shows how many routes each rule blocked.

| Rule | Default | Source |
| :--- | :--- | :--- |
| **Earnings blackout** | No entries from 48h before a report (72h if unconfirmed) to 24h after; dates widened by ±1 day. From 6h before (exact time for confirmed dates, ±1 day for estimates) an open position is cut to ≤1x with reserve collateral, or **closed** if the reserve cannot fund it. ETFs (SPY, QQQ, GLD, SLV, SOXL) are exempt | Robinhood `api.robinhood.com/marketdata/earnings/?symbol=X` (primary) and CNBC quote events (fallback); the union of both, cached per run |
| **Earnings fail-safe** | If **every** source fails for a stock, `EARNINGS_UNKNOWN` blocks entry for that ticker (`--earnings-unknown allow` turns it into a flag) | — |
| **Weekend / holiday leverage** | Max 1x (1.5x for 20x-max bluechips) from Fri 15:00 ET to Sun 20:05 ET, on holidays, early-close days and from 15:00 ET the day before a holiday. New entries use the cap; open positions are de-levered (reserve first, then a trim) | Robinhood `api.robinhood.com/markets/XNYS/hours/YYYY-MM-DD/` |
| **Internal pricing** | No new entries while trade.xyz prices internally: Fri 20:00 → Sun 20:05 ET, holidays (until 20:05 ET), after an early close, the evening before a holiday, and the daily 20:00–20:05 ET window | trade.xyz holiday/session docs + the hours above |
| **Calendar fail-safe** | If the hours source fails, `CALENDAR_UNKNOWN` blocks new entries | — |
| **Discovery bound** | Liquidation distance at entry must exceed the discovery bound + 5%: `(1 + 1/maxLev)^(resets+1) − 1` (NVDA/MU/INTC/CRCL/AAPL 1 reset, others 2) | docs.trade.xyz specification index |
| **Volatility / news** | Skip if the perp's 1h range is above 1.25% / 3% / 5% (bluechip / standard / volatile) or its 15m range above 1%, `abs(mark − oracle)` > 0.5%, the stock is halted, or the gross spread moved > 0.30 points since the last run. A route must signal on **2 consecutive runs** (stored in the ledger's `route_state`) | HL `candleSnapshot` (1m), `metaAndAssetCtxs`, CNBC `is_halted` |
| **Ex-dividend** | No entries on the ex-dividend date or the trading day before it, or near a multiplier change | CNBC `div_ex_date`, on-chain multipliers |
| **Leverage caps (interim)** | volatile 1x, standard 2x, bluechip 3x | `risk_rules.INTERIM_LEVERAGE_CAPS` |
| **One position per route / pool depth** | One open position per (ticker, token); open notional per token ≤ 2% of its healthy-pool liquidity | DexScreener pool liquidity |

Design choices: unknown earnings and an unknown calendar **block** (fail safe); CNBC being down while Robinhood answers is fine (Robinhood alone decides), and a missing CNBC ex-dividend date only removes that check (the multiplier-change block still catches the actual change). Missing perp candles block entry (`VOL_DATA_UNAVAILABLE`). All sources are free, keyless and unofficial; they can change without notice.

### Real-World Catch from Live Quote Verification
During US market hours on Dec 28, 2026, raw DexScreener mid-prices showed phantom positive spreads on `MUon` (`$731.62`), `NVDAon` (`$139.65`), and `GOOGLx` (`$288.16`). Stage 1 executable verification immediately caught that real buy quotes were **$746.29** (KyberSwap `MUon`), **$141.65** (KyberSwap `NVDAon`), and **$290.06** (Jupiter `GOOGLx`)—all *losses* vs Hyperliquid `l2Book` shorts—so the paper trader logged them and refused to open a single losing trade.

## Maker mode (paper default)

Since 2026-12-29 the paper bot runs trader CBB's limit-order (maker) method ([`maker.py`](./maker.py)), adapted to our venues. CBB (X article, 2026-09-02) treats a fast real price as fair value, rests maker orders on Hyperliquid HIP-3 xyz perps about 0.12% from fair, re-quotes when fair moves 0.02%, takes liquidity only on big gaps, hedges on the other venue (IBKR for him) only once a quote is filled, caps size per market, adds spread pre-market, and stops on a `maxDelta` kill switch and on stale data (he lost $1.1M when a stale feed made his bot hedge a delta that did not exist). Our hedge venue is the tokenized-stock DEX pools (per-share via [`multipliers.py`](./multipliers.py), executable quotes via [`quotes.py`](./quotes.py)), and the tokens cannot be shorted, so the perp leg is always the short:

| Step | What the paper bot does |
| :--- | :--- |
| Open | Flat market: rest an **ASK** on the perp at fair × (1 + offset). When it fills (a short opened), buy the token for the same share count at the **next run's** executable quote on the best pool. |
| Close | Hedged pair: rest a **BID** on the short at fair × (1 − offset). When it fills (short covered), sell the token at the next run's executable quote. |
| Take | When the executable taker gap (HL bid VWAP vs executable token buy, after taker fee + gas) nets at least `--maker-take-net` (0.35%), both legs are opened at once, like the gap mode (2-run confirmation still applies to taking). |
| Hold? | A hedged pair is **not** handed to the carry book. The maker book exists to harvest the quote spread and turn capital over; the funding the short earns while the closing bid rests is counted. Mixing in carry holds would blur what the paper data teaches about the maker edge. Carry stays available with `--strategy carry`. |

**Fees (official).** Hyperliquid's tier-0 core perp fees are 0.045% taker / 0.015% maker ([fee docs](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees)). HIP-3 markets charge base × (1 + deployer scale) for scale ≤ 1 ([HIP-3 deployer actions](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/hip-3-deployer-actions)); trade.xyz uses scale 1.0, so standard xyz fees are **0.09% taker / 0.03% maker** ([trade.xyz fees](https://docs.trade.xyz/perp-mechanics/fees)). Growth mode cuts all-in fees, rebates and volume credit by 90%: **0.009% taker / 0.003% maker**. On 2026-12-28 the `metaAndAssetCtxs` API showed `growthMode: enabled` and `deployerFeeScale 1.0` on the single-stock perps except non-eligible ones such as MSTR and GOLD. There is **no maker rebate at tier 0**: rebates (−0.001% to −0.003%) need more than 0.5% of 14-day maker volume share and are also cut 90% in growth mode. The bot reads growth mode and scale per market (`hl_info.select_hl_maker_bps`).

**Fair value = the HL oracle price.** During US hours trade.xyz feeds the oracle from the real stock price, which is the closest thing we have to CBB's fast real price. The mark is a median that includes the very book we quote into (circular), and the token mid is thin, lags, and carries the multiplier and pool basis. Mark and token are used as **guards** instead.

**Rules and kill switches**

- Quotes only in the **US regular session** (`risk_rules.session_state`, NYSE calendar incl. holidays and early closes), never after the close; +0.05% extra spread in the first 30 minutes after the open (our version of CBB's pre-market spread).
- New asks pass the existing entry rules (earnings blackout / unknown earnings, ex-dividend and multiplier changes, internal pricing, 1h/15m volatility, mark-oracle gap, spread jump); the 2-run confirmation is skipped for resting quotes. Earnings de-risk closes a hedged pair as a taker.
- **Stale data** blocks a market: newest HL 1m candle older than 5 minutes, |mark − oracle| or |last trade − oracle| > 0.5%, oracle frozen since the last run while trades moved ≥ 0.10%, token quote more than 1% from fair, or last run's fill could not be resolved (candles missing).
- **Limits:** one position per perp, $1,000 per market, at most 5 markets and $5,000 of open notional plus resting asks.
- **maxDelta:** no new asks while |unhedged delta| plus the resting asks that could fill exceeds $3,000; closing bids still rest (they reduce risk). A hedge that cannot be priced for 2 runs closes the short as a taker and trips the switch for that run. A hedged pair whose bid never fills is closed as a taker after 120 hours.

**Paper fill model (conservative).** A quote rests from the run that posts it until the next run (capped at 20 minutes and at the close). It fills only if HL 1m candles that **started after it was posted** traded **through** it by at least one price tick (5 significant figures, at most 6 − szDecimals decimals); a touch is not a fill and there are no partial fills. The hedge (or the token sale after a cover) is priced at the **next run's** executable DEX quote, so the hedge lag and adverse selection are paid in full.

**This is an approximation.** A real maker bot is an always-on process on the Hyperliquid websocket that re-quotes within seconds (CBB's 0.02% rule) and hedges within a second of a fill. A 15-minute GitHub cron cannot do that: our quotes sit stale for up to 20 minutes, which invites exactly the fills a live bot would have pulled, and our hedge waits for the next run. Paper results will therefore differ from a live bot in both directions; treat them as a way to learn fill rates, adverse selection and hedge costs, not as a forecast.

**Backtest (2026-12-28, HL candles + DEX 5m OHLCV; script and data outside the repo).** Same model as the paper engine: runs every 15 minutes in regular hours, fair = HL last trade (the historical oracle is not in the candle API), $1,000 per quote, maker fee 0.003% (growth mode), DEX half-spread and gas from executable quotes measured on 2026-12-28, funding from hourly prints. "Maker vs fair" is the spread kept after the market moved (our ask vs fair when hedged, plus fair when unwound vs our bid); "basis + DEX" is the token leg's drift vs the perp after DEX costs. APR is on $1,500 of capital per market (token + 2x short margin) over the calendar window.

| Set | Offset | Asks | Fills (rate) | Round trips | Maker vs fair | Basis + DEX | Fees + gas | Net / round trip | Adverse sel. ask / bid | Net $ | APR |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 5 DEX pairs (AMZNc, GOOGLc, METAc, NVDAc, NVDAx), 5m, ~11.6 days | 0.08% | 291 | 188 (65%) | 184 | +0.083% | −0.036% | 0.041% | **+0.007%** ($0.07) | +0.002% / −0.084% | +$13.89 | +5.8% |
| same | 0.12% | 292 | 152 (52%) | 150 | +0.134% | +0.001% | 0.041% | **+0.095%** ($0.95) | −0.003% / −0.130% | +$145.05 | +60.6% |
| same | 0.20% | 264 | 108 (41%) | 104 | +0.154% | −0.022% | 0.042% | **+0.092%** ($0.92) | −0.038% / −0.113% | +$99.36 | +41.5% |
| 12 perps, hedge at HL fair (no DEX), 5m, ~17 days | 0.08% | 1,514 | 1,010 (67%) | 1,002 | −0.060% | n/a | 0.006% | **−0.065%** | +0.049% / +0.014% | −$641 | −75% |
| same | 0.12% | 1,506 | 846 (56%) | 838 | −0.048% | n/a | 0.006% | **−0.053%** | +0.039% / +0.011% | −$442 | −52% |
| same | 0.20% | 1,501 | 608 (41%) | 598 | −0.037% | n/a | 0.006% | **−0.042%** | +0.014% / +0.025% | −$237 | −28% |
| 5 DEX pairs, 1m candles, real :07/:22/:37/:52 runs, one session (Dec 28) | 0.08% | 54 | 24 | 21 | +0.070% | +0.048% | 0.040% | +0.078% | +0.047% / −0.116% | +$24.58 | n/a (1 day) |
| same | 0.12% | 54 | 17 | 16 | +0.010% | +0.063% | 0.040% | +0.033% | +0.057% / −0.066% | +$9.15 | n/a |
| same | 0.20% | 70 | 11 | 7 | −0.061% | +0.049% | 0.041% | −0.053% | +0.106% / −0.038% | +$5.51 | n/a |

How to read it honestly:

- The DEX-hedged set is positive at 0.12% and 0.20% (about +0.09% per round trip), but it is small (one to two weeks, 104–184 round trips) and **carried by the two NVDA pools**; AMZNc lost at every offset.
- The broader perp-only test (12 perps, 17 days, the same quotes hedged at HL fair, so no DEX noise) is **negative at every offset**: fills come when the price is running through the quote, and with quotes that sit 15–20 minutes the move usually continues (adverse selection of +0.01% to +0.05% per fill eats the spread). Wider is less bad.
- The one-session 1m check favours tighter quotes, but with 7–21 round trips it is noise.
- **Chosen offset: 0.20%.** No offset is robustly positive, so the most conservative one is used: it has the fewest fills and the least negative perp-only result, and it ties 0.12% in the DEX-hedged set. The paper data from live runs is meant to settle this; change it with `--maker-offset`.
- Not modelled: the opening extra spread's effect on fill rates beyond the first 30 minutes, queue position (we assume we are filled whenever the market trades through), partial fills, HL book depth at our price, DEX quote changes between the 5m bars, and the historical oracle.

## Funding-carry mode (`--strategy carry`)

A 62-day study (Oct 27 – Dec 28, 2026, 18 pools) found no robust edge in buying a discount and waiting for it to close: executable gaps close within minutes and sit inside costs. What pays is the **funding the short collects** (NVDA ~9%, GOOGL/MU ~8%, AMZN/META ~5.5%, TSLA ~4.6%, AAPL ~0.6% APR over the window). So the paper bot ran as a **funding-carry** bot until 2026-12-29 (the **maker** mode is the default now; carry stays behind `--strategy carry`) ([`carry.py`](./carry.py)): hold the token, short the same share count on the xyz perp, keep holding while funding is good. The gap strategy is still there behind `--strategy gap`.

**Funding statistics.** Each is the lower of the window's median and 10% trimmed mean of hourly funding, so one spike cannot carry a decision: **F7** (7 days, level and ranking), **F3** (3 days, entry confirmation and the slow exit), **F24** (24 hours, sharp-flip exit).

| Rule | Default | What it does |
| :--- | :--- | :--- |
| Cost | — | round trip `rt` = estimated exit cost (HL taker fee + gas + max(0.03%, entry price impact)) + max(0, −entry net). A discount at entry earns no credit |
| Score | hold 30 d | expected carry APR = F7 − rt × 365 / 30. Pairs are ranked by it |
| Entry | 5% APR | min(F7, F3) ≥ 5%, F24 above −25%, spot at most 0.25% above the perp's per-share bid, `rt` paid back by F7 within 7 days, pool deep enough (slot ≤ 2% of healthy-pool liquidity; a smaller pool gets a smaller position, down to 25% of a slot), every risk rule passes, and the 2-run confirmation |
| Allocation | 5 × $1,000 | equal weight (budget / slots), **one pair per HL perp** (the best NVDA pool, not three NVDA shorts), short leverage per the interim tier caps (volatile 1x, standard 2x, bluechip 3x) |
| Hold | — | no take-profit, no CONVERGED, no max-hold |
| Exit | 1% APR | F3 < 1% (hysteresis against the 5% entry), or F24 ≤ −25% (sharp flip, after the first hour) |
| Rotate | +2 APR pts | slots full: the best candidate's score, after also paying the held pair's exit cost, must beat the weakest held pair's F7 by ≥ 2 APR points; the held pair must be ≥ 72h old; one rotation per run |
| Risk rules | unchanged | earnings blackout and pre-report de-risk to 1x, weekend/holiday de-lever and the internal-pricing entry block, Margin Guard and liquidation checks, volatility/news and ex-dividend entry blocks |
| Multiplier change | — | the short is **re-hedged** to raw_qty × the new multiplier (the delta trades at the HL mark with the taker fee) instead of closing the pair |

**Backtest of these rules** (same 62-day data; decisions every 4h or 6h bucket and fills at the *next* bucket's average price, so no look-ahead; live round-trip costs; first 7 days are warm-up, so 55 days traded; script `carrybt.py` in the study folder, not in this repo):

| Fills | Budget | Trades | Rotations | Funding | Fees | Spot + short PnL | Net | APR on notional | APR on spot + 1x margin | Worst drawdown (of spot + 1x margin) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4h avg | 5 × $1k | 9 | 2 | $47.70 | $3.00 | −$10.36 | **$34.35** | 4.6% | 2.3% | −$80 (0.8%) |
| 6h avg | 5 × $1k | 9 | 1 | $46.38 | $2.99 | −$11.50 | **$31.88** | 4.4% | 2.1% | −$63 (0.6%) |
| 4h avg | 5 × $20k* | 9 | 2 | $596 | $20 | −$125 | **$452** | 5.1% | 2.5% | −$1,058 (0.5%) |
| 6h avg | 5 × $20k* | 9 | 1 | $675 | $20 | −$177 | **$478** | 4.8% | 2.4% | −$1,048 (0.5%) |

\* capped at ~$20k on NVDAc/GOOGLc/METAc/AMZNc, $5k on NVDAx/TSLAx/NVDAB, $1k elsewhere, so only ~$59–65k was deployed on average; for these rows the APR columns are on the capital actually deployed (on the full $100k + $100k margin it is ~1.5%). Funding earned was 6.3–6.8% APR on notional; about 1.8 points of it went to fees and to the spot-vs-perp basis drifting against the entry. The 1x-margin column is the honest capital base: a real account needs the spot money plus enough HL margin to sit at 1x through weekends and earnings. On the paper ledger's own accounting (spot + 2x margin + a reserve equal to the spot budget) the 5 × $1k book made ~1.7–1.8%. Exits: FUNDING_LOW 1–2, FUNDING_FLIP 1 (MSTR), ROTATE 1–2, 5 still open at the end.

**Robustness.** Each threshold moved one at a time (entry 3/5/7%, exit 0/1/2%, payback 3/7/14 d, hold 14/30/60 d, rotate margin 1/2/4 pts, max adverse 0.1/0.25/0.5%, 4 vs 5 slots) kept the result between 1.6% and 2.5% APR on spot + 1x margin at both 4h and 6h fills, so the defaults are round numbers from a flat region, not a tuned peak. The max-adverse cap never bound in the data. The first version re-entered a different NVDA token minutes after a FUNDING_LOW exit (F7 still high, F3 low); requiring F3 ≥ 5% at entry fixed that.

**What carry does not fix:** returns are modest (about cash-like on total capital), weekend funding can spike negative, and it carries issuer, bridge and smart-contract risk on four chains. Capacity is ~$20k per pair on the best Base pools.

**Reports in carry mode:** `reports/latest.md` gets a **Carry book** (funding earned, fees, spot PnL, short PnL, net and APR per position and in total, APR on total capital = spot budget + initial reserve + margin posted on open shorts), the top pairs by expected carry with the gate each failed, and the skip reasons. The daily file gets Mode, Funding, Fees, Spot PnL, Short PnL, Net PnL and APR columns (an older day file is converted in place, rows kept). Fees are HL taker fees + gas (in the backtest, HL fees only); DEX swap fees and price impact are inside the executable spot prices.

## Paper trading (automatic)

A GitHub Actions workflow, [`.github/workflows/paper-trade.yml`](./.github/workflows/paper-trade.yml), runs the paper trader on its own. It is **paper only**: no keys, no secrets, and live trading stays disabled (the runner never sets `LIVE_TRADING_ENABLED`, and strips it if present).

**What runs, every 15 minutes** (`cron: 7,22,37,51 * * * *`, off the busy :00/:15 marks, plus a manual button):

1. Restore the SQLite ledger (`paper_trades.db`) and the JSONL audit log (`events.jsonl`) from the `paper-data` branch. On the very first run the branch does not exist, so a fresh ledger starts with the default $5,000 reserve.
2. Run one cycle of [`ci/paper_run.py`](./ci/paper_run.py), which calls `scanner.py --paper --strategy maker --db … --event-log … --leverage 3` with the other defaults (`--rank-by executable`, `--max-quotes 60`, maker offset 0.20%, $1,000 per market, 5 markets). Leverage 3 is clamped by the interim tier caps (volatile 1x, standard 2x, bluechip 3x) and the session/earnings caps, so the margin logic is exercised. That single pass reads share multipliers, quotes every eligible route, marks open positions to market on executable exit quotes (funding accrual, Margin Guard top-up / trim, session and earnings de-levering, exits), runs the risk rules, then runs the strategy: in maker mode it resolves last run's quotes against HL 1m candles, hedges or unwinds filled legs at this run's executable quotes, applies the kill switches and posts the next quotes (see **Maker mode**); in carry mode it fills free slots with the best pairs by expected carry, or rotates at most one. Positions opened under an earlier strategy keep being managed by their own exit rules.
3. Write `reports/latest.md` (the last run in full: routes quoted, best executable entry net, top routes, open positions, PnL, recent ledger events) and append one row to `reports/YYYY-MM-DD.md` (UTC day: time, status, routes quoted, best executable net, entries opened, open positions, paper PnL).
4. Save everything back to `paper-data`.

Runs never overlap (`concurrency: paper-trade`) and each is capped at 12 minutes. A scan that fails (an API outage, a timeout, a crash) does **not** fail the workflow: the run is logged as `ERROR` or `NO_DATA` with the reason in both reports, and the next run tries again.

**Where the results live:** the [`paper-data`](https://github.com/Afar88/tokenized-stock-scanner/tree/paper-data) branch, starting with [`reports/latest.md`](https://github.com/Afar88/tokenized-stock-scanner/blob/paper-data/reports/latest.md). Download `paper_trades.db` from that branch and run `python3 scanner.py --paper-report --db paper_trades.db` for the full ledger view.

**Permanent log:** every hour the reports are copied to [Afar88/tokenized-stock-paper-log](https://github.com/Afar88/tokenized-stock-paper-log) (see its `SUMMARY.md`), so the history is kept even though `paper-data` only holds the latest state.

- `paper-data` is a **snapshot, not a history**: each run replaces the branch with one fresh commit, so the repo does not grow by a new database copy every 15 minutes. The per-run history is the daily report files.
- To keep the database small, skipped signals (routes that did not qualify) are kept for 24 hours, except hedge rollbacks (`SKIP:HL_HEDGE_FAILED`), which are kept; opened trades, positions and ledger events are kept forever. The ledger schema is migrated in place when the code adds columns, so an older `paper_trades.db` keeps working. Routine `REJECTED` lines in `events.jsonl` are capped at the latest 1,500. Raw scan snapshots are not stored.
- If someone else updates `paper-data` while a run is in flight, the run does not overwrite it: it keeps the newer data, adds its report row marked "ledger not saved (push conflict)", and retries the push.

**Run it now:** Actions tab → **Paper trade** → **Run workflow** (branch `main`). Or with the CLI: `gh workflow run paper-trade.yml`.

**Stop it:** Actions tab → **Paper trade** → `…` → **Disable workflow** (or `gh workflow disable paper-trade.yml`). Enable it again the same way. The ledger on `paper-data` is kept; delete that branch to start over from a fresh ledger.

**Things to know:**

- GitHub runs schedules on a best-effort basis: runs can start late (often 5–30 minutes at busy times, especially near the top of the hour) or be skipped. Expect fewer than 96 runs a day. On Dec 28, 2026 the schedule did not fire at all for the first ~4.5 hours after the workflow was added (only manual runs), so the cron line was re-committed on an off-minute schedule; if it still does not fire, run it from the Actions tab or use the fallback described in the PR notes.
- A 15-minute schedule is about 96 short runs a day. A real maker bot needs seconds-level re-quotes that no cron can give (see **Maker mode**), and a slower cron would only make the paper quotes staler; carry decisions change on a scale of hours to days, so `--strategy carry` loses little on an hourly or 30-minute schedule; GitHub's terms ask that Actions be used for the project's own build/test/data work rather than as general compute, so keep runs short (no sleeping loops) and consider a slower cron if the bot runs for months.
- GitHub disables scheduled workflows in a public repo after **60 days without repository activity**. GitHub does not say whether bot pushes to a non-default branch like `paper-data` count, so do not rely on them. Instead, once every 30 days a run calls the "enable workflow" API on itself (a no-op when it is already enabled, no commits made), which is the common way to keep a schedule alive. If GitHub still disables it, re-enable it from the Actions tab.
- The quote APIs (KyberSwap, Jupiter Lite, Velora, LI.FI, DexScreener, Hyperliquid) are called from GitHub's shared runner IPs, which can be rate limited or blocked more often than a home connection. The fallback chain handles some of this; a run where nothing could be quoted shows up as `NO_DATA`.
- During an outage, open positions are marked `STALE`: exits, trims and funding accrual are frozen until data comes back; then funding is taken from `fundingHistory` for the gap and liquidation is checked against the candle highs of the gap.
- Scheduled runs use GitHub Actions minutes; public repositories run on standard GitHub-hosted runners for free.

## Interactive Dashboard (`index.html`)

Open [`index.html`](./index.html) directly in any browser (or serve it via GitHub Pages). It includes:
- Preloaded snapshot from **Dec 28, 2026** (29 stocks/ETFs, 160+ healthy two-sided pools)
- Live **Refresh Live** button querying DexScreener & Hyperliquid directly from the browser
- Interactive trade size, DEX fee (`1–100 bps`), liquidity, and volume controls
- Visual **Price Map** chart comparing US reference price, Hyperliquid mark price, and every healthy pool across chains
- **Hyperliquid Perps** and **All Pools** explorer tables

## HIP-4 paper market-maker (`hip4/`)

A separate, self-contained **paper** market-maker for Hyperliquid HIP-4 outcome markets lives in [`hip4/`](hip4/README.md):
$30 pretend capital, $10 minimum orders, one market at a time (daily SOL/ETH/BTC price binaries first, then stock/index
binaries), lognormal fair value from the HL perp, conservative paper fills (a later public print must trade through
our price), settlement at expiry and a 20% drawdown pause. Public data only: no keys, no wallet, no orders.
It runs via [`.github/workflows/hip4-paper.yml`](.github/workflows/hip4-paper.yml) (`workflow_dispatch`, called by an
outside timer every ~10 minutes) and writes its ledger and reports to the orphan branch `hip4-data`.
Tests: `python3 -m unittest discover -s hip4/tests -v`.

## Important Caveats

- **Cross-issuer tokens cannot be bridged to each other.** Do not send `NVDAB` (BSC) to a Solana `NVDAx` address.
- **Check exact pool fee tiers.** Some V3 pools (including Ethereum `communityV3`) charge `0.30%–1.00%` swap fees per leg. Use `--verify-quotes` or adjust `--fee-bps` before trusting a spread.
- **Live execution is strictly gated off by default.** No private keys are stored or read by this repo, and no external alert service (e.g., Telegram) is configured.
- This project is for research and educational purposes—**not financial advice**.
