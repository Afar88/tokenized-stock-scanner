# HIP-4 paper market-maker

A **paper** market-maker for Hyperliquid HIP-4 outcome (prediction) markets. Stdlib Python only.
It reads Hyperliquid's public info API (`https://api.hyperliquid.xyz/info`) and nothing else:
no keys, no wallet, no signing, no real orders, no posts. Every quote and fill is pretend.

It follows the rules from the research study (28 Dec 2026): no riskless arbitrage exists on HIP-4
(YES and NO share one merged book), so the only plausible strategy is quoting price-threshold
markets around a model fair value. With $30 the expected result is cents, so this exists to
measure, on paper, whether quoting survives adverse selection.

## Files

| File | What it is |
|---|---|
| `mm_core.py` | Pure logic and the config (`DEFAULT_CONFIG`): fair value, quote width, selection, fill rule, expiry cutoffs, inventory, settlement, drawdown |
| `paper_mm.py` | One run: reads live data, checks fills, settles, re-quotes, writes the ledger and reports |
| `data_branch.sh` | Restore / save the `hip4-data` orphan branch (one parentless snapshot commit per run) |
| `tests/test_hip4_mm.py` | Offline tests with fake data |
| `../.github/workflows/hip4-paper.yml` | `workflow_dispatch` only; an outside cron-job.org timer calls it every ~10 minutes |

## Rules (all in `DEFAULT_CONFIG`, override with `--config my.json`)

- **Capital** $30 paper. Orders are whole shares and never below the $10 minimum (`min_order_usd`). Opening quotes
  aim at $11 each (`open_target_usd`, `ceil(11 / price)` shares) so a full fill still reduces for >= $10 after a
  few cents of adverse move; when cash cannot cover two $11 quotes they fall back to $10. At most 2 resting
  orders, $20 max exposure per market (cost basis + new order, `max_exposure_usd`), one market at a time.
- **Markets:** daily crypto price binaries (protocol "Recurring" SOL, then ETH, then BTC; deployer crypto binaries
  that expire within 36h come after the Recurring one of the same coin), then single-price stock/index binaries on
  `xyz:` perps by volume. Mid 12-88c, at least 6h to expiry, at least $500 24h volume (YES + NO coin).
  Skipped: touch, averaged-price (VWAP / `fox` venue), sports, range/scalar, external-feed, Fed and fallback legs.
  A market we already hold is kept until it is flat or settled.
- **Bad-book guard:** a book with a missing side, best bid <= 1c (`book_min_bid`), best ask >= 99c (`book_max_ask`)
  or a spread above 30c (`book_max_spread`) is never chosen (skip reasons `empty/one-sided book` and
  `spread over 30c`, counted in every report). Empty HIP-4 markets show 0.02c / 99.98c placeholder levels; on
  29 Dec 2026 00:03-02:03 UTC the bot quoted 0.1c / 99.9c on such a book (#91934) before this guard. If a market we
  hold goes bad, it gets no opening quotes and no top-ups, only the reducing quote (priced from fair value, not pinned
  to the placeholder levels), and is left once we are flat. A bad book's inventory is marked at cost and is not used
  for the book-implied volatility.
- **Fair value:** driftless lognormal P(S_T >= K) from the HL perp mid (`allMids`, `xyz` dex for stocks).
  sigma = 50% 7-day realized (1h candles, flat hours dropped) + 50% book-implied (solved from the mid of the busiest
  same-underlying market). Stocks: sigma >= 1.3 x realized. Skip the market if |fair - mid| > 5c.
- **Quotes:** half-width = max(1.5c, 0.4 x book spread, half the model band (sigma x0.75 to x1.5)). Bid = fair - w,
  ask = fair + w, never crossing the book and never more than 0.1c better than the best price. Re-quoted every run.
- **After a fill:** only the reducing side, for the whole position, posted in the same run that sees the fill.
  A position whose whole reduce is below the $10 minimum cannot be closed by a <$10 order, so (with `allow_topup`)
  one same-side order (at least $10, and enough shares that the whole position then reduces for >= $10) makes it
  closable. It normally fits inside the $20 cap; only when that is what stands in the way, the top-up may take the
  market to $25 (`topup_max_exposure_usd`; set it to 20 to turn the rescue off). Never past paper cash (so never past
  the $30 total), and never on a bad book. On 29 Dec 2026 02:23 UTC partial fills left 19 NO @ 54.3c on #91871
  (worth $9.1-9.9), which the $20 cap kept stuck for hours; that case is a regression test.
- **Minimum for reducing orders:** Hyperliquid's docs do not say a reduce-only or position-closing order below the
  minimum is allowed for outcomes, so the bot assumes it is not. Checked 29 Dec 2026:
  [HIP-4: Outcome markets](https://hyperliquid.gitbook.io/hyperliquid-docs/hyperliquid-improvement-proposals-hips/hip-4-outcome-markets)
  (no order-size rule), [Asset IDs](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/asset-ids)
  (outcomes "share most implementation details with spot") and
  [Error responses](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/error-responses)
  (`MinTradeSpotNtl`: "Order must have minimum value of 10 {quote_token}", no reduce-only exemption).
- **Expiry:** stop quoting 60 min before daily expiry, 2h before multi-day stock markets, and before the 16:00
  New York close on the expiry day. Inventory left then is held to settlement.
- **Drawdown:** equity $6 (20%) below its peak pauses quoting for 24h (inventory still settles).
- **Fees:** opening free; reducing pays 0.04% maker, settlement pays 0.07% on the payout; times
  `max(1, 2 x deployerFeeScale)` read from live `outcomeMeta` (protocol daily markets 1x, deployer markets 2x).
- **Paper fills:** a quote placed at run N fills at run N+1 only on a public `recentTrades` print that happened
  after it was placed and went **through** its price (strictly below our bid / above our ask). A touch never fills.
  Each print fills at most half its size, rounded down to whole shares, at our price.
- **Settlement:** after expiry, from the HL perp 1m candle that opens at the expiry minute (proxy for the
  06:00 UTC mark of daily markets and the 90s trade price of deployer markets). YES pays 1 if price >= strike.
- **Stale guard:** if the market's book is older than 2 minutes, or the perp mark is missing, all quotes are
  cancelled for that run (status `STALE`).

## Output (branch `hip4-data`)

- `hip4_paper.sqlite`: `runs`, `orders`, `fills`, `positions`, `settlements`, `marks`, `skips`, `markets`, `state`
- `events.jsonl`: one line per quote, fill, settlement, cancel, pause, run summary and error
- `reports/latest.md`: the last run (market, model, quotes, inventory, equity, PnL, why markets were skipped)
- `reports/YYYY-MM-DD.md`: day summary (runs, quotes, fills, fees, PnL, equity, "what we'd have earned"),
  trades, and one row per run

## Run

```
python3 -m unittest discover -s hip4/tests -v
python3 hip4/paper_mm.py --data-dir /tmp/hip4-data     # one paper run against live public data
```

GitHub: Actions -> **HIP-4 paper market-maker** -> Run workflow, or
`POST /repos/Afar88/tokenized-stock-scanner/actions/workflows/hip4-paper.yml/dispatches` with `{"ref":"main"}`.

## Caveats

- `recentTrades` returns only the latest prints. If more trades happened since our quote than it returns,
  older ones are missed (logged as `trade_window_truncated`), which can only under-count fills.
- Paper fills ignore queue position and assume our quote rested for the whole ~10 minutes; a real bot
  re-quotes in seconds and faces faster adverse selection.
- Settlement uses the 1m candle open (a trade price), not the exact interpolated mark or 90s window.
- Whether a <$10 reducing order is allowed on HIP-4 is not documented; the top-up rule assumes it is not.
  Some third-party integrators (not Hyperliquid's docs) report the outcome minimum has dropped to $1 on mainnet;
  if Hyperliquid documents that, set `min_order_usd` (and `open_target_usd`) in a config file.
- Quotes are cancelled and re-placed every run, so a partially filled reduce order leaves a remainder that may be
  under $10 and needs a top-up again. A real resting order would keep its remainder on the book.
- Outcome markets also have an unpublished "Excluded Persons" list in the Hyperliquid terms. Paper only.
